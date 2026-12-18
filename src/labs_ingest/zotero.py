"""从 Zotero 导入（CSL-JSON / BibTeX 文件，v1.26.0，S6）。

**范围（用户已拍板）**：只做文件导入——不做 Zotero Local HTTP API、不读 `zotero.sqlite` 副本。
理由（调研结论）：文件导入最稳、零锁风险、跨 Zotero 版本；自动发现需要装 Better BibTeX，只读副本要处理 WAL 与版本迁移。

设计要点
  · **只导元数据**：Zotero 的 PDF 在 `storage/<8字符key>/` 下，文件导入拿不到本地路径；
    因此记录 `zotero_key`，并在 meta 里标 `pdf_missing=true`，前端提示"待补 PDF"（不假装有附件）。
  · **去重三档**：DOI（归一化）→ arXiv（从 URL/编号提取）→ 标题相似度（去标点、小写、0.92 阈值）。
  · **可回滚**：返回本次新建的 `doc_id` 列表；`rollback()` 只删"本次导入且仍无 PDF/无译文"的条目。
  · **只建 meta-only 索引**：导入后写 `documents` 行 + 元数据块（`index_document(with_pdf=False)`），
    让文献池/检索立刻可见；**不写空 PDF 页/版面块**，绝不伪造正文。回滚同步清 DB 行。
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F

_RE_ARXIV = re.compile(r"(?<![0-9])(\d{4}\.\d{4,5})(v\d+)?(?!\d)", re.I)
_RE_DOI = re.compile(r"10\.\d{4,9}/[^\s\"'<>]+")


def _norm_doi(s: str) -> str:
    return (s or "").strip().lower().removeprefix("https://doi.org/").removeprefix("doi:")


def _norm_title(s: str) -> str:
    t = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (s or "").lower())
    return t[:120]


def _extract_arxiv(url: str = "", extra: str = "") -> str:
    for src in (url, extra):
        m = _RE_ARXIV.search(src or "")
        if m:
            return m.group(1)
    return ""


def _arxiv_key(v) -> str:
    """arXiv 去重键：`2309.16609` / `10.48550/arXiv.2309.16609` / 带 v 版本 → 同一 ID。"""
    m = _RE_ARXIV.search(str(v or ""))
    return m.group(1) if m else str(v or "").strip()


def _authors(v) -> list[str]:
    out: list[str] = []
    if isinstance(v, list):
        for a in v:
            if isinstance(a, dict):
                fam = a.get("family") or a.get("literal") or ""
                giv = a.get("given") or ""
                out.append((f"{giv} {fam}").strip() or fam)
            elif isinstance(a, str):
                out.append(a)
    elif isinstance(v, str):
        out = [x.strip() for x in v.split(" and ") if x.strip()]
    return [x for x in out if x]


def _year(v) -> int:
    m = re.search(r"(\d{4})", str(v or ""))
    return int(m.group(1)) if m else 0


def parse_csl_json(text: str) -> list[dict]:
    """CSL-JSON → 统一记录。Zotero 的「导出 → CSL JSON」就是这个格式。"""
    data = json.loads((text or "").lstrip("\ufeff") or "[]")
    if isinstance(data, dict):
        data = [data]
    recs = []
    for it in data:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        extra = str(it.get("note") or "") + " " + str(it.get("archive_location") or "")
        recs.append({
            "title": title,
            "authors": _authors(it.get("author") or []),
            "year": _year(it.get("issued") or it.get("issued") or ""),
            "venue": str(it.get("container-title") or it.get("publisher") or "").strip(),
            "doi": _norm_doi(str(it.get("DOI") or "")),
            "arxiv": _extract_arxiv(str(it.get("URL") or ""), extra),
            "url": str(it.get("URL") or "").strip(),
            "zotero_key": str(it.get("id") or "").strip(),
            "abstract": str(it.get("abstract") or "").strip()[:1200],
            # v1.47.0（第四十九轮 B2-03 残余①）：CSL `type` 留到写 meta 时映射成 doc_type
            "csl_type": str(it.get("type") or "").strip(),
        })
    return recs


def _parse_bib_fields(body: str) -> dict[str, str]:
    """解析条目体，支持标题里嵌套花括号（Better BibTeX 常用 `{GPT-4}` 保护大小写）。"""
    out: dict[str, str] = {}
    i, n = 0, len(body)
    while i < n:
        while i < n and body[i] in " \t\r\n,":
            i += 1
        j = i
        while j < n and (body[j].isalnum() or body[j] in "_-"):
            j += 1
        name = body[i:j].strip()
        while j < n and body[j] in " \t":
            j += 1
        if not name or j >= n or body[j] != "=":
            i = max(j, i + 1)
            continue
        j += 1
        while j < n and body[j] in " \t":
            j += 1
        val = ""
        if j < n and body[j] == "{":
            depth, k = 0, j
            while k < n:
                if body[k] == "{":
                    depth += 1
                elif body[k] == "}":
                    depth -= 1
                    if depth == 0:
                        k += 1
                        break
                k += 1
            val = body[j + 1:k - 1] if depth == 0 else body[j + 1:k]
            j = k
        elif j < n and body[j] == '"':
            k = j + 1
            while k < n and body[k] != '"':
                k += 1
            val = body[j + 1:k]
            j = k + 1
        else:
            k = j
            while k < n and body[k] != ",":
                k += 1
            val = body[j:k]
            j = k
        out[name.lower()] = re.sub(r"[{}]", "", val).strip()
        while j < n and body[j] != ",":
            j += 1
        i = j + 1
    return out


def parse_bibtex(text: str) -> list[dict]:
    """BibTeX → 统一记录（轻量解析：条目级 `@type{key, field = {..}}`，不依赖第三方库）。"""
    recs: list[dict] = []
    for m in re.finditer(r"@(\w+)\s*\{\s*([^,]+),", text or ""):
        body_start = m.end()
        depth, i = 1, body_start
        while i < len(text) and depth:
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        body = text[body_start:i - 1]
        fields = _parse_bib_fields(body)
        title = re.sub(r"[{}]", "", fields.get("title", "")).strip()
        if not title:
            continue
        recs.append({
            "title": title,
            "authors": _authors(fields.get("author", "")),
            "year": _year(fields.get("year")),
            "venue": re.sub(r"[{}]", "", fields.get("journal") or fields.get("booktitle") or ""),
            "doi": _norm_doi(fields.get("doi", "")),
            "arxiv": _extract_arxiv(fields.get("url", ""), fields.get("eprint", "")),
            "url": fields.get("url", ""),
            "zotero_key": m.group(2).strip(),
            "abstract": re.sub(r"[{}]", "", fields.get("abstract", ""))[:1200],
            # v1.47.0（B2-03 残余①）：BibTeX 条目类型（@phdthesis/@book/...）→ doc_type
            "bibtex_type": m.group(1).strip(),
        })
    return recs


def _existing_index(settings: Settings) -> tuple[dict, dict, dict]:
    """返回 (by_doi, by_arxiv, by_title) —— 只用 papers/*/*/meta.json，不碰数据库。"""
    by_doi: dict[str, str] = {}
    by_arxiv: dict[str, str] = {}
    by_title: dict[str, str] = {}
    root = settings.papers_dir
    if not root.is_dir():
        return by_doi, by_arxiv, by_title
    for meta_path in root.glob("*/*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        doc_id = f"{meta_path.parent.parent.name}/{meta_path.parent.name}"
        if meta.get("doi"):
            by_doi[_norm_doi(str(meta["doi"]))] = doc_id
        if meta.get("arxiv"):
            by_arxiv[_arxiv_key(meta["arxiv"])] = doc_id
        if meta.get("title"):
            by_title[_norm_title(str(meta["title"]))] = doc_id
    return by_doi, by_arxiv, by_title


def _slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return (s or "paper")[:60]


def _domain_for(domain: str, rec: dict) -> str:
    """`domain=auto` 时用本地 taxonomy 按标题/摘要定方向；不确定落 unclassified。"""
    if domain not in ("auto", ""):
        return domain
    try:
        from labs_taxonomy import taxonomy as _tax
        cls = _tax.classify(title=str(rec.get("title") or ""),
                            abstract=str(rec.get("abstract") or ""), has_notes=False)
        if cls.get("status") in ("classified", "multi") and cls.get("topic"):
            return str(_tax.path_of(cls["topic"])["path"]).split("/")[-1]
    except Exception:
        pass
    return "unclassified"


def _index_meta(settings: Settings, doc_id: str) -> str:
    """meta-only 索引：让 Zotero 导入条目立刻出现在列表/搜索；失败返回原因。"""
    try:
        from labs_rag import index as _idx
        _idx.index_document(settings, doc_id, with_pdf=False)
        # 与正常导入同一口径：写 doc_tax + meta.tax，列表方向徽标/筛选才看得到
        try:
            from labs_survey import classify as _clf
            _clf.classify_all(settings, only=[doc_id], force=True)
        except Exception:
            pass
        return ""
    except Exception as e:                                     # noqa: BLE001
        return f"{type(e).__name__}: {e}"


def _doc_type_meta(rec: dict) -> tuple[str, str]:
    """单条 Zotero 记录的 `(doc_type, meta_status)`（B2-03 残余①）。

    判定只吃**记录自带的类型字段**（CSL `type` / BibTeX 条目类型）——Zotero 导入没有 PDF、
    没有首页正文，凭空跑 `doctype.detect()` 只会得到"猜出来的论文"，与"宁缺勿错"冲突。
    `meta_status` 与入库同一口径：`unknown` 一律 `pending`；元数据缺作者/年份也 `pending`。
    """
    from labs_ingest import doctype as _dt
    from labs_ingest import metadata as _md

    if rec.get("csl_type"):
        doc_type = _md.doc_type_of_csl(rec["csl_type"])
    else:
        doc_type = _md.doc_type_of_bibtex(rec.get("bibtex_type"))
    incomplete = not (rec.get("authors") or []) or not rec.get("year")
    return doc_type, _dt.meta_status(doc_type, meta_incomplete=incomplete)


def import_records(settings: Settings, recs: list[dict], *, domain: str = "unclassified",
                   dry_run: bool = False) -> dict:
    """写元数据（不建索引、不下载 PDF）。返回 {imported, skipped:[{title,reason}], doc_ids:[...]}。"""
    by_doi, by_arxiv, by_title = _existing_index(settings)
    imported: list[str] = []
    skipped: list[dict] = []
    warnings: list[dict] = []
    seen: set[str] = set()
    for r in recs:
        t = str(r.get("title") or "").strip()
        if not t:
            continue
        nt = _norm_title(t)
        dup = (by_doi.get(r.get("doi") or "") if r.get("doi") else None) \
            or (by_arxiv.get(_arxiv_key(r.get("arxiv") or "")) if r.get("arxiv") else None) \
            or by_title.get(nt)
        if dup:
            skipped.append({"title": t[:80], "reason": f"已存在（{dup}）"})
            continue
        if nt in seen:
            skipped.append({"title": t[:80], "reason": "本批次内重复"})
            continue
        seen.add(nt)
        rec_domain = _domain_for(domain, r)
        pid = _slug(t)
        if r.get("arxiv"):
            pid = f"{pid}-{r['arxiv']}"
        doc_id = f"{rec_domain}/{pid}"
        if dry_run:
            imported.append(doc_id)
            continue
        out_dir = settings.papers_dir / rec_domain / pid
        if (out_dir / "meta.json").exists():
            skipped.append({"title": t[:80], "reason": f"目录已存在（{doc_id}）"})
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        # v1.47.0（第四十九轮 B2-03 残余①）：Zotero 只导元数据、不建索引，此前**从不写
        # `doc_type`** —— 于是全库类型体系里这批条目永远"没有类型"。这里按记录自带的
        # 类型信息（CSL `type` / BibTeX 条目类型）确定性映射；认不出就 `unknown` + `pending`
        # （宁缺勿错，后续可由 `zjnote meta backfill` 或人工确认）。
        _dt, _ms = _doc_type_meta(r)
        meta = {
            "id": pid, "type": "paper", "title": t,
            "doc_type": _dt, "meta_status": _ms,
            "authors": r.get("authors") or [],
            "year": r.get("year") or None,
            "venue": r.get("venue") or "",
            "doi": r.get("doi") or "", "arxiv": r.get("arxiv") or "",
            "url": r.get("url") or "",
            "pdf": "", "pdf_missing": True,
            "bibkey": pid.replace("-", "_"),
            "domain": rec_domain, "tags": ["zotero"], "status": "unread",
            "rating": 0, "added": __import__("time").strftime("%Y-%m-%d"),
            "source": "zotero-import", "zotero_key": r.get("zotero_key") or "",
            "abstract": r.get("abstract") or "",
        }
        F.atomic_write(out_dir / "meta.json", json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
        _idx_err = _index_meta(settings, doc_id)
        if _idx_err:
            warnings.append({"doc_id": doc_id, "error": _idx_err})
        imported.append(doc_id)
        by_title[nt] = doc_id
        if r.get("doi"):
            by_doi[_norm_doi(r["doi"])] = doc_id
        if r.get("arxiv"):
            by_arxiv[_arxiv_key(r["arxiv"])] = doc_id
    return {"ok": True, "imported": len(imported), "skipped": skipped[:20],
            "skipped_n": len(skipped), "doc_ids": imported, "dry_run": dry_run,
            "domain": domain, "warnings": warnings[:20]}


def rollback(settings: Settings, doc_ids: list[str]) -> dict:
    """回滚本次导入：只删"来源是 zotero-import 且仍无 PDF"的条目，已有 PDF/译文的绝不删。"""
    removed, kept = [], []
    for doc_id in doc_ids or []:
        d, pid = F.split_doc_id(doc_id)
        pdir = settings.papers_dir / d / pid
        meta_path = pdir / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(meta.get("source") or "") != "zotero-import":
            kept.append({"doc_id": doc_id, "why": "不是 zotero-import 导入的"})
            continue
        if meta.get("pdf") or (pdir / "paper.pdf").exists():
            kept.append({"doc_id": doc_id, "why": "已有 PDF，不回滚"})
            continue
        try:
            # 先清 meta-only 索引行，再删目录；否则列表/搜索会留下已删条目。
            try:
                from labs_ingest import remove as _rm
                rr = _rm.remove(settings, doc_id)
                if not rr.get("ok"):
                    raise RuntimeError(rr.get("error") or "remove failed")
            except Exception:
                # 兼容修复前导入的无 documents 行条目：手工清目录 + 关键表
                shutil.rmtree(pdir, ignore_errors=True)
                try:
                    from labs_core import store as _st
                    _c = _st.connect(settings)
                    for _t in ("documents", "chunks", "doc_tax", "collection_docs"):
                        try:
                            _c.execute(f"DELETE FROM {_t} WHERE doc_id=?", (doc_id,))
                        except Exception:
                            pass
                    _c.commit(); _c.close()
                except Exception:
                    pass
            if pdir.exists():
                shutil.rmtree(pdir, ignore_errors=True)
            removed.append(doc_id)
        except Exception as e:                                   # noqa: BLE001
            kept.append({"doc_id": doc_id, "why": f"{type(e).__name__}: {e}"})
    return {"ok": True, "removed": removed, "kept": kept}
