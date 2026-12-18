"""预印本 → 正式发表信息（v1.19.0，R18-④）。

用户原话："很多文章是预印本下载的，但后续已经发表了，我希望 PDF 已有正式发表信息的文章，
引用格式不再是预印本格式，而是正式发表的格式（PDF 首页通常有这块信息，可以通过 OCR 做扎实，
不要有漏网之鱼）"。

四层漏斗（逐层降级，**只认 PDF 首页证据**，不猜）：
  P1 文本层正则：DOI / 期刊卷期页 / 会议名 / 出版社 / 版权年
  P2 OCR 兜底：没有文本层（扫描页）时对首页上半部分做本地 OCR，再走同一套正则
  P3 LLM 结构化：P1/P2 只拿到零碎线索时，让模型从首页文本里抽成结构化字段（带证据片段）
  P4 不猜：仍无证据 → 保持 preprint，标 `published.status="unknown"`

落库：`meta.json.published = {venue, doi, year, volume, pages, publisher, kind,
confidence, evidence, source}`，同时**升级** venue/doi/year/pages/publisher 供引用使用。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from labs_core import files as F

# ------------------------------------------------------------------ 正则族
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]{4,})", re.I)
DOI_URL_RE = re.compile(r"https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/\S+)", re.I)

# ⚠️ 只认**首页页眉带 / 页脚带**里的证据：正文里出现的 "nature of …" "computer science" 不是发表信息。
# 实测（v1.19.0 首轮 dry-run 40 篇）：全页搜索会把 "the autoregressive nature of LLMs" 判成 Nature、
# 把 "Computer Science" 判成 Science，还会把论文里举例用的占位 DOI（10.1145/nnnnnnn.nnnnnnn）当真。
JOURNAL_RE = re.compile(
    r"(?:published\s+(?:in|at)\s*[:\-]?\s*)?"
    r"(IEEE\s+Transactions\s+on\s+[A-Z][A-Za-z&\s]{2,60}"
    r"|IEEE\s+Journal\s+of\s+[A-Z][A-Za-z&\s]{2,60}"
    r"|Journal\s+of\s+Lightwave\s+Technology"
    r"|Optics\s+Express|Optics\s+Letters|Biomedical\s+Optics\s+Express"
    r"|Photonics\s+(?:Research|Technology\s+Letters)"
    r"|Nature\s+(?:Communications|Photonics|Electronics|Materials|Physics|"
    r"Machine\s+Intelligence|Biotechnology|Methods|Reviews\s+Physics)"
    r"|Science\s+Advances"
    r"|Physical\s+Review\s+[A-Z]"
    r"|ACM\s+Transactions\s+on\s+[A-Z][A-Za-z\s]{2,50}"
    r"|Applied\s+Physics\s+Letters|Journal\s+of\s+Applied\s+Physics"
    r"|IEEE\s+Communications\s+(?:Letters|Magazine)"
    r"|Journal\s+on\s+Selected\s+Areas\s+in\s+Communications)")

# 顶部/底部实段里出现 "© 2024 Nature" 这类才认裸 Nature/Science
BARE_VENUE_RE = re.compile(r"(?:©|\(c\)|copyright)\s*((?:19|20)\d\d)\s*,?\s*"
                           r"(Nature|Science|IEEE|ACM|Optica|OSA|Springer|Elsevier)\b", re.I)

CONF_RE = re.compile(
    r"((?:Proceedings|Proc\.)\s+of\s+the\s+[0-9A-Za-z\-–'\s,.:&]{6,120}"
    r"|[A-Z][A-Za-z&\-\s]{2,40}(?:Conference|Symposium|Workshop)\s+on\s+[A-Za-z\-,\s&]{3,80}"
    r"|(?:ACM\s+)?(?:SIGCOMM|SOSP|OSDI|NSDI|EuroSys|ASPLOS|MICRO|ISCA|HPCA|SC|ATC|FAST|SIGMOD|VLDB|KDD|NeurIPS|ICML|ICLR|CVPR|ICCV|AAAI|IJCAI|OSA\s+OFC|OFC|ECOC|CLEO|IPC|HotOS|HotNets|SoCC|PODC)\s*'?\d{2,4}"
    r"|Optical\s+Fiber\s+Communication\s+Conference)",
    re.I)

VOLPAGES_RE = re.compile(
    r"vol(?:ume)?\.?\s*(\d{1,4})[^\n]{0,40}?"
    r"(?:no\.?|issue)\s*(\d{1,4})[^\n]{0,60}?"
    r"(?:pp?\.?\s*(\d{1,5})\s*[-–—]\s*(\d{1,5}))?", re.I)
PAGES_ONLY_RE = re.compile(r"\bpp?\.\s*(\d{1,5})\s*[-–—]\s*(\d{1,5})", re.I)
YEAR_RE = re.compile(r"\b(19[89]\d|20[0-4]\d)\b")
COPYRIGHT_RE = re.compile(r"(?:©|\(c\)|copyright)\s*((?:19|20)\d\d)", re.I)
ACCEPT_RE = re.compile(r"(?:accepted|to\s+appear|published)\s+(?:to|in|at)\s+([A-Z][A-Za-z\-,\s&':.]{4,90})", re.I)
PUBLISHER_RE = re.compile(r"\b(IEEE|ACM|Optica|OSA|Springer|Elsevier|Wiley|Nature Publishing Group|USENIX|APS)\b")


def _clean(s: str, limit: int = 160) -> str:
    t = re.sub(r"\s+", " ", (s or "")).strip(" ,;:-–—")
    if len(t) <= limit:
        return t
    cut = t[:limit]
    if " " in cut[limit // 2:]:                    # 截断点回退到词边界，别留半个词
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-–—")


COPYRIGHT_LINE_RE = re.compile(
    r"(?:©|\(c\)|copyright)\s*((?:19|20)\d{2})\s*,?\s*"
    r"(IEEE|ACM|Optica|OSA|Springer|Elsevier|Wiley|USENIX|APS|Nature|Science|The Optical Society)"
    r"([^\n]{0,120})", re.I)
PROC_LINE_RE = re.compile(r"((?:Proc\.|Proceedings)\s+of\s+(?:the\s+)?[^\n]{6,120})", re.I)
ACCEPT_LINE_RE = re.compile(
    r"((?:accepted|to\s+appear|published)\s+(?:for\s+publication\s+)?(?:to|in|at)\s+"
    r"[^\n]{4,110})", re.I)
CONF_ACRONYM_RE = re.compile(
    r"\b(SIGCOMM|SOSP|OSDI|NSDI|EuroSys|ASPLOS|MICRO|ISCA|HPCA|ATC|FAST|SIGMOD|VLDB|KDD|"
    r"NeurIPS|ICML|ICLR|CVPR|ICCV|AAAI|IJCAI|OFC|ECOC|CLEO|HotOS|HotNets|SoCC|PODC)"
    r"\s*['’]?\s*(20\d\d)\b")

# 页眉里的**完整会议名**：只在首页前 700 字里认，避免正文/参考文献"提到"某会议造成误报。
#   OFC 版式实测："Optical Fiber Communication Conference (OFC) © Th4C.6.pdf 2026 Optica Publishing Group"
#   ICC 版式实测："2025 IEEE International Conference on Communications ICN Performance …"
CONF_CUE_RE = re.compile(
    r"(?:published\s+as\s+a\s+conference\s+paper\s+at|published\s+(?:at|in)|"
    r"accepted\s+(?:to|at|for\s+publication\s+(?:in|at))|to\s+appear\s+in|"
    r"appears\s+in|in\s+the\s+proceedings\s+of|proceedings\s+of\s+the)"
    r"[^\n]{0,60}?\b(SIGCOMM|SOSP|OSDI|NSDI|EuroSys|ASPLOS|MICRO|ISCA|HPCA|ATC|FAST|"
    r"SIGMOD|VLDB|KDD|NeurIPS|ICML|ICLR|CVPR|ICCV|AAAI|IJCAI|OFC|ECOC|CLEO|HotOS|"
    r"HotNets|SoCC|PODC)\s*['’]?\s*(20\d\d)\b", re.I)

# Optica 系会议页眉实测："W1H.5 OFC 2026 © Optica Publishing Group 2026 …"
# （论文号 + 会议缩写 + 年份 + 出版社，年份不在 © 后面，所以原先的版权行规则全漏）
OPTICA_HEAD_RE = re.compile(
    r"\b(OFC|ECOC|CLEO(?:-PR)?|ACP|OECC|IPR|SIGCOMM|INFOCOM)\s+((?:19|20)\d\d)\b", re.I)

OFC_HEAD_RE = re.compile(
    r"Optical\s+Fiber\s+Communication\s+Conference\b[^\n]{0,50}?\b((?:19|20)\d\d)\b", re.I)
# 已知 IEEE 会议全名（页眉常与论文标题连成一行，长名优先匹配；不在表里就只取 "on 后 1-2 个词"）
IEEE_CONF_NAMES = (
    "International Conference on Communications",
    "International Conference on Computer Communications",
    "International Conference on Sensing, Communication, and Networking",
    "International Conference on Acoustics, Speech and Signal Processing",
    "International Conference on Network Protocols",
    "International Symposium on Computers and Communications",
)
IEEE_CONF_HEAD_RE = re.compile(
    r"\b((?:19|20)\d\d)\s+IEEE\s+(.{%d,%d})" % (
        20, max(len(n) for n in IEEE_CONF_NAMES)),
    re.I)
HEAD_CHARS = 700

# venue 合法性唯一口径（v1.19.0 收口：原先只在 scripts/fix_published_falsepos.py 里事后清理，
# 生产路径 `extract()`/`run()` 没有校验 → IEEE 版权页 boilerplate 会写成"刊名"：
# "Authorized licensed use limited to: Zhejiang Lab. Downloaded on … Symposium"。
# 现在抽取时就过这道规则，脚本改为复用本函数。）
BAD_VENUE_RE = re.compile(
    r"^(authorized\s+licensed|downloaded\s+on|ieee$|acm$|©|\(c\)|all\s+rights|"
    r"personal\s+use|digital\s+object|doi\b|https?://|restrictions\s+apply|"
    r"to\s+appear|accepted\b|preprint\b|in\s+submission)", re.I)
JUNK_VENUE_RE = re.compile(
    r"(authorized\s+licensed|downloaded\s+on|restrictions\s+apply|ieee\s*xplore|"
    r"personal\s+use\s+of\s+this\s+material|"
    # ACM/NeurIPS 模板占位串（论文还没填会议名时页面本身就是这句话，不能当刊名）
    r"make\s+sure\s+to\s+enter|conference\s+acronym|rights\s+confirmation|"
    r"in\s+submission|preprint,\s+in\s+submission)", re.I)
VENUE_WORD_RE = re.compile(
    r"(conference|symposium|workshop|transactions|journal|letters|express|proceedings|"
    r"magazine|review|communications|optics|photonics|nature|science|advances|ppopp|"
    r"sigcomm|asplos|isca|micro|hpca|osdi|nsdi|eurosys|neurips|icml|iclr|cvpr|aaai|"
    r"jmlr|mlsys|dac|ofc|cleo|ecoc)", re.I)


# 只有出版社/学会名，不是刊名（"IEEE Computer Society" 这类写进引用等于没写）
PUBLISHER_ONLY = {
    "ieee", "acm", "ieee computer society", "computer society", "ieee press", "acm press",
    "optica", "osa", "the optical society", "springer", "elsevier", "wiley", "usenix",
    "aps", "nature publishing group", "ieee xplore", "acm digital library",
}


def venue_ok(venue: str) -> bool:
    """刊名/会议名合法性：不含版权页 boilerplate / 模板占位 / 纯出版社名。

    注意（v1.19.0 第 9 轮修正）：**不再要求"必须含刊名/会议词"**——`Nature`、`ACL`、
    `IEEE/CVF ICCV`、`Image and Vision Computing` 这些真实刊名会被那条规则误杀
    （实测把 5 篇 Nature 论文的合法刊名判成非法）。改由"黑名单 + 出版社单列 + 最短长度"把关，
    刊名词规则只用于**版权行尾巴**这一路（那里最容易粘上正文句子）。
    """
    v = (venue or "").strip().strip(" .,;:")
    if len(v) < 3:                                  # ACL / SC / OSDI 这类缩写要留
        return False
    if re.match(r"^arxiv\b|^bio?rxiv$", v, re.I):    # 预印本平台不是"正式发表刊名"
        return False
    if BAD_VENUE_RE.match(v) or JUNK_VENUE_RE.search(v):
        return False
    return v.lower() not in PUBLISHER_ONLY


def _ieee_conf_name(tail: str) -> str:
    """把页眉里"会议名 + 论文标题"的长串收敛成会议全名；未知名字返回空串（**不猜**）。

    v1.19.0 第 9 轮实证：未知名字按"on 后两个词"截断会产出
    "2023 IEEE International Conference on Analysis and Performance"（真实刊名是 ICC 2023）——
    错刊名比"保持预印本"更糟，所以未知名字一律不采用。
    """
    t = _clean(tail, 160)
    low = t.lower()
    for name in sorted(IEEE_CONF_NAMES, key=len, reverse=True):
        if low.startswith(name.lower()):
            return f"IEEE {name}"
    return ""


def cut_title(venue: str, title: str) -> str:
    """刊名尾巴粘上论文标题时按标题起点切掉（实测 ICC 版式：页眉行把刊名和标题连成一行）。"""
    v = _clean(venue, 160)
    ttl = re.sub(r"\s+", " ", (title or "")).strip()
    if not ttl or len(v) < 12:
        return v
    for n in (24, 16, 10):
        frag = ttl[:n].lower()
        if len(frag) < 8:
            continue
        i = v.lower().find(frag)
        if i > 8:
            return _clean(v[:i], 120)
    return v


_COPY_TAIL_RE = re.compile(
    r"\s*(?:[.;]\s*)?(?:copyright|©|\(c\)|all\s+rights|personal\s+use|"
    r"permission\s+to\s+make|digital\s+object)", re.I)
_PUB_PREFIX_RE = re.compile(
    r"^(?:published\s+(?:as\s+a\s+conference\s+paper\s+)?(?:at|in)\s+|"
    r"published\s+in\s+|accepted\s+(?:to|for\s+publication\s+in|at)\s+|"
    r"to\s+appear\s+in\s+|appears\s+in\s+)", re.I)
_DANGLE_RE = re.compile(r"[\s,]+(?:on|of|for|and|in|at|the|a|an|to|with|by|from)\s*$", re.I)


def normalize_venue(venue: str, title: str = "") -> str:
    """刊名清洗：去版权尾巴/发表前缀/悬空虚词，切掉粘连的论文标题，收敛空白与首尾标点。"""
    v = _clean(venue, 200)
    v = _COPY_TAIL_RE.split(v)[0]
    v = _PUB_PREFIX_RE.sub("", v).strip()
    v = cut_title(v, title)
    for _ in range(3):
        nv = _DANGLE_RE.sub("", v).strip(" ,;:.-")
        if nv == v:
            break
        v = nv
    v = re.sub(r"[\s,]+(?:publication|preprint|pre-print|version|paper|article|"
               r"manuscript|author|authors|email|e-mail|et\s+al\.?|proceedings)$", "",
               v, flags=re.I).strip(" ,;:.-")
    v = re.sub(r"(\w)-\s+(\w)", r"\1\2", v)          # 排版连字符断裂："Perfor- mance" → "Performance"
    v = re.sub(r"^the\s+", "", v, flags=re.I)
    v = re.sub(r"\s{2,}", " ", v).strip(" ,;:.-")
    return v


def extract(text: str, title: str = "") -> dict | None:
    """从**首页文本**里抽正式发表信息。返回 None 表示没有可用证据。

    `title` 只用于**切掉"刊名+标题"连写**（不参与判断有没有证据）。

    只认**不可能出现在正文里的形态**（v1.19.0 首轮实证：全页宽匹配会命中
    "the autoregressive nature of LLMs" → Nature、"Computer Science" → Science、
    论文举例的占位 DOI → 10.1145/nnnnnnn.nnnnnnn）：
      · `© 2026 IEEE/ACM/Optica/Springer/Elsevier/Nature…`（版权行）
      · `DOI: 10.xxxx/…` 或 `https://doi.org/…`（且排除占位符）
      · `Proc./Proceedings of …`、`Accepted/To appear in …`
      · 期刊全名（IEEE Transactions on … / Optics Express / Nature Photonics …）
      · 会议缩写 + 年份（SIGCOMM '24 / OFC 2026）
    """
    if not text or len(text.strip()) < 40:
        return None
    t = text.replace("\u00ad", "").replace("\u200b", "")
    body = t[:4500] + "\n" + (t[-900:] if len(t) > 2400 else "")

    doi = ""
    m = DOI_URL_RE.search(body) or DOI_RE.search(body)
    if m:
        cand = m.group(1).rstrip(".,;)")
        if not re.search(r"nnnn|xxxx|0000\.|1234\.|yyy", cand, re.I):
            doi = cand

    year = venue = publisher = kind = ""
    head = t[:HEAD_CHARS]
    mc = COPYRIGHT_LINE_RE.search(body)
    if mc:
        year = mc.group(1)
        publisher = {"OSA": "Optica", "The Optical Society": "Optica"}.get(mc.group(2), mc.group(2))

    # 候选按可信度排序，取**第一个过 venue_ok 的**（不再"第一个非空就用"——
    # IEEE 版权页尾巴"Authorized licensed…Symposium"含会议词，旧逻辑会当成刊名写进引用）
    cands: list[tuple[str, str, str, str]] = []          # (venue, kind, year, publisher)
    _top = t[:240]
    moc = OPTICA_HEAD_RE.search(_top)
    if moc and re.search(r"(optica|osa|©|optics express)", _top, re.I):
        cands.append((f"{moc.group(1).upper()} {moc.group(2)}", "inproceedings",
                      moc.group(2), "Optica"))
    mofc = OFC_HEAD_RE.search(head)
    if mofc:
        cands.append((f"OFC {mofc.group(1)}", "inproceedings", mofc.group(1), "Optica"))
    mconf = IEEE_CONF_HEAD_RE.search(head)
    if mconf:
        _nm = _ieee_conf_name(mconf.group(2))
        if _nm:
            cands.append((_nm, "inproceedings", mconf.group(1), "IEEE"))
    if mc:
        tail = _clean(mc.group(3), 120)
        if VENUE_WORD_RE.search(tail):        # 版权行尾巴只有"看着像刊名"才作为候选
            cands.append((tail, "inproceedings" if re.search(
                r"conference|symposium|workshop|proceedings", tail, re.I) else "article", "", ""))
    mj = JOURNAL_RE.search(t[:HEAD_CHARS]) or (JOURNAL_RE.search(t[-900:]) if len(t) > 2400 else None)
    if mj:
        cands.append((_clean(mj.group(1), 120), "article", "", ""))
    mp = PROC_LINE_RE.search(body)
    if mp:
        cands.append((_clean(mp.group(1), 140), "inproceedings", "", ""))
    ma = ACCEPT_LINE_RE.search(body)
    if ma:
        v_ma = _clean(ma.group(1), 120)
        cands.append((v_ma, "inproceedings" if re.search(
            r"conference|symposium|workshop|proc", v_ma, re.I) else "article", "", ""))
    mca = CONF_CUE_RE.search(body)
    if mca:
        cands.append((f"{mca.group(1)} {mca.group(2)}", "inproceedings", mca.group(2), ""))

    for _v, _k, _y, _p in cands:
        _v = normalize_venue(_v, title)
        if venue_ok(_v):
            venue, kind = _v, _k or kind
            year = year or _y
            publisher = publisher or _p
            break
    if not venue:
        return None
    if not kind:
        kind = "article" if re.search(r"transactions|journal|letters|express|nature|science",
                                      venue, re.I) else "inproceedings"

    volume = pages = ""
    mv = VOLPAGES_RE.search(body)
    if mv:
        volume = mv.group(1) or ""
        if mv.group(3) and mv.group(4):
            pages = f"{mv.group(3)}–{mv.group(4)}"
    if not pages:
        mp2 = PAGES_ONLY_RE.search(body)
        if mp2:
            pages = f"{mp2.group(1)}–{mp2.group(2)}"
    if not year:
        my = COPYRIGHT_RE.search(body) or YEAR_RE.search(body[:600])
        if my:
            year = my.group(1)

    score = 0.0
    if doi:
        score += 0.45
    if mc:
        score += 0.35
    elif PROC_LINE_RE.search(body) or JOURNAL_RE.search(body):
        score += 0.3
    elif ACCEPT_LINE_RE.search(body) or CONF_CUE_RE.search(body):
        # 会议缩写出现在**首页顶部**（"Published as a conference paper at ICLR 2022"）时
        # 可信度与 "Proc. of …" 同级；只在正文里被提到才算弱证据（v1.19.0 第 9 轮：
        # 旧口径 0.22 一律低于 min_conf=0.3，导致 ICLR/NeurIPS 类页眉全被丢掉）
        score += 0.3 if (CONF_CUE_RE.search(t[:HEAD_CHARS]) or OFC_HEAD_RE.search(t[:HEAD_CHARS])
                         or IEEE_CONF_HEAD_RE.search(t[:HEAD_CHARS])) else 0.22
    if volume or pages:
        score += 0.1
    if year:
        score += 0.05
    evidence = ""
    for pat in (COPYRIGHT_LINE_RE, DOI_URL_RE, DOI_RE, JOURNAL_RE, PROC_LINE_RE,
                OFC_HEAD_RE, IEEE_CONF_HEAD_RE, ACCEPT_LINE_RE, CONF_CUE_RE):
        mm = pat.search(t[:HEAD_CHARS] if pat in (OFC_HEAD_RE, IEEE_CONF_HEAD_RE) else body)
        if mm:
            evidence = _clean(body[max(0, mm.start() - 30):mm.end() + 30], 200)
            break
    return {"venue": venue, "doi": doi, "year": year, "volume": volume, "pages": pages,
            "publisher": publisher, "kind": kind, "confidence": round(min(1.0, score), 2),
            "evidence": evidence}


def _page1_text(settings, doc_id: str, conn) -> str:
    row = conn.execute("SELECT lines_json FROM page_layout WHERE doc_id=? AND page=1",
                       (doc_id,)).fetchone()
    if row and row["lines_json"]:
        try:
            lines = json.loads(row["lines_json"])
            txt = " ".join((x.get("t") or "") for x in lines if isinstance(x, dict))
            if len(txt.strip()) >= 80:
                return txt
        except Exception:
            pass
    return ""


def _page1_ocr(settings, doc_id: str) -> str:
    """没有文本层时：渲染首页上半部分 → 本地 OCR（不联网）。"""
    try:
        from labs_reading import labels as _labels
        from labs_reading import render as _render
        png = _render.crop_png(settings, doc_id, 1,
                               {"x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 0.5}, dpi=200)
        boxes = _labels.ocr_boxes(png)
        return " ".join(str(b.get("text") or "") for b in boxes)
    except Exception:
        return ""


PUB_PROMPT = """下面是一篇论文**首页**的文字（可能来自文本层或 OCR，顺序可能略乱）。
请判断它是否已经被**正式发表**（期刊/会议），并抽取出版信息。

只输出 JSON，不要解释：
{{"published": true/false,
  "venue": "期刊或会议全名（英文原文）", "doi": "", "year": "", "volume": "", "pages": "",
  "publisher": "", "kind": "article|inproceedings",
  "evidence": "原文中支持判断的那一小段（必须逐字摘录，20–80 字符）"}}

规则：
1. **只认这段文字里出现过的信息**，不许凭记忆补全；不确定就把对应字段留空串。
2. `published=false` 的情形：只有 arXiv 编号/预印本字样、只有"submitted to"、或完全没有出版信息。
3. `evidence` 必须能在原文里逐字找到（我们会做子串校验，找不到就作废）。

【首页文字】
{text}
"""


def _llm_extract(settings, llm, text: str) -> dict | None:
    """P3：LLM 结构化抽取（带**证据子串校验**，防幻觉）。"""
    from labs_llm import prompts as _pr
    try:
        import json as _json
        res = llm.chat("figure_ocr", [{"role": "user", "content": PUB_PROMPT.format(
            text=text[:3500])}], json_mode=True, max_tokens=500, temperature=0.0,
            thinking="off", timeout=60)
        data = _json.loads(getattr(res, "text", "") or "{}")
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("published"):
        return None
    ev = str(data.get("evidence") or "").strip()
    norm = re.sub(r"\s+", " ", text)
    if ev and re.sub(r"\s+", " ", ev)[:40] not in norm:
        return None                      # 证据对不上原文 → 视为幻觉，丢弃
    venue = str(data.get("venue") or "").strip()
    if not venue or not venue_ok(venue):
        return None                      # LLM 也可能吐出 "IEEE"/copyright boilerplate
    return {"venue": venue[:120], "doi": str(data.get("doi") or "")[:80],
            "year": str(data.get("year") or "")[:4], "volume": str(data.get("volume") or "")[:16],
            "pages": str(data.get("pages") or "")[:24],
            "publisher": str(data.get("publisher") or "")[:40],
            "kind": "article" if str(data.get("kind") or "") == "article" else "inproceedings",
            "confidence": 0.55, "evidence": ev[:200]}


def run(settings, *, limit: int = 0, dry_run: bool = False, min_conf: float = 0.3,
        only: list[str] | None = None, use_llm: bool = True) -> dict:
    """扫描"预印本/空 venue"的论文，抽正式发表信息并落 meta。"""
    from labs_core import store
    conn = store.connect(settings)
    try:
        rows = conn.execute(
            "SELECT doc_id, venue, doi, meta_json FROM documents").fetchall()
        cands = []
        for r in rows:
            v = str(r["venue"] or "").strip()
            if only and r["doc_id"] not in only:
                continue
            if v and "arxiv" not in v.lower() and v.lower() not in ("", "biorxiv"):
                continue
            cands.append(r)
        if limit:
            cands = cands[:limit]
        _llm = None
        stats = {"candidates": len(cands), "text_layer": 0, "ocr": 0, "found": 0,
                 "no_evidence": 0, "below_conf": 0, "written": 0, "by_source": {}}
        items = []
        for r in cands:
            did = r["doc_id"]
            txt = _page1_text(settings, did, conn)
            src = "text"
            if len(txt.strip()) < 80:
                txt = _page1_ocr(settings, did)
                src = "ocr"
                if txt.strip():
                    stats["ocr"] += 1
            else:
                stats["text_layer"] += 1
            got = extract(txt)
            if not got and use_llm and txt.strip():
                # P3：正则什么都没抓到，但页面里可能有 "Published in…/DOI…" 的变体形态
                if re.search(r"doi|©|\(c\)|publish|accept|proceedings|conference|journal",
                             txt, re.I):
                    if _llm is None:
                        from labs_llm.client import LLM as _LLMCls
                        _llm = _LLMCls(settings).__enter__()
                    got = _llm_extract(settings, _llm, txt)
                    if got:
                        src = src + "+llm"
            if got and not venue_ok(str(got.get("venue") or "")):
                got = None                # 兜底：任何来源的非法刊名都不落库（W48）
            if not got:
                stats["no_evidence"] += 1
                items.append({"doc_id": did, "status": "unknown"})
                continue
            stats["found"] += 1
            stats["by_source"][src] = stats["by_source"].get(src, 0) + 1
            if got["confidence"] < min_conf:
                stats["below_conf"] += 1
                items.append({"doc_id": did, "status": "low_conf", **got})
                continue
            items.append({"doc_id": did, "status": "ok", "source": src, **got})
            if dry_run:
                continue
            _write_published(settings, did, got, src)
            stats["written"] += 1
        stats["ok_items"] = [x for x in items if x.get("status") == "ok"][:40]
        if _llm is not None:
            try:
                _llm.__exit__(None, None, None)
            except Exception:
                pass
        return {"ok": True, "dry_run": dry_run, "stats": stats, "items": items[:200]}
    finally:
        conn.close()


def _write_published(settings, doc_id: str, got: dict, source: str) -> None:
    domain, pid = F.split_doc_id(doc_id)
    pdir = F.paper_dir(settings, domain, pid)
    mp = pdir / "meta.json"
    if not mp.exists():
        return
    meta = json.loads(mp.read_text(encoding="utf-8")) or {}
    prev = meta.get("published") or {}
    if str(prev.get("source")) == "manual":
        return                                   # 人工指定优先，机器不覆盖
    meta["published"] = {
        "venue": got.get("venue") or "", "doi": got.get("doi") or "",
        "year": got.get("year") or "", "volume": got.get("volume") or "",
        "pages": got.get("pages") or "", "publisher": got.get("publisher") or "",
        "kind": got.get("kind") or "", "confidence": got.get("confidence"),
        "evidence": got.get("evidence") or "", "source": source,
        "status": "published", "updated": __import__("labs_core.store",
                                                     fromlist=["x"]).now(),
    }
    # 只升不降：先记下原始 venue，方便回溯/回退
    meta.setdefault("venue_preprint", meta.get("venue") or "")
    if got.get("venue"):
        meta["venue"] = got["venue"]
    if got.get("doi"):
        meta["doi"] = got["doi"]
    if got.get("year"):
        meta["year"] = got["year"]
    if got.get("pages"):
        meta["pages"] = got["pages"]
    if got.get("publisher"):
        meta["publisher"] = got["publisher"]
    F.atomic_write_json(mp, meta)
    # v1.19.0 修：**索引同步**。旧实现只改 meta.json，`documents.venue` 不变 →
    # 下一篇 `run()` 又把它当"预印本候选"重复处理（实测 15 篇被反复扫描，
    # 库里 published 计数永远不涨）。这里把关键字段写回索引行。
    try:
        from labs_core import store as _store
        _conn = _store.connect(settings)
        try:
            _conn.execute(
                "UPDATE documents SET venue=?, doi=?, year=?, status=status WHERE doc_id=?",
                (meta.get("venue") or "", meta.get("doi") or "",
                 meta.get("year") or "", doc_id))
            _conn.execute("UPDATE documents SET meta_json=? WHERE doc_id=?",
                          (__import__("json").dumps(meta, ensure_ascii=False), doc_id))
            _conn.commit()
        finally:
            _conn.close()
    except Exception:
        pass
