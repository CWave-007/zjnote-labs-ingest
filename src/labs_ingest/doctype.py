"""文档类型判定（B2-02 / v1.47.0 第四十九轮）。

## 为什么单开一个模块

方案 §2.2「非标准 PDF 为什么没弹性」的**第一层根因**是库内没有类型语义：
`meta["type"]` 在两条入库路径上硬编码 `"paper"`（`ingest/import_.py:780`、
`ingest/zotero.py:187`），`documents` 表也没有类型列 → 全库 **1466/1466 都是 paper**。
后果是学位论文/专著/报告被"静默按论文处理"：引用走 `journal={arXiv preprint}` 兜底、
按 article 的必填集校验、UI 也改不了类型。

本模块只做**一件事**：`detect()` 给出一篇文档的 `doc_type`（paper/thesis/book/report/
slides/unknown）与置信度，供入库时写进 `meta.json`（`doc_type`/`meta_status`）与
`documents.doc_type`。它**不改**分类（`ingest/classify.py` 管学科方向），也不改引用渲染
（`core/cite.py` 的 `_pub_type` 仍是唯一出口）—— 两者互不参与对方的判定。

## 三条硬约束（方案 §7.1「正优化」四条件 + task-47 B2-02）

1. **确定性规则优先**：`detect()` 是**纯函数**（同一入参两次调用返回逐字段相同的 dict），
   纯本地、零 I/O（除非显式给 `pdf_path` 且文本信号不足），零模型调用；
2. **LLM 可选且默认关**：只有 `use_llm=True` 且传入 `llm` 才会调模型；生产调用点
   （`import_.py`）**不传**，默认路径一次模型调用都没有；
3. **判不准 → `unknown` + 低置信度**：宁可 `pending`，也不许"猜成论文"
   （I3：抽不到就 unknown，不阻断阅读/检索/翻译/笔记）。

## 确定性判据（按优先级，命中即返回；`signals` 逐条记录依据）

| 类型 | 判据 |
|---|---|
| thesis | 中文：`学位论文/学位授予/指导教师/中图分类号/答辩委员会/硕士(博士)学位`（≥2 类或带 CNKI/万方 ⇒ 高置信）；英文：`Dissertation/Thesis` **且** `degree of / partial fulfillment / supervisor` 类上下文 |
| book | ISBN-10/13（高置信）；或 `页数>150 且无摘要` 且出现 `出版社/版权/Copyright/著/第N章/Chapter N` |
| report | 标题含 `Technical Report/技术报告/白皮书/RFC nnnn/TR-nnnn`（高置信）；正文含且无强论文证据（低置信） |
| paper | `arXiv/DOI` + 摘要段 + `页数<40`（References 作加分信号）；退化档位见 `_paper_evidence` |
| slides | 横向页面占比 ≥0.6 且每页字数极少（`pdf_stats` 或首页探测；可选、低置信度） |
| unknown | 全不中（confidence=0.2） |

**编码异常兜底**（用户实测的 CNKI 学位论文：标题是 `%E7%94%B5%E5%8A%A8…` 百分号编码）：
标题看起来像百分号编码/替换符时，`detect()` 会把 PDF 元数据 `/Title` 与首页文本一起纳入证据
（有界：≤3 页；`_probe_pdf` 线程 + 10 s 超时），仍判不准就落 `unknown`。

## 与「不回填」的关系

本模块只负责**新入库**的判定；存量 1466 篇的 `doc_type` 保持 NULL。回填是 B2-03 的受控
CLI（dry-run/apply 两档），不在本模块。
"""
from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

# 允许的类型集合（顺序即 UI 展示顺序）；`unknown` 是合法值，不是"缺省错误"。
DOC_TYPES = ("paper", "thesis", "book", "report", "slides", "unknown")
# 元数据状态：pending=待人工/待补全；confirmed=判定与元数据都可信。
META_STATUSES = ("pending", "confirmed")

# ---------------------------------------------------------------------------
# 判据正则（全部离线、可离线断言）
# ---------------------------------------------------------------------------

# arXiv 号：新式 2402.12742（可带 v2）/ 旧式 hep-th/9901001。
# 前界只排"字母/数字"：`10.48550/arXiv.2407.21783`、`arXiv:2407.21783` 里的 `2407.21783`
# 前面分别是 `/`、`.`、`:`，都必须能命中（真库 3 篇 arXiv 文献的 arxiv 字段就是这个形态）。
_ARXIV_RE = re.compile(r"(?i)(?<![\w])(\d{4}\.\d{4,5})(?:v\d+)?(?![\w.])")
_DOI_RE = re.compile(r"(?i)\b10\.\d{4,9}/[^\s\"'<>]+")
_ABSTRACT_RE = re.compile(r"(?i)(?:\babstract\b|摘\s*要)")
_REFS_RE = re.compile(r"(?i)(?:\breferences\b|\bbibliography\b|参考文献)")

# 学位论文（中文）：CNKI/万方那套首页元素
_THESIS_CN_RE = re.compile(
    r"(学位论文|学位授予|指导教师|中图分类号|答辩委员会|硕士学位|博士学位"
    r"|申请[^。\n]{0,8}学位|本科毕业论文|培养单位|学科专业)")
_CNKI_RE = re.compile(r"(?i)(cnki|中国知网|万方数据|万方)")
# 学位论文（英文）：单独一个 "thesis" 不算，必须有学位/答辩上下文。
# 真库实测：`degree of` 会把"degree of parallelism/freedom"这类正文短语算进来
# （2 篇 ACL/系统论文被误判 thesis），所以这里把 `degree of` 收紧成学位词表。
_THESIS_EN_RE = re.compile(r"(?i)\b(dissertation|thesis)\b")
_THESIS_EN_CTX_RE = re.compile(
    r"(?i)(degree\s+of\s+(doctor|master|bachelor|philosophy|science|engineering|arts|education|medicine)"
    r"|doctor\s+of\s+philosophy|master\s+of\s+(science|engineering|arts|education|medicine|philosophy)"
    r"|bachelor\s+of\s+\w+|submitted\s+in\s+partial\s+fulfillment|in\s+partial\s+fulfillment"
    r"|(supervisor|advisor)\s*[:：]|graduate\s+school|faculty\s+of\s+(graduate|engineering|science))")

# 专著
_ISBN_RE = re.compile(
    r"(?i)\bISBN(?:-1[03])?\s*[:：]?\s*(?:97[89][\s\-]?)?[\dXx][\d\s\-]{8,16}[\dXx]\b")
_BOOK_CTX_RE = re.compile(
    r"(?i)(出版社|出版发行|图书在版编目|\bCIP\b|版权|copyright|publisher|\bpress\b"
    r"|第\s*[0-9一二三四五六七八九十百]{1,3}\s*章|chapter\s+\d+|著\b|\bISBN\b)")

# 报告
_REPORT_RE = re.compile(
    r"(?i)(technical\s+report|tech\.?\s*report|技术报告|白皮书|white\s*paper"
    r"|\bRFC\s*\d{3,5}\b|\bTR[-\s]?\d{3,4}\b)")

# 幻灯片（文本侧弱信号；主判据是页面几何）
_SLIDES_TEXT_RE = re.compile(r"(?i)(\bslides?\b|\bppt\b|powerpoint|presentation\s+slides)")

# 百分号编码 / 替换符（标题乱码的两种典型形态）
_PCT_RE = re.compile(r"%[0-9A-Fa-f]{2}")

_UNKNOWN_CONF = 0.2


def _norm(s: Any) -> str:
    return " ".join(str(s or "").split())


def _meta_text(meta: dict, *keys: str) -> str:
    return _norm(" ".join(str((meta or {}).get(k) or "") for k in keys))


def looks_encoded(text: str) -> bool:
    """标题是不是**百分号编码/替换符**乱码（用户实报的 CNKI 用例）。

    与 `titlefix.looks_garbled()`（排版碎裂）互补：那种判据看"单字母大写 token"，
    对 `%E7%94%B5%E5%8A%A8…` 这种**一长串百分号转义**完全不敏感。
    """
    t = str(text or "")
    if len(_PCT_RE.findall(t)) >= 3:
        return True
    return t.count("\ufffd") >= 2


def looks_garbled_title(title: str) -> bool:
    """标题可信度（复用 `titlefix` 的排版碎裂判据；不可用时退化为空判）。"""
    try:
        from labs_bibverify import titlefix as _tf
        return bool(_tf.looks_garbled(title))
    except Exception:                                            # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 各类判据
# ---------------------------------------------------------------------------

def _arxiv_of(meta: dict, blob: str) -> str:
    for key in ("arxiv", "eprint"):
        v = _norm((meta or {}).get(key))
        if v:
            m = _ARXIV_RE.search(v)
            return m.group(1) if m else v
    m = _ARXIV_RE.search(blob)
    return m.group(1) if m else ""


def _doi_of(meta: dict, blob: str) -> str:
    v = _norm((meta or {}).get("doi"))
    if v:
        m = _DOI_RE.search(v)
        return m.group(0) if m else v
    m = _DOI_RE.search(blob)
    return m.group(0) if m else ""


def _thesis_evidence(meta: dict, blob: str, signals: list[str]) -> float | None:
    """学位论文证据。返回置信度；不命中返回 None。

    为什么中文判据与英文判据**不对称**：中文首页元素（学位授予/指导教师/中图分类号）
    是 CNKI 学位论文的固定版式，命中即高置信；英文里 "thesis/dissertation" 可以出现在
    论文正文（"in this thesis"），所以必须叠加学位/答辩上下文才认。
    """
    cn = sorted(set(_THESIS_CN_RE.findall(blob)))
    cnki = bool(_CNKI_RE.search(blob)) or bool(
        _CNKI_RE.search(_meta_text(meta, "authors", "venue", "publisher")))
    if cn:
        signals.append("thesis:中文特征=" + "/".join(cn[:5]))
        if cnki:
            signals.append("thesis:CNKI/万方特征")
        # ≥2 类首页元素，或带 CNKI/万方水印 ⇒ 高置信；只中 1 类（如正文提到"学位论文"）⇒ 中置信
        return 0.92 if (len(cn) >= 2 or cnki) else 0.8
    if _THESIS_EN_RE.search(blob) and _THESIS_EN_CTX_RE.search(blob):
        signals.append("thesis:英文学位上下文")
        return 0.8
    return None


def _book_evidence(meta: dict, blob: str, pages: int | None,
                   has_abstract: bool, signals: list[str]) -> tuple[float, str] | None:
    """专著证据。返回 `(置信度, "isbn"|"weak")`。"""
    m = _ISBN_RE.search(blob)
    if m:
        signals.append("book:ISBN")
        return 0.9, "isbn"
    long_book = pages is not None and int(pages) > 150
    if long_book and not has_abstract:
        ctx = sorted(set(_BOOK_CTX_RE.findall(blob)))
        if ctx:
            signals.append(f"book:页数>{150}且无摘要+出版特征={len(ctx)}")
            return 0.72, "weak"
    return None


def _report_evidence(title_blob: str, blob: str, strong_paper: bool,
                     signals: list[str]) -> float | None:
    """报告证据：标题命中高置信；正文命中只在"没有强论文证据"时兜底。"""
    m = _REPORT_RE.search(title_blob)
    if m:
        signals.append("report:标题特征=" + _norm(m.group(0)))
        return 0.8
    m = _REPORT_RE.search(blob)
    if m and not strong_paper:
        signals.append("report:正文特征=" + _norm(m.group(0)))
        return 0.6
    return None


def _paper_evidence(meta: dict, blob: str, pages: int | None,
                    signals: list[str]) -> float | None:
    """论文证据（分档）。

    · 强：`arXiv/DOI` + 摘要段 + `页数<40`           → 0.95
    · 中：`arXiv/DOI` + 摘要段（页数未知/≥40）      → 0.8
    · 弱：`arXiv/DOI`（无摘要，页数<40）            → 0.7
    · 底：`arXiv/DOI`（只有出版标识，无文本/长文）  → 0.6（真库实测：抽取失败/无 Abstract 词的老 PDF）
    · 摘要段 + `页数<40`（无 arXiv/DOI）            → 0.62
    · 摘要段（长文，无 arXiv/DOI）                  → 0.5
    · References + `页数<40`（无摘要段）            → 0.55（老 PDF 首页无 Abstract 词）
    · 只有 venue（会议/期刊名）                     → 0.5（仅当上面全不中时的兜底）
    """
    ax = _arxiv_of(meta, blob)
    doi = _doi_of(meta, blob)
    has_abs = bool(_ABSTRACT_RE.search(blob))
    has_ref = bool(_REFS_RE.search(blob))
    short = pages is not None and 0 < int(pages) < 40
    if ax or doi:
        tag = "arXiv:" + ax if ax else "DOI"
        if has_abs and short:
            signals.append(tag + " + 摘要段 + 页数<40")
            if has_ref:
                signals.append("References")
            return 0.95
        if has_abs:
            signals.append(tag + " + 摘要段")
            return 0.8
        if short:
            signals.append(tag + " + 页数<40（无摘要段）")
            return 0.7
        signals.append(tag + "（只有出版标识）")
        return 0.6
    if has_abs and short:
        signals.append("摘要段 + 页数<40（无 arXiv/DOI）")
        return 0.62
    if has_abs:
        signals.append("摘要段（无 arXiv/DOI，长文）")
        return 0.5
    if has_ref and short:
        signals.append("References + 页数<40（无摘要段）")
        return 0.55
    venue = _norm(meta.get("venue"))
    if venue and not _BOOK_CTX_RE.search(venue):
        signals.append("venue:" + venue[:40])
        return 0.5
    return None


def _slides_evidence(meta: dict, title_blob: str, blob: str, pages: int | None,
                     stats: dict, signals: list[str]) -> float | None:
    """幻灯片证据：横向页面占比 + 每页字数（几何判据；纯文本侧只作低置信度兜底）。"""
    ratio = stats.get("landscape_ratio")
    avg_chars = stats.get("avg_chars")
    n = stats.get("pages") or pages
    try:
        n_i = int(n) if n else 0
    except Exception:                                            # noqa: BLE001
        n_i = 0
    if ratio is not None:
        try:
            r = float(ratio)
        except Exception:                                        # noqa: BLE001
            r = 0.0
        if r >= 0.6 and n_i >= 5:
            low_text = avg_chars is not None and float(avg_chars) < 400
            if low_text or _SLIDES_TEXT_RE.search(title_blob + " " + blob):
                signals.append(f"slides:横向页占比={r:.2f} 页数={n_i}")
                return 0.8 if low_text else 0.7
    if _SLIDES_TEXT_RE.search(title_blob) and n_i >= 5:
        signals.append("slides:标题/首页含 Slide/PPT 词")
        return 0.5
    return None


# ---------------------------------------------------------------------------
# 有界 PDF 探测（只在"文本信号不足"时走，正常论文路径一次都不走）
# ---------------------------------------------------------------------------

def _probe_pdf(pdf_path: str | Path, *, max_pages: int = 3, timeout: float = 10.0) -> dict:
    """有界读 PDF：首页/次页文本 + 页面几何 + 元数据。失败返回 `{}`。

    为什么要上限：病理 PDF 可能让 pdfplumber 卡到分钟级（`rag/index.py` 里同源实测
    3 页 slides >120 s）。这里开线程 + join(timeout)，超时后**放弃探测**（不影响入库）。
    """
    box: dict = {}

    def _run() -> None:
        try:
            import pdfplumber
            with pdfplumber.open(str(pdf_path)) as doc:
                pages = list(doc.pages)
                n = len(pages)
                if n <= 0:
                    return
                take = pages[:max(1, min(int(max_pages), n))]
                texts: list[str] = []
                chars = 0
                land = 0
                for p in take:
                    try:
                        t = p.extract_text() or ""
                    except Exception:                            # noqa: BLE001
                        t = ""
                    texts.append(t)
                    chars += len(t)
                    try:
                        if float(p.width or 0) > float(p.height or 0):
                            land += 1
                    except Exception:                            # noqa: BLE001
                        pass
                box["pages"] = n
                box["landscape_ratio"] = (land / len(take)) if take else 0.0
                box["avg_chars"] = (chars / len(take)) if take else 0.0
                box["first_text"] = " ".join(texts)[:4000]
                box["meta"] = dict(doc.metadata or {})
        except Exception as e:                                   # noqa: BLE001
            box["error"] = f"{type(e).__name__}: {e}"

    th = threading.Thread(target=_run, name="doctype-probe", daemon=True)
    th.start()
    th.join(timeout)
    return box


# ---------------------------------------------------------------------------
# 主判定
# ---------------------------------------------------------------------------

def detect(meta: dict | None = None, pdf_path: str | Path | None = None,
           text_hint: str = "", *, pages: int | None = None,
           pdf_stats: dict | None = None, probe: bool = True,
           use_llm: bool = False, llm=None) -> dict:
    """判定文档类型。返回 `{"doc_type","confidence","signals","source"}`。

    参数
    ----
    meta        : 入库 meta（读 `title/arxiv/doi/authors/venue` 等；缺失都可以）
    pdf_path    : PDF 路径。**仅当文本信号不足/标题编码异常时**才打开（有界 ≤3 页/10 s）
    text_hint   : 首页/次页正文（入库路径取自 `page_layout`，零额外 PDF 解析）
    pages       : 总页数（入库路径来自 `pdf_preflight`；未知传 None）
    pdf_stats   : 已探测的 `{pages, landscape_ratio, avg_chars, first_text, meta}`（测试/批量抽样注入）
    probe       : `False` 时**禁止**打开 PDF（批量只读抽检用，保证零 I/O 风险）
    use_llm     : 默认关；只有 True 且给了 `llm` 才会在规则全不中时问模型
    """
    meta = dict(meta or {})
    title = _norm(meta.get("title"))
    text = _norm(text_hint)
    stats = dict(pdf_stats or {})
    signals: list[str] = []
    pages_i: int | None
    try:
        pages_i = int(pages) if pages is not None else None
    except Exception:                                            # noqa: BLE001
        pages_i = None

    title_blob = _meta_text(meta, "title")
    pdf_meta_title = ""
    if probe and pdf_path is not None and not stats:
        # 文本/页数不足以判 type 时才探测：空文本、标题编码异常、或"页多但每页字数极少"（疑似 slides）
        need = (not text) or looks_encoded(title) or looks_garbled_title(title)
        if not need and pages_i and pages_i >= 8 and text:
            if len(text) / max(1, min(pages_i, 2)) < 200:
                need = True
        if need:
            got = _probe_pdf(pdf_path)
            if got.get("error"):
                signals.append("pdf:探测失败(" + str(got["error"])[:60] + ")")
            else:
                stats = got
                if got.get("first_text"):
                    text = _norm(text + " " + str(got["first_text"]))
                    signals.append("pdf:首页文本兜底")
                if got.get("pages") and pages_i is None:
                    pages_i = int(got["pages"])
                pdf_meta_title = _norm((got.get("meta") or {}).get("Title"))
    if looks_encoded(title):
        signals.append("title:百分号编码乱码")
    elif looks_garbled_title(title):
        signals.append("title:排版碎裂")
    if pdf_meta_title and not looks_garbled_title(pdf_meta_title):
        title_blob = _norm(title_blob + " " + pdf_meta_title)

    blob = _norm(f"{title} {text}")
    has_abstract = bool(_ABSTRACT_RE.search(blob))

    # ① 学位论文（最高优先：CNKI 学位论文常带 DOI/被引，不能先被 paper 抢走）
    conf = _thesis_evidence(meta, blob, signals)
    if conf is not None:
        return {"doc_type": "thesis", "confidence": conf, "signals": signals, "source": "rules"}

    # ② 幻灯片（几何判据；纯文本侧只 0.5，判不出就继续往下走）
    conf = _slides_evidence(meta, title_blob, blob, pages_i, stats, signals)
    if conf is not None and conf >= 0.6:
        return {"doc_type": "slides", "confidence": conf, "signals": signals, "source": "rules"}

    # ③ 报告（**标题**命中；标题是最干净的类型证据）
    paper = _paper_evidence(meta, blob, pages_i, signals)
    strong_paper = bool(paper is not None and paper >= 0.8)
    conf = _report_evidence(title_blob, blob, strong_paper, signals)
    if conf is not None and conf >= 0.8:
        return {"doc_type": "report", "confidence": conf, "signals": signals, "source": "rules"}

    # ④ 论文（强证据：arXiv/DOI + 摘要段）。
    # 放在 ISBN 之前是**真库校准**的结果：ACM/IEEE 会议论文首页版权条里带
    # `ISBN 979-8-4007-2882-2`（实测 40 篇被误判成 book），而它们同时有 DOI + Abstract
    # ⇒ "正式论文证据"必须压过"版权条里的 ISBN"。
    if paper is not None and paper >= 0.8:
        return {"doc_type": "paper", "confidence": paper, "signals": signals, "source": "rules"}

    # ⑤ 专著（ISBN / 长文无摘要 + 出版特征）
    book = _book_evidence(meta, blob, pages_i, has_abstract, signals)
    if book and book[1] == "isbn":
        return {"doc_type": "book", "confidence": book[0], "signals": signals, "source": "rules"}
    if book and book[1] == "weak":
        return {"doc_type": "book", "confidence": book[0], "signals": signals, "source": "rules"}

    # ⑥ 报告（正文命中、无强论文证据）
    if conf is not None:
        return {"doc_type": "report", "confidence": conf, "signals": signals, "source": "rules"}

    # ⑦ 论文（中/低档：标识/venue/摘要/References 兜底）
    if paper is not None:
        return {"doc_type": "paper", "confidence": paper, "signals": signals, "source": "rules"}

    # ⑨ LLM 兜底（默认关；只在这里、只在显式开启时调用一次）
    if use_llm and llm is not None:
        try:
            got = _llm_adjudicate(llm, meta, blob)
            if got:
                return got
        except Exception as e:                                   # noqa: BLE001
            signals.append("llm:调用失败(" + type(e).__name__ + ")")

    signals.append("no_deterministic_rule_hit")
    return {"doc_type": "unknown", "confidence": _UNKNOWN_CONF,
            "signals": signals, "source": "rules"}


_LLM_PROMPT = (
    "你是文献类型判定器。根据元数据与首页文本，从 paper/thesis/book/report/slides/unknown "
    "中选一个最可能的类型。只输出 JSON：{{\"doc_type\": \"...\", \"confidence\": 0.0-1.0}}。"
    "证据不足时必须输出 unknown，禁止猜。\n元数据：{meta}\n首页文本：{text}"
)


def _llm_adjudicate(llm, meta: dict, blob: str) -> dict | None:
    """可选 LLM 兜底（默认关闭）。返回结构同 `detect()`，结果不合法则返回 None。"""
    prompt = _LLM_PROMPT.format(meta=_meta_text(meta, "title", "authors", "venue", "doi",
                                                "arxiv")[:800], text=blob[:2500])
    data, _res = llm.chat_json("doctype", [{"role": "user", "content": prompt}])
    if not isinstance(data, dict):
        return None
    dt = str(data.get("doc_type") or "").strip().lower()
    if dt not in DOC_TYPES:
        return None
    try:
        conf = float(data.get("confidence") or 0.0)
    except Exception:                                            # noqa: BLE001
        conf = 0.0
    conf = max(0.0, min(1.0, conf))
    return {"doc_type": dt, "confidence": conf, "signals": ["llm:兜底判定"], "source": "llm"}


def meta_status(doc_type: str, *, meta_incomplete: bool = False) -> str:
    """`meta_status` 口径（B2-01）：unknown 或元数据有硬缺陷 ⇒ `pending`，否则 `confirmed`。

    「完整元数据」沿用 `import_.py:ingest_diagnosis()` 的 `meta_incomplete`（标题不可信/缺作者），
    不在这里另立一套判据——否则两处口径漂移，UI 与门禁会各说各话。
    """
    dt = str(doc_type or "").strip().lower()
    if dt not in DOC_TYPES or dt == "unknown":
        return "pending"
    return "pending" if meta_incomplete else "confirmed"


# ---------------------------------------------------------------------------
# 从索引库取文本（入库路径与批量抽检共用；零额外 PDF 解析）
# ---------------------------------------------------------------------------

def layout_text(conn, doc_id: str, *, pages: tuple[int, ...] = (1, 2),
                limit: int = 6000) -> str:
    """把 `page_layout.lines_json` 的前 N 页拼成首段文本（入库后调用，零 PDF 解析）。"""
    out: list[str] = []
    total = 0
    for p in pages:
        try:
            row = conn.execute("SELECT lines_json FROM page_layout WHERE doc_id=? AND page=?",
                               (doc_id, p)).fetchone()
        except Exception:                                        # noqa: BLE001
            return " ".join(out)[:limit]
        if not row or not row["lines_json"]:
            continue
        try:
            import json
            lines = json.loads(row["lines_json"])
        except Exception:                                        # noqa: BLE001
            continue
        for ln in lines:
            t = str((ln.get("t") if isinstance(ln, dict) else "") or "").strip()
            if not t:
                continue
            out.append(t)
            total += len(t)
            if total >= limit:
                break
        if total >= limit:
            break
    return " ".join(out)[:limit]


def page_count(conn, doc_id: str) -> int:
    """该文档已抽出的页数（0 = 抽取失败/未索引）。"""
    try:
        row = conn.execute("SELECT COUNT(*) AS n FROM page_layout WHERE doc_id=?",
                           (doc_id,)).fetchone()
        return int(row["n"]) if row else 0
    except Exception:                                            # noqa: BLE001
        return 0


def detect_for_doc(settings, doc_id: str, meta: dict | None = None, *,
                   pdf_path: str | Path | None = None, pages_hint: int | None = None,
                   conn=None, probe: bool = True, return_text: bool = False) -> dict:
    """入库路径入口：先查索引库的首页/次页文本，再交给 `detect()`。

    **只读**：连接用 `readonly=True`（真库只读抽检与入库收尾都安全）。
    `pages_hint` 由调用方传（`import_.py` 拿 `pdf_preflight` 的页数，免二次解析）。
    `return_text=True` 时把**已读到的首页/次页文本**一并返回（`result["text"]`）——
    B2-03 的中文元数据抽取要复用同一段文本，避免入库路径再点查一次 `page_layout`。
    """
    from labs_core import store

    own = conn is None
    conn = conn or store.connect(settings, readonly=True)
    try:
        text = layout_text(conn, doc_id)
        pages = int(pages_hint) if pages_hint else (page_count(conn, doc_id) or None)
    finally:
        if own:
            try:
                conn.close()
            except Exception:                                    # noqa: BLE001
                pass
    res = detect(meta, pdf_path, text, pages=pages, probe=probe)
    if return_text:
        res = dict(res)
        res["text"] = text
    return res
