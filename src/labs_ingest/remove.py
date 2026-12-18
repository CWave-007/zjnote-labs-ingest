"""删除一篇文献：影响清单 + 彻底删除（v1.24.0，R23-E）。

## 背景（用户需求 4）

低质量论文会污染综述与问答，但本库此前**没有任何删除入口**（`@app.delete` 有 7 个端点，
没有一个针对文献；`zjnote ingest` 也没有 delete）。

## 用户的决策

- **直接彻底删**（不做回收站）；
- 确认方式：**影响清单 + 输入标题前 12 个字符**；
- 删除后把受影响的综述切片标 `stale`，并写一条**审计记录**（`data/qa/deleted_papers.jsonl`，
  只记 doc_id / 标题 / 时间 / 删除范围，**不留论文内容**）。

## 一篇文献在库里留的痕（本模块负责清干净）

| 位置 | 说明 |
|---|---|
| `papers/<domain>/<paper_id>/` | `meta.json` / `note.md` / `paper.pdf` / `ref.bib`（+ 可选子目录） |
| `data/translations/<domain>__<paper_id>/` | 整页译文 sidecar |
| `data/figures/<domain>__<paper_id>/` | 图内文字 sidecar + 裁图 PNG |
| `data/render/<domain>__<paper_id>/` | 页面渲染缓存（PDF → PNG） |
| 表 `documents` / `chunks` / `page_layout` / `page_tables` / `doc_tax` / `notes` / `collection_docs` | 元数据、检索块、版面、表格、分类、笔记、分类归属 |
| `survey_runs.doc_ids_json` | 引用它的综述版本 → 把对应切片标 `stale`（不删版本，正文仍在） |

**保留不动**：`ask_messages`（历史问答的回答文本属于用户资产；来源会显示"库内无此文献"）、
`llm_cache`（内容是"文本 → 译文"的通用缓存，与文献无强绑定；可在设置页手动清）。
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store

# 需要按 doc 清理的目录（相对 data_dir；`papers/` 单独处理，它在库根）
_DATA_DIRS = ("translations", "figures", "render")


def _doc_dirname(doc_id: str) -> str:
    domain, pid = F.split_doc_id(doc_id)
    return f"{domain}__{pid}"


def _paper_dir(settings: Settings, doc_id: str) -> Path | None:
    domain, pid = F.split_doc_id(doc_id)
    d = settings.papers_dir / domain / pid
    return d if d.exists() else None


def impact(settings: Settings, doc_id: str) -> dict:
    """删除前的影响清单（**只读**）。返回可直接展示给用户的数字与目录列表。"""
    domain, pid = F.split_doc_id(doc_id)
    conn = store.connect(settings)
    try:
        row = conn.execute("SELECT doc_id, title, has_pdf, has_note FROM documents WHERE doc_id=?",
                           (doc_id,)).fetchone()
        if not row:
            return {"ok": False, "error": f"库里没有这篇：{doc_id}"}
        one = lambda sql, *a: int(conn.execute(sql, a).fetchone()[0] or 0)  # noqa: E731
        pages = one("SELECT COUNT(*) FROM page_layout WHERE doc_id=?", doc_id)
        tables = one("SELECT COUNT(*) FROM page_tables WHERE doc_id=?", doc_id)
        chunks = one("SELECT COUNT(*) FROM chunks WHERE doc_id=?", doc_id)
        notes = one("SELECT COUNT(*) FROM notes WHERE doc_id=?", doc_id)
        cols = [r[0] for r in conn.execute(
            "SELECT c.name FROM collection_docs d JOIN collections c ON c.slug=d.slug"
            " WHERE d.doc_id=?", (doc_id,))]
        runs = []
        # ⚠️ 必须把 `doc_ids_json` 一起 SELECT 出来——漏了它会让下面永远读不到引用
        # （实测：PipeDRAM 明明被 29 个版本引用，影响清单却显示 0）。
        for r in conn.execute("SELECT run_id, slug, doc_ids_json FROM survey_runs"):
            try:
                ids = json.loads(r["doc_ids_json"] or "[]")
            except Exception:
                ids = []
            if doc_id in ids:
                runs.append({"run_id": r["run_id"], "slug": r["slug"]})
        slugs = sorted({x["slug"] for x in runs})
        return {
            "ok": True, "doc_id": doc_id,
            "title": row["title"] or "",
            "confirm_hint": (row["title"] or pid)[:12],
            "pages": pages, "tables": tables, "chunks": chunks, "notes": notes,
            "collections": cols,
            "survey_runs": len(runs), "survey_slugs": slugs,
            "dirs": {
                "papers": str(_paper_dir(settings, doc_id) or ""),
                **{d: str((Path(settings.data_dir) / d / _doc_dirname(doc_id)))
                   for d in _DATA_DIRS},
            },
        }
    finally:
        conn.close()


def remove(settings: Settings, doc_id: str, *, dry_run: bool = False) -> dict:
    """**彻底删除**一篇文献（不可恢复）。返回删除明细，供 UI/CLI 展示与审计。"""
    imp = impact(settings, doc_id)
    if not imp.get("ok"):
        return imp
    plan = {"ok": True, "doc_id": doc_id, "title": imp["title"],
            "dirs_removed": [], "rows_removed": {}, "slices_marked": [],
            "dry_run": dry_run}
    # ① 目录
    targets: list[Path] = []
    if imp["dirs"].get("papers"):
        targets.append(Path(imp["dirs"]["papers"]))
    for d in _DATA_DIRS:
        p = Path(imp["dirs"][d])
        if p.exists():
            targets.append(p)
    if dry_run:
        plan["dirs_removed"] = [str(t) for t in targets]
    else:
        for t in targets:
            try:
                shutil.rmtree(t, ignore_errors=True)
                if not t.exists():
                    plan["dirs_removed"].append(str(t))
            except Exception as e:                             # noqa: BLE001
                plan.setdefault("errors", []).append(f"{t}: {type(e).__name__}: {e}")
    # ② 数据库行
    conn = store.connect(settings)
    try:
        for table in ("documents", "chunks", "page_layout", "page_tables",
                      "doc_tax", "notes", "collection_docs"):
            try:
                cur = conn.execute(f"DELETE FROM {table} WHERE doc_id=?", (doc_id,))
                plan["rows_removed"][table] = int(cur.rowcount or 0)
            except Exception as e:                             # noqa: BLE001
                plan["rows_removed"][table] = 0
                plan.setdefault("errors", []).append(f"{table}: {type(e).__name__}: {e}")
        # ③ 受影响切片标 stale（综述页会提示"论文集已变化，请重编"）
        for slug in imp["survey_slugs"]:
            try:
                conn.execute("UPDATE survey_slices SET stale=1, updated_at=? WHERE slug=?",
                             (store.now(), slug))
                plan["slices_marked"].append(slug)
            except Exception:
                pass
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    if not dry_run:
        # ④ 审计（只记元信息，不留内容）
        try:
            log = Path(settings.data_dir) / "qa" / "deleted_papers.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                    "doc_id": doc_id, "title": imp["title"],
                                    "pages": imp["pages"], "chunks": imp["chunks"],
                                    "survey_runs": imp["survey_runs"],
                                    "dirs": plan["dirs_removed"],
                                    "rows": plan["rows_removed"]},
                                   ensure_ascii=False) + "\n")
        except Exception:
            pass
    return plan
