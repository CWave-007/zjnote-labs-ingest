"""v1.51.0：年份单一真源（arXiv ID / DOI / meta / PDF 证据）。

为什么需要：旧导入器在抽不到年份时兜底“当前年”，值一旦落盘又被 `meta.get("year") or ...`
锁住；于是 2023 年的 Qwen 报告会永久显示 2026。这里把“识别 → 校验 → 归一”收成纯函数，
import/enrich/审计共用同一套判据；**绝不猜当前年**。
"""
from __future__ import annotations

import re
import time
from typing import Any

_ARXIV_RE = re.compile(r"(?:(?:arXiv[.:]?\s*)|(?:10\.48550/arXiv\.))(\d{2})(\d{2})\.\d{4,5}", re.I)
_BARE_RE = re.compile(r"^(\d{2})(\d{2})\.\d{4,5}$")
_YEAR_RE = re.compile(r"\b(19[89]\d|20\d{2})\b")


def arxiv_year(value: Any, *, today: int | None = None) -> int | None:
    """从 arXiv 号或 arXiv DOI 取**提交年**；非法编号返回 None（不猜 2000+YY）。

    例：2309.16609 → 2023；10.48550/arXiv.2412.19437 → 2024；9240.38292 → None。
    """
    s = str(value or "").strip()
    m = _ARXIV_RE.search(s) or _BARE_RE.match(s)
    if not m:
        return None
    yy, mm = int(m.group(1)), int(m.group(2))
    year = 2000 + yy
    now = int(today or time.gmtime().tm_year)
    if not (1 <= mm <= 12):
        return None
    if year < 1991 or year > now + 1:
        return None
    return year


def year_from_venue(venue: Any) -> int | None:
    m = _YEAR_RE.search(str(venue or ""))
    return int(m.group(1)) if m else None


def _year_from_pdf_text(text: str) -> int | None:
    """从 PDF 首页文本提取正式出版年：复用既有 `published.extract` 的证据链。"""
    if not text:
        return None
    try:
        from labs_ingest import published as _pub
        got = _pub.extract(text)
        y = got.get("year") if got else None
        return int(y) if str(y or "").isdigit() else None
    except Exception:
        return None


def normalize_year(meta: dict, *, pdf_text: str = "", published_year=None,
                   crossref_year=None, bib_year=None, today: int | None = None) -> dict:
    """多源年份归一（不只 arXiv）。

    证据优先级（高 → 低）：
      1. 用户显式锁定/编辑（meta.year_source=manual/user）——不覆盖；
      2. Crossref/DataCite 的正式出版年；
      3. PDF 首页/版权页/会议页眉（`published.extract`，本地文本层；可选 OCR/LLM）；
      4. 期刊/会议 venue 字符串里的年份（限定 19xx/20xx，且必须是 venue 字段）；
      5. BibTeX/ref.bib 的 year；
      6. arXiv 提交年（**仅作弱证据**，预印本提交年可能早于正式出版年）；
      7. 现有 meta.year（无 provenance 时最低，仅用于无冲突时保留）。

    规则：强出版证据与弱 arXiv 冲突时以强证据为准；无任何证据时留空，
    **绝不使用当前年兜底**。返回 `{year, source, conflict, evidence, ...}`。
    """
    now = int(today or time.gmtime().tm_year)
    raw = meta.get("year")
    try:
        current = int(raw) if raw not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        current = None
    ax_raw = str(meta.get("arxiv") or "").strip()
    doi = str(meta.get("doi") or "").strip()
    ax = ax_raw or doi
    ay = arxiv_year(ax, today=now)
    _arxiv_like = bool(ax_raw) or bool(re.search(r"arxiv", doi, re.I))
    invalid = bool(_arxiv_like and ax and ay is None and
                   (bool(re.search(r"\d{4}\.\d{4,5}", ax)) or bool(ax_raw)))
    venue_y = year_from_venue(meta.get("venue"))
    pdf_y = int(published_year) if str(published_year or "").isdigit() else None
    if pdf_y is None and pdf_text:
        pdf_y = _year_from_pdf_text(pdf_text)
    cross_y = int(crossref_year) if str(crossref_year or "").isdigit() else None
    bib_y = int(bib_year) if str(bib_year or "").isdigit() else None

    evidence = []
    for name, y in (("crossref", cross_y), ("pdf", pdf_y), ("venue", venue_y),
                    ("bib", bib_y), ("arxiv", ay)):
        if y and 1900 < y <= now + 1:
            evidence.append({"source": name, "year": int(y)})
    manual = str(meta.get("year_source") or "").lower() in ("manual", "user", "meta-edit")
    strong = [(name, y) for name, y in (("crossref", cross_y), ("pdf", pdf_y),
                                         ("venue", venue_y), ("bib", bib_y)) if y]
    source = ""
    conflict = ""
    if manual and current:
        source = "manual"
    elif strong:
        # 多个强证据取年份中位数（避免单一 OCR 误读）；若 current 与之一致/差 1 保留
        vals = sorted(y for _, y in strong)
        pick = vals[len(vals) // 2]
        pick_src = next(name for name, y in strong if y == pick)
        if current is not None and abs(current - pick) <= 1:
            source = pick_src if current == pick else "meta+strong"
            pick = current
        else:
            source = pick_src
            conflict = f"meta year {raw} vs {pick_src} {pick}" if current is not None else ""
            current = pick
    elif ay is not None:
        # 没有正式出版证据：arXiv 提交年可以纠正明显错误的当前年，但标注弱证据
        if current is None or abs(current - ay) > 1:
            if current is not None:
                conflict = f"meta year {raw} vs arXiv {ay}"
            source = "arxiv"
            current = ay
        else:
            source = "meta" if not manual else source
    elif current is not None:
        if current > now + 1:
            conflict = f"future meta year {current}"
            current = None
            source = "unknown"
        else:
            source = "meta"
    if invalid and current is not None and not strong and current >= now:
        # 非法 arXiv 编号 + 无正式出版证据：当前年不能当作出版年
        conflict = f"invalid arXiv id and current/future meta year {current}"
        current = None
        source = "unknown"
    return {"year": current, "arxiv_year": ay, "venue_year": venue_y,
            "pdf_year": pdf_y, "crossref_year": cross_y, "bib_year": bib_y,
            "source": source, "conflict": conflict, "invalid_arxiv": invalid,
            "evidence": evidence}
