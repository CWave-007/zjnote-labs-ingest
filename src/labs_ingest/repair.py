"""库健康度与 PDF 修复。

背景（真实语料事实，2026-10-29 实测）：
  本库 1405 篇中有 632 篇的 PDF 无法被 pdfminer 解析，其中 586 篇尾部缺 `%%EOF`
  （**文件被截断**），另有相当一部分根本不是论文（HTML 错误页，如 access-denied）。
  这是 v0.1 采集阶段的遗留，不是索引代码的问题。

因此本模块做三件事：
  1. `health()`  —— 逐篇体检 PDF，把结论写回 documents（pdf_ok / pdf_pages / pdf_issue），
                    并给出可恢复清单（有 arXiv 号 = 可重新下载）；
  2. `repair()`  —— 对可恢复项从 arXiv 重新下载（旧文件改名隔离，不删除），
                    下载后立刻用 pdfplumber 验证页数 > 0 才替换；
  3. `report()`  —— 落一份 markdown 报告到 notes/reports/。

纪律：**不删任何原始文件**，坏件一律改名 `paper.pdf.corrupt-<ts>` 保留取证。
"""
from __future__ import annotations

import os

import json
import re
import shutil
import sqlite3
import time
import urllib.request
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store

RE_HTML = re.compile(rb"<!DOCTYPE\s+html|<html[\s>]|Access Denied|enable JavaScript", re.I)


def probe_pdf(path: Path) -> dict:
    """体检单个 PDF：页数 / 是否截断 / 是否其实是 HTML。"""
    out = {"pages": 0, "issue": "", "bytes": 0}
    try:
        data = path.read_bytes()
    except OSError as e:
        return {"pages": 0, "issue": f"读取失败: {e}", "bytes": 0}
    out["bytes"] = len(data)
    if not data[:5].startswith(b"%PDF-"):
        out["issue"] = "html" if RE_HTML.search(data[:2048]) else "not_pdf"
        return out
    if not data.rstrip().endswith(b"%%EOF"):
        out["issue"] = "truncated"
    try:
        import pdfplumber
        with pdfplumber.open(str(path)) as doc:
            out["pages"] = len(doc.pages)
    except Exception as e:
        out["issue"] = out["issue"] or f"parse_error: {type(e).__name__}"
        return out
    if out["pages"] and out["issue"] == "truncated":
        out["issue"] = "truncated_but_readable"
    return out


def _header_issue(path: Path) -> str:
    """零成本判定：只看文件头/尾与体积，不解析（解析很贵，1400 篇要半小时）。"""
    try:
        data = path.read_bytes()
    except OSError as e:
        return f"读取失败: {e}"
    if not data[:5].startswith(b"%PDF-"):
        return "html" if RE_HTML.search(data[:2048]) else "not_pdf"
    if not data.rstrip().endswith(b"%%EOF"):
        return "truncated"
    return ""


def orphans(settings: Settings, *, conn: sqlite3.Connection | None = None) -> dict:
    """扫出**磁盘上有 paper.pdf、库里没有行**的目录（"孤儿目录"）。

    为什么需要（第四十二轮 D24/D27）：导入是"先落文件、后建库行"，中途被打断
    （任务取消 / 进程重启 / 分类校正后搬家没清旧目录）就会留下这种目录。
    它有两个后果：
      · `qa tasks` 的 **W44**（重算样本数 vs 库行数）当场红；
      · 用户看到"磁盘里有这篇，界面上找不到"。

    本函数**只读**：列出孤儿（含 `paper.pdf` 大小、`meta.json` 里的 arxiv/标题），
    真正补登记走 `register_orphans()`（或 `ingest health --register`）。
    """
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        known = {r[0] for r in conn.execute("SELECT doc_id FROM documents")}
        known_pid = {(r[0] or "").split("/", 1)[-1] for r in
                     conn.execute("SELECT doc_id FROM documents")}
        out = []
        for domain, pdir, meta in F.iter_documents(settings):
            pid = str(meta.get("id") or pdir.name)
            did = F.doc_id(domain, pid)
            if did in known:
                continue
            pdf = pdir / "paper.pdf"
            out.append({"doc_id": did, "dir": str(pdir), "domain": domain, "pid": pid,
                        "title": str(meta.get("title") or "")[:120],
                        "arxiv": str(meta.get("arxiv") or ""),
                        "bytes": pdf.stat().st_size if pdf.is_file() else 0,
                        # 与库里已有行**同 paper_id** ⇒ 很可能是"搬家后的中间目录"
                        "duplicate_of": next((d for d in known
                                              if d.split("/", 1)[-1] in (pid, str(meta.get("id") or ""))), "")})
        return {"count": len(out), "items": out,
                "with_pdf": sum(1 for x in out if x["bytes"] > 0),
                "intermediate": sum(1 for x in out if x["duplicate_of"])}
    finally:
        if own:
            conn.close()


def register_orphans(settings: Settings, *, dry_run: bool = False,
                     conn: sqlite3.Connection | None = None) -> dict:
    """把孤儿目录里**有 PDF 且不是中间目录**的篇目补登记（走正常 `import_pdf`）。

    - **中间目录**（与库里已有行同 paper_id）不导入，只报告——它多半是搬家残留，
      重复导入会造出两篇一模一样的文献；
    - 没有 `paper.pdf` 的目录也不导入（反爬页面/坏下载），只报告；
    - `dry_run=True` 只列计划。
    """
    rep = orphans(settings, conn=conn)
    todo = [x for x in rep["items"] if x["bytes"] > 0 and not x["duplicate_of"]]
    skip = [x for x in rep["items"] if x not in todo]
    plan = {"dry_run": dry_run, "to_register": [x["doc_id"] for x in todo],
            "skipped": [{"doc_id": x["doc_id"],
                         "why": ("中间目录（库里已有同 paper_id）" if x["duplicate_of"]
                                 else "没有 paper.pdf")} for x in skip],
            "registered": [], "errors": []}
    if dry_run:
        return plan
    from labs_ingest import import_ as _imp
    for x in todo:
        try:
            res = _imp.import_pdf(settings, Path(x["dir"]) / "paper.pdf",
                                  domain="auto", note="none", translate=False)
            if res.get("ok"):
                plan["registered"].append({"from": x["doc_id"], "to": res.get("doc_id")})
            else:
                plan["errors"].append({"from": x["doc_id"], "error": str(res.get("error"))[:120]})
        except Exception as e:                                 # noqa: BLE001
            plan["errors"].append({"from": x["doc_id"], "error": f"{type(e).__name__}: {e}"})
    return plan

def health(settings: Settings, *, limit: int | None = None, fast: bool = True,
           deep: bool = False, conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or store.connect(settings)
    rows = []
    try:
        for domain, pdir, meta in F.iter_documents(settings):
            pid = str(meta.get("id") or pdir.name)
            did = F.doc_id(domain, pid)
            pdf = F.pdf_path(settings, domain, pid, meta)
            if not pdf:
                rows.append({"doc_id": did, "has_pdf": False, "pages": 0, "issue": "missing",
                             "arxiv": meta.get("arxiv") or "", "bytes": 0})
                continue
            if fast and not deep:
                # 判据 = "解析得出页面"（page_layout 有行即成功抽取过）。
                # %%EOF 只作**提示**：实测大量尾部无 EOF 的 PDF 完全可读，
                # 上一轮把它当坏件判定，导致"586 篇截断"的虚高结论。
                lay = conn.execute("SELECT COUNT(*) FROM page_layout WHERE doc_id=?",
                                   (did,)).fetchone()[0]
                hint = _header_issue(pdf)
                size = pdf.stat().st_size
                rows.append({"doc_id": did, "has_pdf": True, "pages": lay,
                             "issue": "" if lay else (hint or "unparsed"),
                             "hint": hint, "arxiv": meta.get("arxiv") or "", "bytes": size})
            else:
                info = probe_pdf(pdf)
                rows.append({"doc_id": did, "has_pdf": True, "pages": info["pages"],
                             "issue": info["issue"], "arxiv": meta.get("arxiv") or "",
                             "bytes": info["bytes"]})
            if limit and len(rows) >= limit:
                break
        # 写回 documents
        for r in rows:
            conn.execute(
                "UPDATE documents SET has_pdf=?, updated_at=? WHERE doc_id=?",
                (1 if r["has_pdf"] else 0, store.now(), r["doc_id"]))
        store.set_setting(conn, "pdf_health", {
            "at": store.now(),
            "criterion": "pages>0（解析页数）；%%EOF 仅作提示",
            "total": len(rows),
            "ok": sum(1 for r in rows if r["pages"] > 0),
            "unusable": sum(1 for r in rows if r["pages"] == 0),
            "missing": sum(1 for r in rows if not r["has_pdf"]),
            "html": sum(1 for r in rows if r.get("issue") == "html"),
            "eof_hint_only": sum(1 for r in rows
                                 if r["pages"] > 0 and r.get("hint") == "truncated"),
            "repairable_arxiv": sum(1 for r in rows
                                    if r["arxiv"] and r["pages"] == 0),
        })
        conn.commit()
        return {"rows": rows, "summary": get_health(settings, conn=conn)}
    finally:
        if own:
            conn.close()


_EOF_CACHE: dict[str, bool] = {}


def _ends_with_eof_cached(pdf: Path) -> bool:
    k = str(pdf)
    if k not in _EOF_CACHE:
        try:
            with pdf.open("rb") as f:
                f.seek(max(0, pdf.stat().st_size - 64))
                _EOF_CACHE[k] = b"%%EOF" in f.read()
        except OSError:
            _EOF_CACHE[k] = False
    return _EOF_CACHE[k]


def get_health(settings: Settings, conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        return store.get_setting(conn, "pdf_health", {}) or {}
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# 修复（arXiv 重下）
# ---------------------------------------------------------------------------

def _arxiv_pdf_url(arxiv: str) -> str:
    a = re.sub(r"^10\.48550/arXiv\.|^arXiv:|v\d+$", "", arxiv.strip(), flags=re.I)
    return f"https://arxiv.org/pdf/{a}"


def download_arxiv(arxiv: str, dest: Path, *, timeout: int = 90) -> dict:
    url = _arxiv_pdf_url(arxiv)
    req = urllib.request.Request(url, headers={"User-Agent": "zjnote/1.0 (local repair)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "url": url}
    if not data[:5].startswith(b"%PDF-"):
        return {"ok": False, "error": "返回内容不是 PDF", "url": url, "bytes": len(data)}
    tmp = dest.with_suffix(".pdf.part")
    tmp.write_bytes(data)
    # 验证能解析
    try:
        import pdfplumber
        with pdfplumber.open(str(tmp)) as doc:
            pages = len(doc.pages)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": f"下载件不可解析: {type(e).__name__}", "url": url}
    if pages <= 0:
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": "下载件 0 页", "url": url}
    # 旧文件隔离（不删）
    if dest.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest.rename(dest.with_suffix(f".pdf.corrupt-{stamp}"))
    tmp.rename(dest)
    return {"ok": True, "pages": pages, "bytes": len(data), "url": url}


def repair(settings: Settings, *, apply: bool = False, gap: float = 3.2,
           limit: int | None = None) -> dict:
    """对有 arXiv 号且 PDF 不可读的论文重新下载。默认 dry-run。"""
    conn = store.connect(settings)
    try:
        h = health(settings, conn=conn)
        todo = [r for r in h["rows"] if r["arxiv"] and r["pages"] == 0]
        if limit:
            todo = todo[:limit]
        results = []
        for i, r in enumerate(todo, start=1):
            domain, pid = F.split_doc_id(r["doc_id"])
            dest = F.paper_dir(settings, domain, pid) / "paper.pdf"
            if not apply:
                results.append({"doc_id": r["doc_id"], "action": "would-download",
                                "arxiv": r["arxiv"]})
                continue
            res = download_arxiv(r["arxiv"], dest)
            res.update({"doc_id": r["doc_id"], "arxiv": r["arxiv"]})
            results.append(res)
            time.sleep(gap)          # arXiv 礼貌间隔
            if i % 10 == 0:
                print(f"  [{time.strftime('%H:%M:%S')}] 修复 {i}/{len(todo)}", flush=True)
        ok = sum(1 for x in results if x.get("ok"))
        out = {"apply": apply, "candidates": len(todo), "repaired": ok, "results": results}
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)",
                     ("pdf_repair_last", json.dumps({k: v for k, v in out.items()
                                                     if k != "results"}, ensure_ascii=False)))
        conn.commit()
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

def report(settings: Settings) -> Path:
    conn = store.connect(settings)
    try:
        h = health(settings, conn=conn)
    finally:
        conn.close()
    rows = h["rows"]
    ok = [r for r in rows if r["pages"] > 0]
    bad = [r for r in rows if r["pages"] == 0]
    by_issue: dict[str, int] = {}
    for r in bad:
        by_issue[r["issue"] or "unknown"] = by_issue.get(r["issue"] or "unknown", 0) + 1
    out = settings.library_root / "notes" / "reports" / f"pdf_health_{time.strftime('%Y-%m-%d')}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# PDF 健康度报告（{time.strftime('%Y-%m-%d %H:%M')}）", "",
        f"- 总计：{len(rows)} 篇",
        "- 判定口径：**解析页数 > 0**（`%%EOF` 缺失仅作提示，不代表文件坏）",
        f"- 可读：{len(ok)} 篇",
        f"- 不可读：{len(bad)} 篇",
        f"- 其中有 arXiv 号（可重下修复）：{sum(1 for r in bad if r['arxiv'])} 篇",
        f"- 尾部无 `%%EOF` 但可正常解析（提示项，**非坏件**）："
        f"{sum(1 for r in ok if r.get('hint') == 'truncated')} 篇",
        "", "## 不可读原因分布", "",
        "| 原因 | 数量 | 含义 |", "|---|---|---|",
        *[f"| `{k}` | {v} | " + {
            "truncated": "文件被截断（尾部无 %%EOF），多为采集时未下完",
            "html": "其实是 HTML 错误页（access denied / 需 JS）",
            "not_pdf": "不是 PDF 文件",
            "missing": "PDF 缺失",
        }.get(k, "解析异常") + " |" for k, v in sorted(by_issue.items(), key=lambda x: -x[1])],
        "", "## 不可读清单（前 50）", "",
        "| 文档 | 大小 | 原因 | arXiv |", "|---|---|---|---|",
        *[f"| `{r['doc_id']}` | {r['bytes']//1024} KB | {r['issue']} | {r['arxiv'] or '—'} |"
          for r in sorted(bad, key=lambda x: -(x['bytes'] or 0))[:50]],
        "",
    ]
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# 本地源修复（不联网）：new/参考文献 + /mnt/c Project 系列
# ---------------------------------------------------------------------------

# v1.34.0（第 33 轮·P5）：**不再硬编码个人路径**（开源前必须清零）。
# 默认空 = 关闭"从 Windows 侧 Project 系列补 PDF"这条本地专用路径；
# 需要时用环境变量指过去：`export ZJNOTE_PROJECT_ROOT=/mnt/c/...`。
C_ROOT = Path(os.environ.get("ZJNOTE_PROJECT_ROOT") or "")


def _norm_name(x: str) -> str:
    x = str(x or "").lower().replace("\\", "/").split("/")[-1]
    x = re.sub(r"\.pdf$", "", x)
    x = re.sub(r"_v\d+$", "", x)
    return re.sub(r"[^a-z0-9.\[\]()-]", "", x)


def _source_index(settings: Settings) -> dict[str, list[Path]]:
    """建立 `new/参考文献/**` 的归一化文件名索引（一次扫描，供 464 篇匹配）。"""
    idx: dict[str, list[Path]] = {}
    ref = settings.library_root / "new" / "参考文献"
    if ref.is_dir():
        for p in ref.rglob("*.pdf"):
            idx.setdefault(_norm_name(p.name), []).append(p)
    return idx


def build_plan(settings: Settings, *, conn: sqlite3.Connection | None = None) -> dict:
    """为每个"不可用"文档找候选源。返回 {rows, by_kind, csv_path}。"""
    import csv

    own = conn is None
    conn = conn or store.connect(settings)
    try:
        have = {r[0] for r in conn.execute("SELECT DISTINCT doc_id FROM page_layout").fetchall()}
        ref_idx = _source_index(settings)
        rows = []
        for domain, pdir, meta in F.iter_documents(settings):
            pid = str(meta.get("id") or pdir.name)
            did = F.doc_id(domain, pid)
            if did in have:
                continue
            sp = str(meta.get("source_pdf") or "")
            arx = re.sub(r"^10\.48550/arXiv\.|^arXiv:|v\d+$", "",
                         str(meta.get("arxiv") or "").strip(), flags=re.I)
            src, kind = None, "none"
            if sp and not sp.startswith("http") and str(C_ROOT):
                cand = C_ROOT / sp
                if cand.exists():
                    src, kind = cand, "c-drive"
            if src is None:
                for key in (_norm_name(pid), _norm_name(sp), _norm_name(arx)):
                    if key and key in ref_idx:
                        src, kind = ref_idx[key][0], "ref-dir"
                        break
            rows.append({
                "doc_id": did, "domain": domain, "paper_id": pid,
                "src": str(src) if src else "", "src_kind": kind,
                "src_bytes": src.stat().st_size if src and src.exists() else 0,
                "cur_bytes": (F.pdf_path(settings, domain, pid, meta) or Path()).stat().st_size
                if F.pdf_path(settings, domain, pid, meta) else 0,
                "arxiv": arx,
            })
        out_dir = settings.library_root / "notes" / "reports"
        out_dir.mkdir(parents=True, exist_ok=True)
        csv_path = out_dir / f"pdf_repair_plan_{time.strftime('%Y-%m-%d')}.csv"
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["doc_id"])
            w.writeheader()
            w.writerows(rows)
        by_kind: dict[str, int] = {}
        for r in rows:
            by_kind[r["src_kind"]] = by_kind.get(r["src_kind"], 0) + 1
        return {"rows": rows, "by_kind": by_kind, "csv_path": str(csv_path)}
    finally:
        if own:
            conn.close()


def repair_local(settings: Settings, *, apply: bool = True, limit: int | None = None,
                 log_path: Path | None = None) -> dict:
    """用本地源修复不可用 PDF：逐篇验证源可解析 → 隔离旧件 → 复制 → 记 _sync。

    零编造纪律：**源解析不出页面就不动原文件**，只记 `source_unreadable`。
    """
    plan = build_plan(settings)
    rows = plan["rows"]
    if limit:
        rows = rows[:limit]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = log_path or (settings.library_root / "notes" / "reports"
                            / f"pdf_repair_{time.strftime('%Y-%m-%d')}.jsonl")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stats = {"planned": len(rows), "repaired": 0, "source_unreadable": 0,
             "no_source": 0, "skipped_exists_ok": 0, "failed": 0}

    def log(rec: dict) -> None:
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    for i, r in enumerate(rows, start=1):
        did = r["doc_id"]
        domain, pid = F.split_doc_id(did)
        dst = F.paper_dir(settings, domain, pid) / "paper.pdf"
        if not r["src"]:
            stats["no_source"] += 1
            log({"doc_id": did, "action": "no_source", "at": store.now()})
            continue
        src = Path(r["src"])
        info = probe_pdf(src)
        if info["pages"] <= 0:
            stats["source_unreadable"] += 1
            log({"doc_id": did, "action": "source_unreadable", "src": str(src),
                 "issue": info["issue"], "at": store.now()})
            continue
        if not apply:
            stats["repaired"] += 1
            log({"doc_id": did, "action": "would-repair", "src": str(src),
                 "pages": info["pages"], "at": store.now()})
            continue
        before = dst.stat().st_size if dst.exists() else 0
        quarantined = ""
        try:
            if dst.exists():
                q = dst.with_suffix(f".pdf.corrupt-{stamp}")
                dst.rename(q)
                quarantined = str(q)
            shutil.copy2(src, dst)
        except Exception as e:
            stats["failed"] += 1
            log({"doc_id": did, "action": "failed", "error": f"{type(e).__name__}: {e}",
                 "at": store.now()})
            continue
        # 写回 _sync 快照（只追加，不覆盖）
        mp = F.paper_dir(settings, domain, pid) / "meta.json"
        try:
            meta = F.load_json(mp, {}) or {}
            sync = meta.get("_sync") or {}
            sync["pdf_repair"] = {"source": str(src), "source_kind": r["src_kind"],
                                  "pages": info["pages"], "before_bytes": before,
                                  "after_bytes": dst.stat().st_size, "at": store.now()}
            meta["_sync"] = sync
            F.atomic_write_json(mp, meta)
        except Exception:
            pass
        stats["repaired"] += 1
        log({"doc_id": did, "action": "repaired", "src": str(src), "pages": info["pages"],
             "quarantined": quarantined, "at": store.now()})
        if i % 25 == 0:
            print(f"  [{time.strftime('%H:%M:%S')}] {i}/{len(rows)} 修复 {stats['repaired']}",
                  flush=True)

    stats["log"] = str(log_path)
    stats["by_kind"] = plan["by_kind"]
    (log_path.parent / "pdf_repair_summary.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    return stats
