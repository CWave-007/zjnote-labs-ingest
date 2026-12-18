"""全量学科分类（v1.18.0，R17-③）：把 1405 篇按规范门类库归一化，并落库可手改。

为什么单开一个模块而不是复用 `import_.py` 里那三行：
  · 导入路径只处理**新进来的那一篇**，历史 1405 篇从来没跑过（实测 meta_json 里带分类字段的 0 篇、
    `doc_tax` 表 0 行）；用户第 ③ 条要的正是"把已有分类规范化"。
  · 分类要**可解释**（status/confidence/reason/candidates 全落库）且**可手改**
    （`source='manual'` 的行自动重分类永不覆盖）。

输入口径（这是本轮最关键的发现）：
  · 标题是英文，但本库 `note.md` 的 TL;DR/核心贡献是**中文**——只喂 title+tldr 时，
    英文关键词几乎无效（实测方向级覆盖率 61%）。
  · 因此额外取**第 1 页正文**（`page_layout.lines_json`，含摘要与引言，纯英文），
    只做关键词打分、不额外花钱调模型。实测方向级覆盖率 55.0% → **87.8%**。
"""
from __future__ import annotations

import json
import sqlite3

from labs_core import store


def _page_text(conn: sqlite3.Connection, doc_id: str, page: int = 1,
               limit: int = 4000) -> str:
    """第 1 页正文（英文）：行文本拼接，超 limit 截断。"""
    row = conn.execute("SELECT lines_json FROM page_layout WHERE doc_id=? AND page=?",
                       (doc_id, page)).fetchone()
    if not row or not row["lines_json"]:
        return ""
    try:
        lines = json.loads(row["lines_json"])
    except Exception:
        return ""
    out: list[str] = []
    total = 0
    for ln in lines:
        t = str((ln.get("t") if isinstance(ln, dict) else "") or "").strip()
        if not t:
            continue
        out.append(t)
        total += len(t)
        if total > limit:
            break
    return " ".join(out)[:limit]


def classify_all(settings, *, dry_run: bool = False, limit: int = 0,
                 write_meta: bool = True, only: list[str] | None = None,
                 force: bool = False) -> dict:
    """给所有文献算学科分类并写 `doc_tax`（+ `meta.json.tax`）。

    `only`：只处理指定 doc_id（v1.20.0，R19-③：单篇入库后补写 doc_tax 用）。

    幂等保证：
      · `source='manual'` 的行**跳过**（用户在 UI 里改过的分类不会被机器覆盖）；
      · 同一输入重跑两次结果逐行一致（纯函数式打分，无随机）。
    返回统计：{total, updated, skipped_manual, skipped_assigned, coverage, status_counts, ...}
    """
    from labs_taxonomy import taxonomy as tax
    from labs_survey import slices as slices_mod

    # v1.31.0（第 30 轮）：**先按 `only` 收窄，再加载**。
    # 旧实现无论传不传 `only` 都先 `load_papers()` 扫全库（实测 1406 篇 / 10.6 s），
    # 而单篇导入只要 1 条记录 —— 25 篇导入白等 4.5 分钟。
    if only:
        _keep = set(only)
        papers = []
        for _did in only:
            try:
                from labs_core import files as _F
                _d, _pid = _F.split_doc_id(_did)
                _pdir = _F.paper_dir(settings, _d, _pid)
                _meta = _F.load_json(_pdir / "meta.json", {}) or {}
                if not _meta:
                    continue
                _note = (_pdir / "note.md")
                _txt = _note.read_text(encoding="utf-8", errors="replace") if _note.exists() else ""
                papers.append({"doc_id": _did, "title": _meta.get("title") or "",
                               "arxiv": _meta.get("arxiv") or "", "tldr": _txt[:2000],
                               "domain": _d, "meta": _meta})
            except Exception:
                continue
    else:
        papers = slices_mod.load_papers(settings)
    if limit:
        papers = papers[:limit]
    conn = store.connect(settings)
    stats = {"total": 0, "updated": 0, "skipped_manual": 0, "skipped_assigned": 0,
             "unclassified": 0,
             "with_topic": 0, "with_field": 0, "status": {}, "by_topic": {}}
    try:
        manual = {r[0] for r in conn.execute(
            "SELECT doc_id FROM doc_tax WHERE source='manual'").fetchall()}
        for p in papers:
            stats["total"] += 1
            did = p["doc_id"]
            if did in manual:
                stats["skipped_manual"] += 1
                continue
            # 第四十五轮 P2：**扩树不许回头改派存量**。
            # 实测：把学科树从 27 个方向扩到 176 个后，全库重跑会有 359 篇从"某个方向"
            # 跳到"另一个方向"、191 篇反而落空 —— 那正是用户最反感的"执行漂移"。
            # 所以默认只处理"还没有具体方向"的篇（`unclassified`/`pending_topic`/无 tax），
            # 存量改派必须显式 `force=True`。
            if not force:
                try:
                    _cur = conn.execute(
                        "SELECT topic, status FROM doc_tax WHERE doc_id=?", (did,)).fetchone()
                except Exception:
                    _cur = None
                _ct, _cs = ((_cur[0], _cur[1]) if _cur else (None, None))
                if _ct and str(_cs or "") not in ("unclassified", "pending_topic"):
                    stats["skipped_assigned"] += 1
                    continue
            abstract = _page_text(conn, did, 1)
            cats = []
            if p.get("arxiv"):
                pass
            # F-08：带上 explain，把"短词跨词命中"这类疑似误判显式记录下来（不改变分类结果）
            res = tax.classify(title=p.get("title") or "", abstract=abstract,
                               cats=cats, tldr=p.get("tldr") or "", has_notes=True,
                               explain=True)
            node = tax.path_of(res.get("topic") or "") if res.get("topic") else None
            discipline = res.get("discipline") or (node or {}).get("discipline")
            field = res.get("field") or (node or {}).get("field")
            stats["status"][res["status"]] = stats["status"].get(res["status"], 0) + 1
            if res.get("topic"):
                stats["with_topic"] += 1
                stats["by_topic"][res["topic"]] = stats["by_topic"].get(res["topic"], 0) + 1
            else:
                stats["unclassified"] += 1
            if field:
                stats["with_field"] += 1
            if dry_run:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO doc_tax(doc_id, discipline, field, topic, topics_json,"
                " status, confidence, reason, source, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,'auto',?)",
                (did, discipline, field, res.get("topic"),
                 json.dumps(res.get("topics") or [], ensure_ascii=False),
                 res["status"], float(res.get("confidence") or 0),
                 str(res.get("reason") or "")[:300], store.now()))
            stats["updated"] += 1
            if write_meta:
                _write_meta_tax(settings, did, res, discipline, field)
        if not dry_run:
            # R52：派生表卫生——删掉文档已不存在的 doc_tax 行。
            # 旧实现只 upsert、从不清理，真实库曾积累 10 行陈旧分类，使
            # `qa tasks` W44"重算样本数 1526 vs 1525"长期假红（也误导覆盖率统计）。
            try:
                conn.execute("DELETE FROM doc_tax WHERE doc_id NOT IN"
                             " (SELECT doc_id FROM documents)")
            except Exception as _e:                                  # noqa: BLE001
                print(f"[classify] 清理陈旧 doc_tax 失败（{type(_e).__name__}: {_e}）", flush=True)
            conn.commit()
    finally:
        conn.close()
    total = max(1, stats["total"])
    stats["coverage"] = round(stats["with_topic"] / total, 4)
    stats["field_coverage"] = round(stats["with_field"] / total, 4)
    stats["by_topic"] = dict(sorted(stats["by_topic"].items(), key=lambda x: -x[1]))
    return stats


def _write_meta_tax(settings, doc_id: str, res: dict, discipline, field) -> None:
    """把分类写进 `meta.json.tax`（论文目录自解释；不改 domain/目录结构）。"""
    from labs_core import files as F
    try:
        domain, pid = F.split_doc_id(doc_id)
        pdir = F.paper_dir(settings, domain, pid)
        mp = pdir / "meta.json"
        if not mp.exists():
            return
        meta = json.loads(mp.read_text(encoding="utf-8")) or {}
        tax = meta.get("tax") or {}
        if str(tax.get("source") or "") == "manual":
            return                       # 手改优先，机器不覆盖
        meta["tax"] = {
            "discipline": discipline, "field": field, "topic": res.get("topic"),
            "topics": res.get("topics") or [], "status": res["status"],
            "confidence": res.get("confidence"), "source": "auto",
            "reason": str(res.get("reason") or "")[:200], "updated": store.now(),
        }
        F.atomic_write_json(mp, meta, indent=2, newline=False)
    except Exception:
        pass


def set_manual(settings, doc_id: str, *, topic: str = "", discipline: str = "",
               field: str = "") -> dict:
    """手动指定一篇的分类（写 `source='manual'`，自动重分类不再覆盖）。"""
    from labs_taxonomy import taxonomy as tax
    node = tax.path_of(topic) if topic else None
    discipline = discipline or (node or {}).get("discipline") or ""
    field = field or (node or {}).get("field") or ""
    if topic and not node:
        return {"ok": False, "error": f"未知方向：{topic}"}
    # ===== 第四十五轮 P2（D-3）：**手动跨学科迁移** =====
    # 只写 `doc_tax` 不改目录 ⇒ 目录树与分类互相矛盾：用户报了"手动分类只能指向库内已有领域"，
    # 根子就在这——选中新学科后文件仍留在旧目录，于是旧领域看起来"什么都没变"。
    # 目标方向 == 该篇的 domain（topic slug 就是 domain）时才需要迁移；
    # `relocate.move_paper` 会做：目录改名 + meta.domain + 侧车目录（figures/translations）
    # + 全部索引表（chunks/page_layout/page_tables/doc_tax/collection_docs/notes/documents）
    # + doc_id 重指向，并返回新 doc_id。
    moved = None
    if topic:
        try:
            from labs_core import files as _F
            from labs_taxonomy import relocate as _rel
            _cur_dom, _pid = _F.split_doc_id(doc_id)
            if topic != _cur_dom:
                moved = _rel.move_paper(settings, doc_id, topic)
                if moved.get("ok") and moved.get("doc_id"):
                    doc_id = str(moved["doc_id"])
                else:
                    # ===== 第四十五轮 P2 现场事故：**迁移失败必须中止**，不许继续写 doc_tax =====
                    # 旧实现吞掉失败继续写 `doc_tax`（还指向旧 doc_id）、并返回 `ok=True`，
                    # 而目录已经被改名 ⇒ 文献"打不开"（`ml.efficiency/fea-based-…` 两篇）。
                    # 现在：`move_paper` 已经回滚目录，这里直接返回错误，前端如实提示。
                    return {"ok": False,
                            "error": f"改分类失败：{moved.get('error') or '迁移未完成'}",
                            "doc_id": doc_id, "moved": False}
        except Exception as _e:                                   # noqa: BLE001
            return {"ok": False, "error": f"改分类失败：{type(_e).__name__}: {_e}",
                    "doc_id": doc_id, "moved": False}
    conn = store.connect(settings)
    try:
        # v1.42.0（第四十二轮 D17）：**占位符错位**。
        # 旧写法 VALUES 是 `(?,?,?,?,?,?,'manual',?, 'manual',?)`——10 个值里只有 8 个占位符，
        # 而这里传了 9 个绑定（doc_id/discipline/field/topic/topics_json/status/confidence/reason/now），
        # 所以每次调用都 `sqlite3.ProgrammingError: uses 8, there are 9 supplied` ⇒ HTTP **500**。
        # 也就是说"手动指定学科分类"一直是坏的（契约层把覆盖率推到 100% 才暴露）。
        # 列顺序 (doc_id, discipline, field, topic, topics_json, status, confidence, reason,
        # source, updated_at)：只有 source 是字面量 'manual'，其余 9 列都要占位符。
        conn.execute(
            "INSERT OR REPLACE INTO doc_tax(doc_id, discipline, field, topic, topics_json,"
            " status, confidence, reason, source, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,'manual',?)",
            (doc_id, discipline, field, topic or None,
             json.dumps([topic] if topic else [], ensure_ascii=False),
             "classified" if topic else "pending_topic",
             1.0, "用户手动指定", store.now()))
        conn.commit()
    finally:
        conn.close()
    _write_meta_manual(settings, doc_id, {**({"topic": topic} if topic else {})},
                       discipline, field)
    # ===== 第四十五轮 P2 补：**meta.json 改了，索引里的 meta_json 快照也要跟着改** =====
    # 否则 `qa tails` T7 会报"meta_json 快照与 meta.json 不一致"（实测两篇迁移后的文献就被抓到）。
    _sync_meta_snapshot(settings, doc_id)
    out = {"ok": True, "doc_id": doc_id, "topic": topic, "discipline": discipline,
           "field": field}
    if moved is not None:
        out["moved"] = bool(moved.get("ok") and moved.get("moved"))
        out["from"] = moved.get("from")
        if not moved.get("ok"):
            out["move_error"] = moved.get("error")
    return out


def _sync_meta_snapshot(settings, doc_id: str) -> None:
    """把磁盘上的 `meta.json` 回写进 `documents.meta_json`（保持"两边一致"）。"""
    from labs_core import files as F
    from labs_core import store as _st
    try:
        domain, pid = F.split_doc_id(doc_id)
        mp = F.paper_dir(settings, domain, pid) / "meta.json"
        if not mp.exists():
            return
        raw = mp.read_text(encoding="utf-8")
        conn = _st.connect(settings)
        try:
            conn.execute("UPDATE documents SET meta_json=? WHERE doc_id=?",
                         (raw, doc_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _write_meta_manual(settings, doc_id: str, res: dict, discipline, field) -> None:
    from labs_core import files as F
    try:
        domain, pid = F.split_doc_id(doc_id)
        mp = F.paper_dir(settings, domain, pid) / "meta.json"
        if not mp.exists():
            return
        meta = json.loads(mp.read_text(encoding="utf-8")) or {}
        meta["tax"] = {"discipline": discipline, "field": field,
                       "topic": res.get("topic"), "topics": ([res["topic"]]
                                                             if res.get("topic") else []),
                       "status": "classified" if res.get("topic") else "pending_topic",
                       "confidence": 1.0, "source": "manual",
                       "reason": "用户手动指定", "updated": store.now()}
        F.atomic_write_json(mp, meta, indent=2, newline=False)
    except Exception:
        pass


def load_tax(settings, doc_ids: list[str] | None = None) -> dict[str, dict]:
    """doc_id → 分类行（列表/详情页展示用）。"""
    conn = store.connect(settings)
    try:
        if doc_ids:
            marks = ",".join("?" * len(doc_ids))
            rows = conn.execute(
                f"SELECT * FROM doc_tax WHERE doc_id IN ({marks})", tuple(doc_ids)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM doc_tax").fetchall()
    finally:
        conn.close()
    out: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        try:
            d["topics"] = json.loads(d.pop("topics_json") or "[]")
        except Exception:
            d["topics"] = []
        out[d["doc_id"]] = d
    return out
