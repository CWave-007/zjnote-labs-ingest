"""中文/异常元数据清洗 + 受控回填（v1.47.0 第四十九轮 · B2-03）。

## 为什么单开一个模块

非标准 PDF（CNKI 学位论文 / LLMBook 这类专著）入库时暴露两类元数据病灶，两者都
**不是"判定器"的事**（`ingest/doctype.py` 只判类型），也**不是"引用渲染"的事**：

1. **标题不是标题**（MC-01 §11 `MC01-H4/H7` 的现场）：真库实测两篇——
   · `%E7%94%B5%E5%8A%A8%E6%B1%BD%E8%BD%A6...-80cb892e`（URL 编码 + 8 位哈希后缀）；
   · `LLMBook-2dffa820`（文件名形态 + 哈希后缀）。
   这类标题会污染文献池、检索、引用与文件名派生 id（`ingest/import_._slug` 把
   `%E7%94%B5...` 切成 `e7-94-b5-...` 目录名，实测真的发生了）。
2. **中文元数据没有入口**：CNKI/万方的"学位授予单位/指导教师/硕士学位论文/中图分类号"
   是**结构化版式**，但首 2 页文本从未被解析成 `publisher/degree/advisor/isbn` 字段，
   于是学位论文的引用只能按论文渲染（B2-05 才有形态，但前提是字段在）。

## 三条纪律（对应 task-49 红线）

1. **只清洗异常标题，不改正常标题**：`title_anomalies()` 命中才动手；`clean_title()`
   对正常标题原样返回（逐字节相同，`warns=[]`）——回填不能顺手"美化" 1464 篇正常标题。
2. **不编造**：百分号编码解不出来就保留能解的部分并给 warning，绝不猜词；
   中文元数据只认版式标签（`指导教师：`/`学位授予单位：`），抽不到就留空。
3. **受控回填**：`backfill()` 默认 `apply=False`（dry-run 零字节写出）；`apply=True` 才写
   `meta.json` + `documents` 行，并**先落审计** `data/audit/meta-backfill-*.jsonl`（before/after
   逐条可回滚）。真库只允许 dry-run（apply 由 lead 决策）。

## 调用方

| 场景 | 调用 |
|---|---|
| 入库（`ingest/import_.py`） | `clean_title` / `clean_authors` / `extract_cn_meta` / `cn_meta_updates` |
| 回填 CLI（`python3 -m zjnote meta backfill`） | `backfill()`（dry-run / apply 两档） |
| Zotero 导入（`ingest/zotero.py`） | `clean_title` + `doc_type_of_csl` / `doc_type_of_bibtex` |
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 一、标题清洗
# ---------------------------------------------------------------------------

# URL 百分号编码段（连续 `%XX`；CNKI 标题的形态）
_PCT_RUN_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
# 解码后仍残留的转义（不完整序列，如真实用例里的 `%A`）——连百分号一起丢掉
_RESIDUAL_PCT_RE = re.compile(r"%[0-9A-Fa-f]{0,2}")
# 不完整的转义（`%A` / `%AD` 后面不是十六进制）：CNKI 抽取截断的典型形态。
# 必须在**扫描编码段之前**摘掉，否则它会把后面真正连续的编码段切断，
# 让"截断的 UTF-8 尾部"被当成"独立的 2 字节段"而丢掉上下文（实测真实用例）。
_MALFORMED_PCT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})[0-9A-Fa-f]{0,2}")
# 8 位哈希后缀（`-80cb892e` / `_2dffa820`）——回填候选的硬判据之一
_HASH_SUFFIX_RE = re.compile(r"[-_][0-9a-fA-F]{8}$")
# 文件名式扩展名
_PDF_EXT_RE = re.compile(r"\.(?:pdf|docx?|caj|kdh|nh)\s*$", re.I)
# 不可见/异常空白：换行、制表、全角空格、不换行空格、连续空格、首尾空白
_BAD_WS_RE = re.compile(r"[\n\r\t\u3000\u00a0]|^\s+|\s+$|\s{2,}")
_WS_RE = re.compile(r"[\s\u3000\u00a0]+")
_REPLACEMENT = "\ufffd"
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

# 标题异常分类（审计/报告里逐条引用）
TITLE_ANOMALIES = ("percent_encoded", "hash_suffix", "pdf_ext", "whitespace",
                   "replacement_char")
# 各分类的中文名（回填报告用）
ANOMALY_LABELS = {
    "percent_encoded": "百分号编码",
    "hash_suffix": "哈希后缀",
    "pdf_ext": "文件名扩展名",
    "whitespace": "空白/换行",
    "replacement_char": "替换符乱码",
}


def _norm_ws(text: Any) -> str:
    return _WS_RE.sub(" ", "" if text is None else str(text)).strip()


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def title_anomalies(title: Any) -> list[str]:
    """返回标题的异常分类（空列表 = 正常标题，**不许改**）。"""
    t = "" if title is None else str(title)
    out: list[str] = []
    if _PCT_RUN_RE.search(t):
        out.append("percent_encoded")
    if _HASH_SUFFIX_RE.search(t.strip()):
        out.append("hash_suffix")
    if _PDF_EXT_RE.search(t):
        out.append("pdf_ext")
    if _BAD_WS_RE.search(t):
        out.append("whitespace")
    if _REPLACEMENT in t:
        out.append("replacement_char")
    # R52：模板占位串（"Conference title, upper and lower case…" 等）算异常，
    # 这样 `meta backfill` 的候选扫描也能看见它们（原来完全漏掉）。
    try:
        from labs_bibverify import titlefix as _tf
        if _tf.is_placeholder(t):
            out.append("placeholder")
    except Exception:                                            # noqa: BLE001
        pass
    return out


def needs_clean(title: Any) -> bool:
    """标题是否需要清洗（= 命中任一异常分类）。正常标题必须返回 False。"""
    return bool(title_anomalies(title))


def _decode_pct_run(run: str) -> tuple[str, str]:
    """解一个 `%XX%XX...` 段。返回 `(文本, 编码标记)`。

    编码标记：`utf-8` / `gbk` = 完整解码；`utf-8:partial` = 尾部字节被截断、保留可解前缀；
    `utf-8:replace` = 完全解不出（保留替换符，由调用方决定是否降级）。

    顺序为什么是 UTF-8 → 截断前缀 → GBK：UTF-8 编码的中文串**同时也是合法 GBK 字节串**
    （只是解成乱码），所以必须先按 UTF-8 判；真被截断的 UTF-8 尾巴用 `_is_utf8_prefix`
    识别（GBK 汉字的接缝字节不会落在 UTF-8 合法起始区间，不会误判）；两者都不中才按 GBK。
    """
    data = bytes(int(run[i + 1:i + 3], 16) for i in range(0, len(run), 3))
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as e:
        err_start = e.start
    if _is_utf8_prefix(data, err_start):
        try:
            prefix = data[:err_start].decode("utf-8")
        except UnicodeDecodeError:
            prefix = ""
        return prefix, "utf-8:partial"
    # 老库：GBK（整段解通且含中文才算数，避免把接缝字节解成一串生僻字）
    try:
        gbk = data.decode("gbk")
        if _has_cjk(gbk) and _REPLACEMENT not in gbk:
            return gbk, "gbk"
    except UnicodeDecodeError:
        pass
    return data.decode("utf-8", errors="replace"), "utf-8:replace"


def _is_utf8_prefix(data: bytes, start: int) -> bool:
    """`data[start:]` 是不是"合法 UTF-8 多字节字符的**前若干字节**"（被截断）。

    这是"截断"与"根本不是 UTF-8"的分水岭：GBK 汉字的第二字节/首字节多是 0x80–0xBF
    的延续字节，不会落在 UTF-8 合法起始字节区间，因此不会被误判成截断。
    """
    if not (0 <= start < len(data)):
        return False
    tail = len(data) - start
    if not (1 <= tail <= 3):
        return False
    b0 = data[start]
    if 0xC2 <= b0 <= 0xDF:
        return tail == 1
    if 0xE0 <= b0 <= 0xEF:
        return tail <= 2
    if 0xF0 <= b0 <= 0xF4:
        return tail <= 3
    return False


def _decode_percent(text: str) -> tuple[str, list[str]]:
    """把标题里的所有百分号编码段解码；返回 `(文本, 告警)`。"""
    warns: list[str] = []
    # 先摘掉不完整转义（`%A`/`%AD`），否则它会把真正连续的编码段切断（真实用例踩到）
    text, n_mal = _MALFORMED_PCT_RE.subn("", text)
    if n_mal:
        warns.append("标题清除不完整转义")
    parts: list[str] = []
    encs: list[str] = []
    pos = 0
    for m in _PCT_RUN_RE.finditer(text):
        parts.append(text[pos:m.start()])
        seg, enc = _decode_pct_run(m.group(0))
        parts.append(seg)
        encs.append(enc)
        pos = m.end()
    parts.append(text[pos:])
    out = "".join(parts)
    if any(e.endswith(":partial") for e in encs):
        warns.append("标题百分号编码不完整（保留可解前缀）")
    if any(e.endswith(":replace") for e in encs):
        warns.append("标题百分号编码无法解码（保留替换符后清洗）")
    # 残留转义（`%A` 这种半截序列）与替换符：解码后一定不是有效标题字符
    cleaned = _RESIDUAL_PCT_RE.sub("", out).replace(_REPLACEMENT, "")
    if cleaned != out:
        warns.append("标题清除残留转义/替换符")
    return cleaned, warns


def clean_title(title: Any) -> tuple[str, list[str]]:
    """清洗异常标题。返回 `(清洗后标题, 告警)`；**正常标题原样返回且无告警**。

    顺序（与真实数据对齐）：
      ① 去 `.pdf`/`.docx` 等文件名扩展名（真库实测 `Some Paper-<hash8>.pdf` 同时命中）；
      ② 去 8 位哈希后缀（它在编码串之外，先摘掉，避免把 `-80cb892e` 当正文解码）；
      ③ 百分号解码（UTF-8 → GBK → 截断前缀）；
      ④ 空白归一（换行/制表/全角空格 → 单空格，去首尾）；
      ⑤ 兜底：清洗结果为空 ⇒ 保留原标题（宁可不改，也不写空标题）。
    """
    raw = "" if title is None else str(title)
    if not raw.strip():
        return raw, []
    warns: list[str] = []
    t = raw.strip()
    if _PDF_EXT_RE.search(t):
        t = _PDF_EXT_RE.sub("", t)
        warns.append("标题去文件名扩展名")
    m = _HASH_SUFFIX_RE.search(t)
    if m and m.start() > 0:
        t = t[:m.start()].rstrip("- _")
        warns.append("标题去哈希后缀")
    if _PCT_RUN_RE.search(t):
        t, enc_warns = _decode_percent(t)
        warns.extend(enc_warns)
    final = _norm_ws(t)
    if not final:
        return raw, warns + ["标题清洗结果为空，保留原标题"]
    if final == raw:
        return raw, []
    return final, warns or ["标题清洗"]


# ---------------------------------------------------------------------------
# 二、作者清洗
# ---------------------------------------------------------------------------

# 噪声作者：库/模板水印（CNKI、万方、网址）与占位串。实测真库确有 `authors=["CNKI"]`。
_NOISE_AUTHOR_RE = re.compile(
    r"(?i)^(?:cnki|cnki\.net|wanfang|wanfangdata|www\.[^\s]+|https?://[^\s]+"
    r"|中国知网|万方(?:数据)?|维普|unknown|none|null|n/?a|佚名|匿名|无)$")

# R52：**机构/公司/实验室名**不是作者。首页 byline 抽取（span 级）会把单位行一起带进来
# （实测 `Alibaba Cloud` / `Xi'an Jiaotong University`），旧回填不做这层过滤 → 作者列表被污染。
_ORG_AUTHOR_RE = re.compile(
    r"(?i)(\b(university|universit[aä]t|institute|institution|college|academy|school|"
    r"laborator(?:y|ies)|department|dept\.?|faculty|hospital|center|centre)\b|"
    r"\b(inc|corp|corporation|ltd|limited|gmbh|co\.|company|cloud|technologies|"
    r"technology|research|systems|group|holdings|labs?|semiconductor)\b|"
    r"大学|学院|研究院|研究所|实验室|公司|集团|中心)")


def is_noise_author(name: Any) -> bool:
    """这个"作者"是不是水印/占位/机构（要置空 + warning）。"""
    s = _norm_ws(name)
    if (not s) or _NOISE_AUTHOR_RE.match(s):
        return True
    # 机构名（含 University/Inc/实验室/公司…）不是人；但别误伤真实姓名里的普通词。
    if len(s.split()) <= 6 and _ORG_AUTHOR_RE.search(s):
        return True
    return False


def clean_authors(authors: Any) -> tuple[list[str], list[str]]:
    """清洗作者列表：丢噪声、去重、去空。返回 `(保留的作者, 告警)`。

    **不猜不补**：全被丢掉就返回空列表（缺作者由 `ingest_diagnosis` 记软缺陷），
    绝不用"CNKI"之类的串冒充作者。
    """
    if authors is None:
        return [], []
    if isinstance(authors, str):
        raw = [x for x in re.split(r"[;；,，]| and ", authors) if x.strip()]
    elif isinstance(authors, (list, tuple, set)):
        raw = [str(x) for x in authors]
    else:
        raw = [str(authors)]
    kept: list[str] = []
    warns: list[str] = []
    seen: set[str] = set()
    for name in raw:
        s = _norm_ws(name)
        if not s:
            continue
        if is_noise_author(s):
            warns.append(f"作者清洗：丢弃噪声作者 {s!r}")
            continue
        key = s.casefold()
        if key in seen:
            continue
        seen.add(key)
        kept.append(s)
    return kept, warns


# ---------------------------------------------------------------------------
# 三、中文（CNKI/万方）元数据提取
# ---------------------------------------------------------------------------

_CNKI_HINTS_RE = re.compile(
    r"(学位论文|学位授予|指导教师|中图分类号|答辩委员会|硕士学位|博士学位"
    r"|培养单位|学科专业|论文题目|作者姓名|原创性声明|中国知网|万方数据)")

_SCHOOL_IN_THESIS_RE = re.compile(
    r"([\u4e00-\u9fff]{2,12}?(?:大学|学院|研究院|研究所|研究中心|学校))"
    r"(?=\s*(?:硕士|博士|本科|学士)?\s*学位论文)")
_SCHOOL_FIELD_RE = re.compile(
    r"(?:学位授予单位|授予单位|培养单位|所在单位|学校名称|所在学院)[:：\s]*"
    r"([\u4e00-\u9fff]{2,20}?(?:大学|学院|研究院|研究所|研究中心))")
_SCHOOL_ANY_RE = re.compile(r"([\u4e00-\u9fff]{2,12}?(?:大学|学院|研究院|研究所|研究中心))")

_DEGREE_RE = re.compile(r"(硕士|博士|本科|学士)(?:研究生|后)?\s*学位(?:论文)?")
_DEGREE_FIELD_RE = re.compile(r"(?:学位类别|申请学位级别|学位层次|学位)[:：\s]*"
                              r"(硕士|博士|本科|学士)")

_ADVISOR_RE = re.compile(
    r"(?:指导教师|指导老师|导师)[:：\s]*"
    r"([\u4e00-\u9fff·]{2,10}?(?:[A-Za-z][A-Za-z·]{0,10})?)"
    r"(?=[\s，,;；、]|教授|副教授|研究员|副研究员|讲师|高工|高级工程师|院士|$)")
# 导师名后面常跟职称，解析后剥掉
_ADVISOR_TITLE_RE = re.compile(r"(教授|副教授|研究员|副研究员|讲师|高工|高级工程师|院士)+$")

# ⚠️ 必须**带冒号**：CNKI 目录页有“作者简历”这种词，零分隔会把它抽成作者（实测踩到）
_AUTHOR_FIELD_RE = re.compile(r"(?:作者姓名|研究生姓名|学\s*生\s*姓\s*名|作者|姓名)\s*[:：]\s*"
                              r"([\u4e00-\u9fff·]{2,10}?)(?=[\s，,;；、]|$)")
_TITLE_FIELD_RE = re.compile(r"(?:论文题目|论文名称|题\s*名|题\s*目)[:：\s]*"
                             r"(.{2,80}?)(?=\s*(?:作者姓名|研究生|指导教师|学\s*科|中图分类号"
                             r"|学位授予|摘要|关键词|$))")
_YEAR_FIELD_RE = re.compile(r"(?:提交日期|论文提交日期|完成日期|答辩日期|学位年度|年份|年\s*度)"
                            r"[:：\s]*((?:19|20)\d{2})")
_YEAR_MONTH_RE = re.compile(r"((?:19|20)\d{2})\s*年\s*\d{1,2}\s*月")
_SUBJECT_RE = re.compile(r"中图分类号[:：\s]*([A-Z]{1,2}\d+(?:\.\d+)?)")
_MAJOR_RE = re.compile(r"学科专业[:：\s]*([\u4e00-\u9fffA-Za-z]{2,15})")
_PUBLISHER_RE = re.compile(
    r"(?:出版社|出版发行|出版单位)[:：\s]*([\u4e00-\u9fff]{2,20}?(?:出版社|出版集团|大学出版社))")
_ISBN_RE = re.compile(
    r"(?i)\bISBN(?:-1[03])?\s*[:：]?\s*((?:97[89][\s\-]?)?[\dXx][\d\s\-]{8,16}[\dXx])\b")


def looks_cn_thesis(text: Any) -> bool:
    """首页/前 2 页文本是不是 CNKI/万方学位论文版式（≥2 类特征）。"""
    t = _norm_ws(text)
    if not t:
        return False
    hits = set(_CNKI_HINTS_RE.findall(t))
    return len(hits) >= 2 or "学位论文" in t


def extract_cn_meta(text: Any) -> dict:
    """从首页/前 2 页文本抽中文元数据。**只抽标签/版式，不猜**。

    返回 `{title, author, school, degree, advisor, year, subject, major, publisher, isbn, signals}`
    —— 抽不到的键不出现（或为 `None`）；`signals` 逐条记依据，便于审计与 UI 提示。
    """
    t = _norm_ws(text)
    out: dict[str, Any] = {"signals": []}
    if not t:
        return out
    sig = out["signals"]

    def put(key: str, value, why: str) -> None:
        if value in (None, "", []):
            return
        out[key] = value
        sig.append(f"{key}:{why}")

    # 学校：学位论文标题行优先，其次"学位授予单位"字段，最后任一机构名
    m = _SCHOOL_IN_THESIS_RE.search(t)
    if m:
        put("school", m.group(1), "学位论文标题行")
    else:
        m = _SCHOOL_FIELD_RE.search(t)
        if m:
            put("school", m.group(1), "学位授予单位字段")
        else:
            m = _SCHOOL_ANY_RE.search(t)
            if m and any(w in t for w in ("学位", "学院", "导师")):
                put("school", m.group(1), "机构名兜底")

    m = _DEGREE_RE.search(t) or _DEGREE_FIELD_RE.search(t)
    if m:
        put("degree", m.group(1), "学位层次")

    m = _ADVISOR_RE.search(t)
    if m:
        name = _ADVISOR_TITLE_RE.sub("", _norm_ws(m.group(1)))
        put("advisor", name.strip(" ·"), "指导教师字段")

    m = _AUTHOR_FIELD_RE.search(t)
    if m:
        put("author", _norm_ws(m.group(1)), "作者姓名字段")

    m = _TITLE_FIELD_RE.search(t)
    if m:
        cand = _norm_ws(m.group(1)).strip(" ：:，,")
        # 题目行必须像标题：≥4 字、含中文、不能又是标签词
        if len(cand) >= 4 and _has_cjk(cand) and not _CNKI_HINTS_RE.fullmatch(cand):
            put("title", cand[:120], "论文题目字段")

    m = _YEAR_FIELD_RE.search(t) or _YEAR_MONTH_RE.search(t)
    if m:
        put("year", int(m.group(1)), "提交/学位年度")

    m = _SUBJECT_RE.search(t)
    if m:
        put("subject", m.group(1), "中图分类号")
    m = _MAJOR_RE.search(t)
    if m:
        put("major", m.group(1), "学科专业")

    m = _PUBLISHER_RE.search(t)
    if m:
        put("publisher", m.group(1), "出版社字段")
    m = _ISBN_RE.search(t)
    if m:
        put("isbn", _norm_ws(m.group(1)), "ISBN")
    return out


def cn_meta_updates(extracted: dict, meta: dict, *, title_anomalous: bool = False) -> dict:
    """把 `extract_cn_meta()` 的结果映射成 **meta 字段更新**（只填空/只救异常标题）。

    · `school` → `publisher`（task-49 指定的新字段；学位论文的"学校"就是出版/授予机构）；
    · `degree`/`advisor`/`isbn` 直接用同名字段；
    · `author` 只补空作者；`year` 只补空年份；
    · `title` 只在**现有标题异常**（或为空）时替换 —— 正常标题永不覆盖（红线）。
    """
    meta = meta or {}
    upd: dict[str, Any] = {}
    school = extracted.get("school") or ""
    if school and not _norm_ws(meta.get("publisher")):
        upd["publisher"] = school
    for key in ("degree", "advisor", "isbn", "subject", "major"):
        val = extracted.get(key)
        if val and not _norm_ws(meta.get(key)):
            upd[key] = val
    author = _norm_ws(extracted.get("author"))
    if author and not (meta.get("authors") or []):
        upd["authors"] = [author]
    year = extracted.get("year")
    if year and not meta.get("year"):
        upd["year"] = int(year)
    title = _norm_ws(extracted.get("title"))
    cur = _norm_ws(meta.get("title"))
    if title and (title_anomalous or not cur):
        upd["title"] = title
    return upd


# ---------------------------------------------------------------------------
# 四、Zotero 记录的 doc_type（B2-02 残余①：只写 meta 的导入路径也要有类型）
# ---------------------------------------------------------------------------

_CSL_DOC_TYPE = {
    "article": "paper", "article-journal": "paper", "article-magazine": "paper",
    "article-newspaper": "paper", "paper-conference": "paper", "conference-paper": "paper",
    "inproceedings": "paper", "incollection": "paper", "post-weblog": "paper",
    "thesis": "thesis", "dissertation": "thesis",
    "book": "book", "monograph": "book", "edited-book": "book",
    "report": "report", "techreport": "report",
    "speech": "slides", "presentation": "slides",
}
_BIBTEX_DOC_TYPE = {
    "article": "paper", "inproceedings": "paper", "conference": "paper",
    "incollection": "paper", "techreport": "report", "report": "report",
    "phdthesis": "thesis", "mastersthesis": "thesis", "thesis": "thesis",
    "book": "book", "monograph": "book", "booklet": "book",
}


def doc_type_of_csl(csl_type: Any) -> str:
    """CSL `type` → doc_type（认不出返回 `unknown`，由上层标 pending）。"""
    key = _norm_ws(str(csl_type or "")).lower()
    return _CSL_DOC_TYPE.get(key, "unknown")


def doc_type_of_bibtex(entry_type: Any) -> str:
    key = _norm_ws(str(entry_type or "")).lower()
    return _BIBTEX_DOC_TYPE.get(key, "unknown")


# ---------------------------------------------------------------------------
# 四b、入库完整性标记 `meta_incomplete`（v1.47.1 / R51 B4-05b）
# ---------------------------------------------------------------------------
# 语义（与 v1.35.0「尾巴③」/ `scripts/backfill_authors.py` 一致）：`meta_incomplete`
# 是**字段名列表**（`["authors"]` / `["year"]` / 两者），不是布尔。—— 布尔只能回答
# "缺不缺"，不能回答"缺哪个"，于是 `meta backfill` 无法按字段补、W81-d 无法按字段核。
# 历史库里有旧脚本写的 `true`（布尔）与 `"authors"`（字符串）两种形态，一律用
# `meta_incomplete_list()` 归一后再比较；**写出永远是列表**。
META_INCOMPLETE_FIELDS = ("authors", "year")


def meta_incomplete_list(meta: Any) -> list[str]:
    """把 `meta["meta_incomplete"]` 归一成**字段名列表**（兼容 bool/str 旧形态）。

    实测坑（`scripts/backfill_authors.py:235` 同款）：旧数据里有布尔 `true`，
    直接 `list(True)` 会 TypeError；也有字符串 `"authors"`。这里只归一、不判断真假。
    """
    raw = (meta or {}).get("meta_incomplete") if isinstance(meta, dict) else None
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def year_missing(value: Any) -> bool:
    """年份缺失判据（`None`/空串/0/非数字/超出 1900–2100 ⇒ 缺）。"""
    if value is None or value == "" or value is False:
        return True
    try:
        y = int(str(value).strip())
    except (TypeError, ValueError):
        return True
    return not (1900 <= y <= 2100)


def missing_meta_fields(meta: Any) -> list[str]:
    """按**清洗后**口径算缺哪些核心字段：`authors`（缺作者）/ `year`（缺年份）。

    与 `import_.ingest_diagnosis()` 同一作者口径（`clean_authors` 丢掉水印/占位后再看空），
    避免"`["CNKI"]` 冒充作者 → 判成完整"的老坑（真库实测过）。
    """
    m = meta if isinstance(meta, dict) else {}
    kept, _ = clean_authors(m.get("authors") or [])
    out: list[str] = []
    if not kept:
        out.append("authors")
    if year_missing(m.get("year")):
        out.append("year")
    return out


def meta_incomplete_fields(meta: Any, *, title_ok: bool = True,
                           title_partial: bool = False) -> list[str]:
    """入库/回填写 `meta_incomplete` 的**唯一入口**：缺哪些字段就写哪些字段。

    `title_ok/title_partial` 沿用 `import_.ingest_diagnosis()` 的标题判据（标题不可信
    也算不完整），这样入库与回填两处口径不漂移；缺作者/缺年份由本模块统一算。
    """
    out = missing_meta_fields(meta)
    if not title_ok or title_partial:
        out.insert(0, "title")
    return out


# ---------------------------------------------------------------------------
# 五、受控回填（dry-run / apply）
# ---------------------------------------------------------------------------

# 回填审计文件前缀（落在 `<data_dir>/audit/`，与 `survey_deletions.jsonl` 同处）
AUDIT_PREFIX = "meta-backfill-"


def _row_missing_meta(r: dict) -> bool:
    """DB 行口径：缺作者 / 缺年份（用于把这类文档纳入回填候选）。

    `authors_json` 与 `year` 是 `documents` 上的**派生投影**（`index_document` 从
    meta.json 刷的新值），拿它做候选可以 O(1466) 走 SQL/内存，而不必逐篇读 meta.json
    （9p 上 1466 次小文件读要几十秒）。真正的字段级判定仍在 `_plan_one` 读 meta.json 后做。
    """
    try:
        raw = r.get("authors_json")
        authors = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or [])
    except Exception:                                            # noqa: BLE001
        authors = []
    kept, _ = clean_authors(authors or [])
    return (not kept) or year_missing(r.get("year"))


def _candidate_rows(conn, *, only_doc: str = "") -> list[dict]:
    """候选文档（`documents` 表）。回填碰"类型/状态未定 / 标题异常 / 缺作者或年份"的文档。

    为什么从 `documents` 取而不是扫 `meta.json`：`doc_type IS NULL` 是 B2-01 的迁移口径，
    文献池/检索/引用都读这张表；没有 `documents` 行的条目（纯 Zotero 元数据、尚无 PDF）
    不在本 CLI 的范围内（它们已在导入时写 `doc_type`，见 `ingest/zotero.py`）。

    v1.47.1（R51 B4-05b）：**缺作者/缺年份的文档也是候选**——否则 `meta_incomplete`
    永远补不上（W81-d 的"缺作者但不可追踪"就是这么来的：类型/状态都已定，回填却跳过它）。
    """
    sql = ("SELECT doc_id, title, doc_type, meta_status, authors_json, year FROM documents")
    args: tuple = ()
    if only_doc:
        sql += " WHERE doc_id=?"
        args = (only_doc,)
    sql += " ORDER BY doc_id"
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    if only_doc:
        return rows
    # 候选：doc_type 未定 / meta_status 未定 / 标题异常 / 缺作者或年份
    return [r for r in rows
            if not str(r.get("doc_type") or "") or not str(r.get("meta_status") or "")
            or needs_clean(r.get("title") or "") or _row_missing_meta(r)]


def _plan_one(settings, conn, row: dict) -> dict:
    """为单篇算"将改什么"（**纯读**，dry-run 与 apply 共用同一份计划）。"""
    from labs_core import files as F
    from labs_ingest import doctype as _dt

    doc_id = str(row.get("doc_id") or "")
    plan: dict = {"doc_id": doc_id, "before": {}, "after": {}, "changes": [],
                  "warnings": [], "signals": [], "skip": ""}
    domain, pid = F.split_doc_id(doc_id)
    pdir = F.paper_dir(settings, domain, pid)
    meta_path = pdir / "meta.json"
    if not meta_path.is_file():
        plan["skip"] = "meta.json 缺失"
        return plan
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8")) or {}
    except Exception as e:                                       # noqa: BLE001
        plan["skip"] = f"meta.json 解析失败（{type(e).__name__}）"
        return plan
    if not isinstance(meta, dict):
        plan["skip"] = "meta.json 不是对象"
        return plan

    before = {
        "title": meta.get("title") or row.get("title") or "",
        "doc_type": meta.get("doc_type") or row.get("doc_type"),
        "meta_status": meta.get("meta_status") or row.get("meta_status"),
        "meta_incomplete": meta_incomplete_list(meta),
        "publisher": meta.get("publisher"),
        "degree": meta.get("degree"),
        "advisor": meta.get("advisor"),
        "isbn": meta.get("isbn"),
        "authors": list(meta.get("authors") or []),
    }
    plan["before"] = dict(before)
    upd: dict = {}
    warns: list[str] = []

    # ---- ① 标题清洗（只对异常标题） ----
    cur_title = str(meta.get("title") or row.get("title") or "")
    anomalies = title_anomalies(cur_title)
    new_title, title_warns = clean_title(cur_title)
    title_partial = False
    if new_title and new_title != cur_title:
        upd["title"] = new_title
        warns.extend(title_warns)
        # 编码串被截断 ⇒ 标题只救回一半：类型可以确认，但元数据仍要人补（pending）
        title_partial = any("不完整" in w or "无法解码" in w for w in title_warns)
    elif anomalies:
        warns.append("标题异常但清洗失败，保留原标题")
        title_partial = True

    # ---- ② 作者清洗（噪声作者置空 + warning） ----
    # 必须排在 doc_type/meta_status 之前：`["CNKI"]` 这种水印串会被 `ingest_diagnosis`
    # 当成"有作者"，状态会被错判 confirmed（真库实测过）。
    authors_now = list(meta.get("authors") or [])
    if authors_now:
        kept, author_warns = clean_authors(authors_now)
        if kept != authors_now:
            upd["authors"] = kept
            warns.extend(author_warns)
        elif author_warns:
            warns.extend(author_warns)
    # ---- ②b R52：缺作者时用**首页 byline**（span 级）本地兜底（零网络） ----
    # 为什么需要：全书 9 篇作者的 PDF `/Author` 是出版商、也没有 arXiv/Crossref；
    # 首页 byline 是可抽到的（`authors._first_page_detail`），但旧回填只做"清洗"不做"抽取"，
    # 于是这些文档永远缺作者。这里只在作者确实为空时补，**不覆盖**任何已有作者。
    if not list(upd.get("authors", authors_now) or []):
        try:
            from labs_bibverify import authors as _au
            _pdf = pdir / "paper.pdf"
            if _pdf.is_file():
                _det = _au._first_page_detail(_pdf, str(meta.get("title") or row.get("title") or ""))
                _got = [str(x).strip() for x in (_det.get("authors") or []) if str(x).strip()]
                _got_clean, _aw = clean_authors(_got)
                if _got_clean:
                    upd["authors"] = _got_clean
                    upd["authors_source"] = "page1"
                    warns.extend(_aw)
                    warns.append(f"作者由首页 byline 补全（{len(_got_clean)} 位）")
        except Exception:                                        # noqa: BLE001
            pass

    # "投影后的 meta"：标题/作者已按计划改正 —— 判定与完整性检查都吃它，
    # 否则会用"编码标题 + 水印作者"下结论（dry-run 与 apply 结论不一致的根源）。
    proj = dict(meta)
    for _k, _v in upd.items():
        proj[_k] = _v

    # ---- ③ doc_type / meta_status（meta 优先、DB 兜底；两者都没有才判定） ----
    text = ""
    pages = None
    dt_meta = str(meta.get("doc_type") or "")
    dt_db = str(row.get("doc_type") or "")
    if dt_meta in _dt.DOC_TYPES:
        dt = dt_meta
        if dt_meta != dt_db:                 # meta 有、DB 没有 ⇒ 补 DB（补写 meta 是幂等的）
            upd["doc_type"] = dt_meta
    elif dt_db in _dt.DOC_TYPES:
        dt = dt_db
        upd["doc_type"] = dt_db              # DB 有、meta 没有 ⇒ 补 meta（真源是文件）
    else:
        # 两段式（与 B2-02 真库抽检同口径）：先只吃元数据；判不准再看首 2 页文本
        det = _dt.detect(proj, None, "", pages=None, probe=False)
        if det["doc_type"] == "unknown" or det["confidence"] < 0.8:
            text = _dt.layout_text(conn, doc_id)
            pages = _dt.page_count(conn, doc_id) or None
            det = _dt.detect(proj, None, text, pages=pages, probe=False)
        dt = det["doc_type"]
        upd["doc_type"] = dt
        plan["confidence"] = det.get("confidence")
        plan["signals"] = list(det.get("signals") or [])

    # ---- ④ 中文元数据（只对 CNKI/万方版式；文本未取过才补一次有界读取） ----
    if not text and (anomalies or dt in ("thesis", "book", "report")):
        text = _dt.layout_text(conn, doc_id)
    # 只对**CNKI/万方学位论文版式**抽取：书/报告的首 2 页里"2022 年"是正文年份，
    # 抽成出版年就是编造（实测 LLMBook 被误抽成 2022）。版式不认就一个字不写。
    if text and looks_cn_thesis(text):
        extracted = extract_cn_meta(text)
        if extracted.get("signals"):
            cn_upd = cn_meta_updates(extracted, proj, title_anomalous=bool(anomalies))
            # 标题已在 ① 清洗过 ⇒ 不再用版式标题覆盖（避免两处口径打架）
            cn_upd.pop("title", None)
            for _k, _v in cn_upd.items():
                # 允许"版式抽到的真值"补上被①/②置空的字段（如噪声作者清空后由
                # 『作者姓名：』补真名），但不覆盖已有值。
                if _k not in upd or upd[_k] in ([], "", None):
                    upd[_k] = _v
                    proj[_k] = _v
            plan["signals"] = plan["signals"] + list(extracted["signals"])

    # ---- ⑤ meta_status（投影后口径：清洗过的标题/作者参与完整性判定） ----
    want_ms = str(meta.get("meta_status") or "")
    if want_ms not in _dt.META_STATUSES:
        ms_db = str(row.get("meta_status") or "")
        if ms_db in _dt.META_STATUSES:
            upd["meta_status"] = ms_db      # DB 有、meta 没有 ⇒ 补 meta
        else:
            # 与入库同一口径：`import_.ingest_diagnosis()["meta_incomplete"]`（标题不可信/缺作者）
            from labs_ingest import import_ as _imp
            try:
                incomplete = bool(_imp.ingest_diagnosis(proj)["meta_incomplete"])
            except Exception:                                    # noqa: BLE001
                incomplete = not bool(proj.get("authors") or [])
            incomplete = incomplete or title_partial
            upd["meta_status"] = _dt.meta_status(dt, meta_incomplete=incomplete)
            plan["meta_incomplete"] = incomplete

    # ---- ⑥ meta_incomplete：**缺作者/缺年份必须按字段可追踪**（v1.47.1 / R51 B4-05b） ----
    # W81-d 现场：5 篇缺作者、`meta_incomplete` 却是布尔 `true`（旧入库路径写的）——
    # 门禁要求字段名列表才能核"缺的是不是作者"，布尔说不清 ⇒ 判"不可追踪"。
    # 规则：① 缺的字段并入（幂等：已有且一致就不写）；② **不删**旧条目（只 set 不删）；
    # ③ 旧的布尔 true 一旦能算出字段就升级成列表（布尔信息不丢：字段列表是它的细化）。
    _cur_inc = meta_incomplete_list(meta)
    _miss = missing_meta_fields(proj)
    plan["missing_fields"] = _miss
    # R52 修正：**可核验字段**（authors/year）现在确实存在时，必须把旧标记删掉。
    # 旧规则"只 set 不删"会让"作者已由 byline 补全、meta_incomplete 仍写 authors"
    # 的误标永远留着（`qa tasks` W81-d 真库抓到 2 篇）。不可核验的旧 token 保留。
    _VERIFYABLE = {"authors", "year"}
    _keep = [x for x in _cur_inc if x not in _VERIFYABLE]
    _want_inc = sorted(set(_keep) | set(_miss))
    if _want_inc != _cur_inc:
        upd["meta_incomplete"] = _want_inc

    # ---- ⑤ 归一：before/after 与变更清单 ----
    after = dict(before)
    for k, v in upd.items():
        after[k] = v
    changes = [k for k in ("title", "doc_type", "meta_status", "meta_incomplete",
                           "authors", "publisher",
                           "degree", "advisor", "isbn", "year", "subject", "major")
               if k in upd and upd[k] != before.get(k)]
    plan["after"] = after
    plan["changes"] = changes
    plan["updates"] = upd
    plan["warnings"] = warns
    return plan


def backfill(settings, *, apply: bool = False, limit: int = 0, only_doc: str = "",
             audit_dir: Path | str | None = None) -> dict:
    """受控回填 `doc_type`/`meta_status`/清洗标题/补中文元数据。

    参数
    ----
    apply      : **默认 False（dry-run，零字节写出）**；True 才改 `meta.json` + `documents`。
    limit      : 最多**改** N 篇（dry-run 也按此截断，保证 preview 与 apply 同一批）。
    only_doc   : 只处理这一篇（`--doc`）。
    audit_dir  : 审计目录（默认 `<data_dir>/audit`；测试传 tmp 用）。

    返回 `{mode, scanned, candidates, changed, unchanged, skipped, field_changes,
    doc_types, samples, audit, applied, failed}`。

    apply 的顺序（**先审计再落盘**）：审计文件打不开 ⇒ 整批中止、一个字都不改；
    每篇先写审计行（before/after + 将要写的字段）再写 meta/DB；行首 flush，批末 fsync。
    这样即使中途被杀，审计里也有"这批改了什么"的完整记录。
    """
    from labs_core import store

    t0 = time.time()
    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    conn_ro = store.connect(settings, readonly=True)
    try:
        rows = _candidate_rows(conn_ro, only_doc=only_doc)
        plans = [_plan_one(settings, conn_ro, r) for r in rows]
    finally:
        try:
            conn_ro.close()
        except Exception:                                        # noqa: BLE001
            pass

    changed = [p for p in plans if p["changes"]]
    skipped = [p for p in plans if p.get("skip")]
    if limit and int(limit) > 0:
        changed = changed[:int(limit)]
    if not changed and not apply:
        pass
    field_counts: dict[str, int] = {}
    for p in changed:
        for k in p["changes"]:
            field_counts[k] = field_counts.get(k, 0) + 1
    doc_types: dict[str, int] = {}
    for p in plans:
        dt = str(p["after"].get("doc_type") or "（未定）")
        doc_types[dt] = doc_types.get(dt, 0) + 1

    result: dict = {
        "ok": True, "mode": "apply" if apply else "dry-run", "started": started,
        "scanned": len(plans), "candidates": len([p for p in plans if p["changes"]]),
        "changed": len(changed), "unchanged": len(plans) - len(changed) - len(skipped),
        "skipped": [{"doc_id": p["doc_id"], "reason": p["skip"]} for p in skipped][:20],
        "skipped_n": len(skipped),
        "field_changes": field_counts, "doc_types": doc_types,
        "samples": [_sample(p) for p in changed[:10]],
        "audit": "", "applied": 0, "failed": [],
        "elapsed_s": round(time.time() - t0, 2),
        "code": "zjnote/ingest/metadata.py (v1.47.0/B2-03)",
    }
    if not apply:
        return result
    if not changed:                     # apply 但没有要改的：不制造空审计文件
        result["audit"] = ""
        return result

    # ---- apply：审计先行（打不开审计 ⇒ 不改任何数据） ----
    adir = Path(audit_dir) if audit_dir else Path(settings.data_dir) / "audit"
    audit_path = adir / f"{AUDIT_PREFIX}{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    conn = None
    fh = None
    try:
        adir.mkdir(parents=True, exist_ok=True)
        conn = store.connect(settings)
        fh = open(audit_path, "a", encoding="utf-8")
        for p in changed:
            rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "mode": "apply",
                   "doc_id": p["doc_id"], "changes": p["changes"],
                   "before": _jsonable(p["before"]), "after": _jsonable(p["after"]),
                   "warnings": p["warnings"]}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            try:
                _apply_one(settings, conn, p)
                result["applied"] += 1
            except Exception as e:                               # noqa: BLE001
                result["failed"].append({"doc_id": p["doc_id"],
                                         "error": f"{type(e).__name__}: {e}"})
                conn.rollback()
        try:
            conn.commit()
        except Exception:                                        # noqa: BLE001
            pass
        result["audit"] = str(audit_path)
        result["ok"] = not result["failed"]
    except Exception as e:                                       # noqa: BLE001
        result["ok"] = False
        result["error"] = f"审计文件不可写（已中止，未改任何数据）：{type(e).__name__}: {e}"
        if audit_path.exists() and audit_path.stat().st_size == 0:
            try:
                audit_path.unlink()
            except Exception:                                    # noqa: BLE001
                pass
    finally:
        try:
            if fh is not None:
                fh.flush()
                import os
                os.fsync(fh.fileno())
                fh.close()
        except Exception:                                        # noqa: BLE001
            pass
        try:
            if conn is not None:
                conn.close()
        except Exception:                                        # noqa: BLE001
            pass
    result["elapsed_s"] = round(time.time() - t0, 2)
    return result


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, (list, tuple)):
        return [_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    return str(obj)


def _sample(plan: dict) -> dict:
    return {"doc_id": plan["doc_id"], "changes": plan["changes"],
            "before": {k: _jsonable(plan["before"].get(k)) for k in plan["changes"]},
            "after": {k: _jsonable(plan["after"].get(k)) for k in plan["changes"]},
            "warnings": plan["warnings"],
            "signals": (plan.get("signals") or [])[:6]}


def _apply_one(settings, conn, plan: dict) -> None:
    """写一篇：`meta.json`（合并、只 set 不删）→ `documents` 行（含 meta 块刷新）。"""
    from labs_core import files as F
    from labs_rag import index as _index

    doc_id = plan["doc_id"]
    domain, pid = F.split_doc_id(doc_id)
    meta_path = F.paper_dir(settings, domain, pid) / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) or {}
    upd = dict(plan.get("updates") or {})
    for k, v in upd.items():
        meta[k] = v
    # 只 set 不删；序列化参数与既有写点一致（import_ 写 meta.json 用 indent=1 + 末尾换行）
    F.atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
    # documents 行与 meta 块：复用 `index_document(with_pdf=False)`（不碰 PDF/版面，
    # 只刷新 note/meta 块 + `documents` 行），提交交给本函数（顺带修复 B1-01 记的
    # "分支①不自提交"历史口径 —— 这里显式 commit）。
    _index.index_document(settings, doc_id, conn=conn, with_pdf=False)
    conn.commit()


# ---------------------------------------------------------------------------
# 六、报告/CLI 辅助
# ---------------------------------------------------------------------------

def format_summary(result: dict, *, examples: int = 10) -> str:
    """把 `backfill()` 结果渲染成人读文本（CLI 与 `.work/` 报告共用）。"""
    lines: list[str] = []
    mode = "APPLY（真写）" if result.get("mode") == "apply" else "DRY-RUN（零写出）"
    lines.append(f"回填模式：{mode}")
    lines.append(f"扫描 {result.get('scanned', 0)} 篇 / 将改 {result.get('changed', 0)} 篇 / "
                 f"无变化 {result.get('unchanged', 0)} 篇 / 跳过 {result.get('skipped_n', 0)} 篇")
    if result.get("field_changes"):
        parts = [f"{k}={v}" for k, v in sorted(result["field_changes"].items())]
        lines.append("字段影响：" + "  ".join(parts))
    if result.get("doc_types"):
        parts = [f"{k}={v}" for k, v in sorted(result["doc_types"].items(),
                                               key=lambda kv: -kv[1])]
        lines.append("类型分布（回填后）：" + "  ".join(parts))
    if result.get("skipped"):
        for s in result["skipped"]:
            lines.append(f"  · 跳过 {s['doc_id']}：{s['reason']}")
    if result.get("samples"):
        lines.append(f"示例（前 {min(examples, len(result['samples']))} 条）：")
        for s in result["samples"][:examples]:
            lines.append(f"  · {s['doc_id']}")
            for k in s["changes"]:
                lines.append(f"      {k}: {s['before'].get(k)!r} -> {s['after'].get(k)!r}")
            if s.get("warnings"):
                lines.append(f"      warnings: {'；'.join(s['warnings'])[:200]}")
    if result.get("audit"):
        lines.append(f"审计：{result['audit']}")
    if result.get("failed"):
        lines.append(f"失败 {len(result['failed'])} 篇：")
        for f in result["failed"][:10]:
            lines.append(f"  ✗ {f['doc_id']}：{f['error']}")
    if result.get("error"):
        lines.append("错误：" + str(result["error"]))
    lines.append(f"耗时 {result.get('elapsed_s', 0)} s")
    return "\n".join(lines)
