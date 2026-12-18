"""导入期文献信息固化（v1.37.0 / 第三十六轮 · P2a–P2e）。

## 用户诉求（2026-11-16，红线）

> "必须在文献导入时做好流程固化的完善的信息补充（不管是通过 LLM api 还是联网搜索的方式），
>  文献引用格式不允许有任何信息编造，如果不确定那就空着，也不要编造去骗人。"

## 三级补全（每一级都写 `provenance`，**只填空、不覆盖**）

| 级 | 来源 | 成本 | 能补 |
|---|---|---|---|
| 1 | `published.extract()`（PDF 首页文本，既有模块，导入流程里**此前从未被调用**） | 本地 0 成本 | venue / doi / year / publisher / volume / pages / pub_type |
| 2 | arXiv 元数据（导入时已在做） | 由调用方传入 | 预印本 **DOI**（明确标记 `10.48550/arXiv.*`，**不得**当期刊 DOI） |
| 3 | `crossref.lookup()`（联网，可关） | 1 请求/篇，30 天缓存 | volume / number / pages / publisher / 正式 venue / doi |

## 缺字段怎么办

**留空**，并把字段名写进 `meta_missing`；渲染层据此显示红色「缺」标记（用户要求"干脆用红色
图标占位，明确有信息空缺"）。绝不填 `TBD`/`[S.l.]`/编造值。

用法：
    from labs_ingest import enrich
    enrich.enrich(settings, doc_id, meta, use_crossref=True, dry_run=False)
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from labs_core import files as F

# 引用渲染真正会用到的字段（缺了就在 UI 上标红）
CITE_FIELDS = ("authors", "title", "year", "venue", "volume", "number", "pages",
               "publisher", "doi", "arxiv")
_PREPRINT_VENUE = re.compile(r"^(arxiv|preprint|research\s*square|ssrn|biorxiv|medrxiv)\b", re.I)


def page1_text(settings, doc_id: str) -> str:
    """首页文本（优先 `page_layout.lines_json`，没有就现抽 PDF 首页）。"""
    try:
        from labs_core import store as _st
        conn = _st.connect(settings)
        try:
            row = conn.execute("SELECT lines_json FROM page_layout WHERE doc_id=? AND page=1",
                               (doc_id,)).fetchone()
        finally:
            conn.close()
        if row and row["lines_json"]:
            lines = json.loads(row["lines_json"])
            txt = " ".join((x.get("t") or "") for x in lines if isinstance(x, dict))
            if len(txt.strip()) >= 80:
                return txt
    except Exception:
        pass
    try:
        domain, pid = F.split_doc_id(doc_id)
        pdf = F.paper_dir(settings, domain, pid) / "paper.pdf"
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            return doc.pages[0].extract_text() or ""
    except Exception:
        return ""


# 按文献类型定义"引用真正需要哪些字段"（v1.37.0 P2e）。
# 否则预印本会永远被标"缺 volume/pages/publisher" —— 那些字段对 `[EB/OL]` 引用本来就不需要，
# 红色标记会泛滥到失去意义（用户要的是"明确有信息空缺"，不是"处处报缺"）。
_REQUIRED = {
    "preprint": ("authors", "title", "year"),
    "inproceedings": ("authors", "title", "year", "venue"),
    "article": ("authors", "title", "year", "venue", "volume", "pages"),
}


def _pub_kind(meta: dict) -> str:
    t = str(meta.get("pub_type") or "").lower()
    if t in _REQUIRED:
        return t
    venue = str(meta.get("venue") or "")
    if not t:
        try:
            from labs_core import cite as _cite
            pt = _cite._pub_type(meta)
            if pt in _REQUIRED:
                return pt
        except Exception:
            pass
    if _PREPRINT_VENUE.match(venue) or "arxiv" in venue.lower():
        return "preprint"
    return "inproceedings" if venue else "preprint"


def missing_fields(meta: dict) -> list[str]:
    """该条目"引用缺哪些必需字段"（按类型判定，预印本不要求 volume/pages）。"""
    kind = _pub_kind(meta)
    need = _REQUIRED.get(kind, _REQUIRED["preprint"])
    out = []
    for k in need:
        v = meta.get(k)
        if v in (None, "", [], {}):
            out.append(k)
    # 预印本至少要有一个可定位标识（arXiv 号或 DOI），否则引用无法溯源
    if kind == "preprint" and not (str(meta.get("arxiv") or "").strip()
                                   or str(meta.get("doi") or "").strip()):
        out.append("arxiv")
    return out


def _set(meta: dict, prov: dict, key: str, value, source: str, **extra) -> bool:
    """只填空字段；`venue` 允许替换预印本占位。返回是否写入。"""
    value = value if isinstance(value, (list, int)) else str(value or "").strip()
    if not value:
        return False
    cur = meta.get(key)
    if key == "venue":
        cur_s = str(cur or "").strip()
        if cur_s and not _PREPRINT_VENUE.match(cur_s):
            return False
    elif cur not in (None, "", [], {}):
        return False
    meta[key] = value
    prov[key] = {"source": source, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **extra}
    return True


def enrich(settings, doc_id: str, meta: dict, *, use_crossref: bool = True,
           use_published: bool = True, use_llm: bool = False, llm=None,
           dry_run: bool = False) -> dict:
    """执行三级补全。返回 `{changed: [...], missing: [...], sources: {...}}`。

    不抛异常（导入流程不能被元数据补全拖挂）。
    """
    prov = dict(meta.get("provenance") or {})
    changed: list[str] = []
    _pub_year = None
    _cr_year = None
    # ---- 级 1：PDF 首页（本地）----
    if use_published:
        try:
            from labs_ingest import published as _pub
            txt = page1_text(settings, doc_id)
            got = _pub.extract(txt, str(meta.get("title") or "")) if txt else None
            if got:
                _pub_year = got.get("year")
                for k in ("venue", "doi", "year", "volume", "pages", "publisher"):
                    v = got.get(k)
                    if k == "doi" and v and re.search(r"10\.48550/arxiv", str(v), re.I):
                        continue          # arXiv DOI 不当作正式 DOI
                    if _set(meta, prov, k, v, "pdf-page1",
                            confidence=got.get("confidence"),
                            evidence=str(got.get("evidence") or "")[:200]):
                        changed.append(k)
                k2 = got.get("kind")
                if k2 and _set(meta, prov, "pub_type", k2, "pdf-page1"):
                    changed.append("pub_type")
        except Exception:
            pass
    # ---- 级 3：Crossref（联网）----
    if use_crossref:
        try:
            from labs_ingest import crossref as _cr
            got = _cr.lookup(settings, doi=str(meta.get("doi") or ""),
                             title=str(meta.get("title") or ""))
            _cr_year = ((got.get("fields") or {}) if got else {}).get("year")
            for k, v in ((got.get("fields") or {}) if got else {}).items():
                if _set(meta, prov, k, v, "crossref", matched_by=got.get("matched_by")):
                    changed.append(k)
        except Exception:
            pass
    # ---- 级 4（可选，默认关）：**受校验的 LLM 抽取** ----
    # 只在仍有必需字段缺失、且调用方显式给了 llm 时才走；抽出来的每个值都必须
    # 是首页原文的子串（`extract_llm.verify_extracted`），否则整条丢弃。
    if use_llm and llm is not None and missing_fields(meta):
        try:
            from labs_ingest import extract_llm as _xl
            txt = page1_text(settings, doc_id)
            got = _xl.extract_fields(llm, txt)
            for k, v in (got.get("fields") or {}).items():
                if _set(meta, prov, k, v, "llm-extract"):
                    changed.append(k)
            if got.get("dropped"):
                meta["llm_dropped"] = got["dropped"]
        except Exception:
            pass
    # v1.51.0：已有年份也要过一致性校验；旧数据 2026 不会被 enrich 永远保留。
    try:
        from labs_ingest.year import normalize_year
        _yn = normalize_year(meta, published_year=_pub_year, crossref_year=_cr_year,
                             bib_year=(meta.get("bib") or {}).get("year"))
        if _yn.get("year") != meta.get("year") or _yn.get("conflict"):
            if _yn.get("year") != meta.get("year"):
                meta["year"] = _yn.get("year")
                meta["year_source"] = _yn.get("source") or "normalized"
                changed.append("year")
            if _yn.get("conflict"):
                meta["year_conflict"] = _yn["conflict"]
    except Exception:
        pass
    if changed:
        meta["provenance"] = prov
    meta["meta_missing"] = missing_fields(meta)
    result = {"changed": changed, "missing": meta["meta_missing"],
              "sources": {k: v.get("source") for k, v in prov.items()}}
    if dry_run or not changed:
        return result
    try:
        d, pid = F.split_doc_id(doc_id)
        mp = F.paper_dir(settings, d, pid) / "meta.json"
        F.atomic_write(mp, json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
        from labs_core import store as _st
        conn = _st.connect(settings)
        try:
            conn.execute(
                "UPDATE documents SET authors_json=?, year=?, venue=?, doi=?, meta_json=?,"
                " bibkey=COALESCE(bibkey, ?) WHERE doc_id=?",
                (json.dumps(meta.get("authors") or [], ensure_ascii=False),
                 (str(meta.get("year") or "") or None), str(meta.get("venue") or ""),
                 str(meta.get("doi") or ""), json.dumps(meta, ensure_ascii=False),
                 meta.get("bibkey"), doc_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    return result
