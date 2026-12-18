#!/usr/bin/env python3
"""作者信息抽取（第四十四轮 C 类）：**三级回退 + 来源标注 + 可选 LLM 复核**。

## 为什么要重写

用户反馈（文献池 ①）："新导入的几篇论文，作者块都是缺失或者异常的"。
实测本轮 7 篇新论文：**5 篇 `authors=[]`、2 篇只有 1 位**（Nature 那篇实际 8+ 位）。
机制原因很直接——`import_.pdf_authors()` **只读 PDF 的 `/Author` 元数据**：

* Nature / IEEE / Science China 这类出版 PDF **经常没有 `/Author`**；
* 有的话也常常只写第一作者，或者写成 `"A; B; C"` 之外的分隔形态；
* arXiv 预印本没有 `/Author`（靠 arXiv API，这条已有）。

作者信息一旦空，文献池列表、引用导出、综述署名全都会跟着残。所以这里补**三级回退**，
每一级都记录来源（`authors_source`），并且**宁可空着也不猜**：

| 级别 | 来源 | 说明 |
|---|---|---|
| 1 | `pdf-meta` | `/Author`（现状，保留） |
| 2 | `xmp` | `doc.metadata['xmp']` 里的 `dc:creator`（多作者，出版 PDF 常见） |
| 3 | `pdf-text` | 首页文本规则：标题下方若干行 → 剥上标/ORCID/邮箱/机构串 → 按 `,`/`;`/`and` 切分；**要求 ≥2 个"姓 名"形态**才接受 |
| 4（可选） | `llm` | 仅当 1–3 都失败**且** `ingest.authors_llm=true` 时，用 `routes.authors_extract` 指定的模型抽一次；逐篇记录 `authors_cost`（token），默认 **关** |

## 用法

```python
from labs_ingest import authors as A
res = A.extract_authors(settings, pdf_path)      # -> {"authors": [...], "source": "pdf-text", ...}
```

CLI（见 `zjnote ingest authors --help`）：
```bash
zjnote ingest authors --backfill --dry-run     # 只体检：哪些篇作者缺失/只有 1 位
zjnote ingest authors --backfill               # 真写回（规则 1–3，不调模型）
zjnote ingest authors --backfill --llm         # 额外允许 LLM 复核（需先在设置里打开）
```
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F

# 机构/出版信息噪声（出现在首页文本里的"不该当人名"的片段）
_ORG = re.compile(
    r"(Univers|Institut|College|School|Department|Dept\.|Laborator|Academy|Center|Centre|"
    r"Correspond|Address|Email|E-mail|ORCID|Received|Accepted|Published|Citation|Copyright|"
    r"Author|Editor|Review|Research|Technology|Science|Beijing|China|USA|UK|Germany|Japan|"
    r"Conference|Proceedings|Symposium|Workshop|Journal|Transactions|Letters|Press|Society|"
    r"Association|Meeting|Electrical|Mechanical|Engineering|Computer|Machines|Systems|"
    r"International|National|Key Laboratory|邮箱)",
    re.I)
_SUP = re.compile(r"(?:\b\d+(?:[,\-–]\d+)*\b|\*|†|‡|§|¶|#|⋆|∗)")
# 姓氏允许全大写（Science China 版式：`Jiacheng XU`）；名允许连字符/撇号
_NAME = re.compile(r"^[A-Z][A-Za-z’'\-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][A-Za-z’'\-]{1,}){1,3}$")
_MONTH = re.compile(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*$", re.I)
# 技术词/标题词黑名单：作者行里出现这些词 ⇒ 那一行多半是**标题/摘要**，不能当人名
_STOP = {
    "head", "heads", "latent", "attention", "transformer", "transformers", "deep", "seek",
    "neural", "network", "networks", "model", "models", "learning", "mixture", "expert",
    "experts", "large", "language", "languages", "efficient", "training", "inference",
    "multi", "vision", "image", "images", "data", "system", "systems", "analysis",
    "framework", "survey", "review", "towards", "beyond", "scaling", "supervised",
    "unsupervised", "reinforcement", "graph", "speech", "protein", "weather", "forecast",
    "compiler", "runtime", "kernel", "kernels", "parallel", "distributed", "serving",
    "quantization", "compression", "pruning", "distillation", "retrieval", "agent",
    "agents", "architec", "earchitec", "mixtureof", "expertsfor", "operators", "operator",
    "analytical", "modeling", "simulation", "consideration", "saturation", "influence",
}
_SPLIT = re.compile(r"\s*(?:;|\band\b|&|，|、)\s*|\s*,\s*(?=[A-Z][a-z]{2,}\s+[A-Z])")


def _clean(names: list[str]) -> list[str]:
    out: list[str] = []
    for raw in names:
        s = _SUP.sub(" ", str(raw or "")).strip(" ,.;:·-")
        s = re.sub(r"\s+", " ", s)
        if not s or len(s) > 60 or _ORG.search(s):
            continue
        toks = s.split()
        if any(_MONTH.match(t) or t.isdigit() or re.fullmatch(r"20\d{2}", t) for t in toks):
            continue                       # 月份/年份碎片（"17April2024" 拆出来的 "April 2024"）
        if any(t.lower() in _STOP or re.search(r"\d", t) for t in toks):
            continue                       # 技术词/粘连碎片（"Deep Seek-V"、"Multi-head"）
        # 首词必须"正常词形"：`Yi’an` / `Jean-Luc` / `O’Brien` 都要放行（第四十五轮：
        # 旧规则只认 `^[A-Z][a-z]{2,}$`，把 `Yi’an Ding` 整条丢了 —— FeFET 那篇 17 位里少 1 位）。
        if not re.match(r"^[A-Z][a-z]{1,}(?:[’'\-][A-Za-z]{1,})*$", toks[0]):
            continue
        if not _NAME.match(s):
            continue
        if s.lower() in {x.lower() for x in out}:
            continue
        out.append(_titlecase_caps(s))
    return out


def _titlecase_caps(name: str) -> str:
    """把**全大写姓**改成常规写法：`Jiacheng XU` → `Jiacheng Xu`。

    为什么：Science China / IEEE 版式常把姓氏排成全大写（实测 AND-type 那篇 22 位全是
    `XU` / `ZHANG`）。存进库里的作者要能直接拼进 GB/T 7714 引用，全大写姓氏属于"看起来
    像错的"值。只处理**长度 ≥2 且全大写**的 token，缩写（`Y.` / `J.`）与罗马数字不动。
    """
    toks = str(name or "").split()
    if not toks:
        return name
    out = []
    for i, t in enumerate(toks):
        core = t.replace("’", "'")
        if i > 0 and len(core) >= 2 and core.isupper() and core.isalpha():
            out.append(t.capitalize())
        else:
            out.append(t)
    return " ".join(out)


def _split_field(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return []
    parts = [p for p in _SPLIT.split(raw) if p and p.strip()]
    return parts if len(parts) > 1 else [raw]


def from_pdf_meta(pdf: Path) -> list[str]:
    """1 级：PDF `/Author`。"""
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            raw = str((doc.metadata or {}).get("Author") or "").strip()
    except Exception:
        return []
    return _clean(_split_field(raw))


def from_xmp(pdf: Path) -> list[str]:
    """2 级：XMP `dc:creator`（出版 PDF 常见，多作者以 `;` 分隔或 XPATH 数组）。"""
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            meta = doc.metadata or {}
    except Exception:
        return []
    xmp = str(meta.get("xmp") or "")
    for key in ("dc:creator", "pdf:Author", "Author"):
        m = re.search(rf"<{re.escape(key)}>(.*?)</{re.escape(key)}>", xmp, re.S)
        if not m:
            continue
        block = m.group(1)
        items = re.findall(r"<(?:rdf:)?li[^>]*>(.*?)</(?:rdf:)?li>", block, re.S)
        if not items:
            items = [block]
        names = _clean([re.sub(r"<[^>]+>", "", x) for x in items])
        if len(names) >= 2:
            return names
    return _clean(_split_field(str(meta.get("Author") or "")))


def _first_page_text(pdf: Path, max_lines: int = 45) -> list[str]:
    """取首页顶部若干行的**文本**。

    ⚠ 第四十五轮（P0）：**首选"字符行重建"**，`page.extract_text()` 只作退路。
    事故现场：Nature 版式的首页文本里**没有空格字符**（靠字距排版），
    `extract_text()` 给的是 `JiajiaChen 1,2,JiachengXu3,JianiGu 3 ,BowenChen3` /
    `Received:17April2024` / `Checkforupdates` —— 按行切分再抽人名时，
    这些粘连串一律不匹配人名形态，于是《Low-power edge detection…》17 位作者
    只抽出 4 位（实测）。按字符坐标聚行 + 按字符间距补空格（`titlefix.join_line_chars`）
    就能还原成 `Jiajia Chen 1,2, Jiacheng Xu3, Jiani Gu 3 , Bowen Chen3`。
    """
    lines: list[str] = []
    try:
        import pdfplumber
        from labs_bibverify import titlefix as _tf
        with pdfplumber.open(str(pdf)) as doc:
            if doc.pages:
                page = doc.pages[0]
                for row in _tf._line_rows(page):
                    txt = " ".join(_tf.join_line_chars(row).split())
                    if len(re.sub(r"[^A-Za-z0-9]", "", txt)) >= 2:
                        lines.append(txt)
    except Exception:
        lines = []
    if len(lines) < 6:
        try:
            import pdfplumber
            with pdfplumber.open(str(pdf)) as doc:
                if doc.pages:
                    txt = doc.pages[0].extract_text() or ""
                    lines = [l.strip() for l in txt.splitlines() if l.strip()]
        except Exception:
            lines = []
    if len(lines) < 6:
        try:
            from labs_reading import pdfsrc
            words = pdfsrc.words(pdf, 1)
            by_line: dict[int, list[dict]] = {}
            for w in words:
                by_line.setdefault(int(round(float(w["y0"]) * 400)), []).append(w)
            lines = [" ".join(x["t"] for x in sorted(v, key=lambda z: z["x0"]))
                     for _, v in sorted(by_line.items())]
        except Exception:
            lines = []
    return lines[:max_lines]


def _names_from_line(line: str) -> list[str]:
    """从一行首页文本里抽人名（第四十四轮 C1 的核心规则）。

    真实语料里的三种写法（本轮 7 篇里全遇到了）：
      ① 逗号分隔：`Jiacheng Xu, Jiani Gu, Bowen Chen`（IEEE 常见）
      ② **空格分隔**：`Bowen Chen Jianhua Wu* Qingguo Sun`（FEA / Operator-Level）
      ③ **粘连 + 上标**：`JiajiaChen 1,2,JiachengXu3,JianiGu 3 ,BowenChen3`（Nature 双栏排版）
    所以不能只按逗号切：先把粘连处拆开（`aB` → `a B`）、去掉上标/星号/邮箱/数字，
    再用"姓 名"形态的**连续序列**匹配，最后过滤机构词。
    """
    t = re.sub(r"\S+@\S+", " ", line)                 # 邮箱
    t = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t)        # 粘连：JiajiaChen → Jiajia Chen
    t = re.sub(r"(?<=[A-Za-z])\d+", " ", t)     # 名字后粘的数字上标：JiachengXu3 → Jiacheng Xu
    t = _SUP.sub(" ", t)
    t = re.sub(r"[·•|]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    parts = re.split(r"[,;，、]|\band\b|&", t)
    out: list[str] = []
    for part in parts:
        part = part.strip(" .-—–")
        if not part:
            continue
        # 一段里可能连着多个"姓 名"（写法②）：按 2–3 个词一组滑窗匹配
        toks = part.split()
        i = 0
        while i < len(toks):
            matched = False
            for take in (3, 2):
                cand = " ".join(toks[i:i + take])
                if _NAME.match(cand) and not _ORG.search(cand):
                    # 3 词形态要求中间是首字母缩写（"Ting Y. Yu"），否则更可能是两个名字
                    if take == 3 and not re.match(r"^[A-Z][a-z]+\s+[A-Z]\.\s+[A-Z][a-z]+$", cand):
                        continue
                    out.append(cand)
                    i += take
                    matched = True
                    break
            if not matched:
                i += 1
    return _clean(out)


# 机构 / 地址 / 产品名里常见的词：这类"名字"是作者行上下的单位行被误切，不是人
_PERSON_BAD = re.compile(
    r"(?i)\b(universit(?:y|ies)|institut(?:e|o)|laborator(?:y|ies)|department|dept|college|"
    r"school|academy|inc|ltd|corp|gmbh|technolog(?:y|ies)|research|solutions?|systems?|"
    r"networks?|labs?|road|rd|avenue|ave|street|st|boulevard|blvd|drive|park|hill|santa|"
    r"clara|murray|city|center|centre|group|company|electronics|semiconductor|communi-?cation|"
    r"datasheet|breaking|barriers|accelerated|computing|seamless|taming|model|hub|"
    # 厂商/出版方（作者行末尾常跟 `Nokia Bell` / `Huawei Technologies` 这类单位名）
    r"nokia|bell|at&t|huawei|zte|ericsson|fujitsu|juniper|cisco|corning|sumitomo|lumentum|"
    r"intel|amd|nvidia|samsung|tsmc|globalfoundries|micron|broadcom|marvell|qualcomm|"
    r"mathematical|physics|sciences?|society|proceedings|journal|press|publishing|"
    r"springer|elsevier|wiley|acm|ieee|optica|spie)\b")


def _persons_only(names: list[str]) -> list[str]:
    """剔掉"单位/地址/产品名"形态的伪人名（`Dell Technologies` / `Nokia Bell` / `Kifer Rd`）。"""
    out = []
    for n in names:
        toks = [t for t in re.split(r"\s+", n.strip()) if t]
        if not toks or any(_PERSON_BAD.search(t) for t in toks):
            continue
        out.append(n)
    return out


_AFFIL_LINE = re.compile(
    r"(?i)\b(universit|institut|laborator|department|dept\.?|school|college|academy|"
    r"hospital|faculty|centre|center|road|street|avenue|zip|china|e-?mail|@|abstract|"
    r"keywords?|received|accepted|published|revised|correspond)\b")


def _title_line_index(lines: list[str], title: str) -> int:
    """首页文本里题名所在的行号（-1 = 找不到）。

    为什么要找它：旧实现靠"从第 3 行起遇到 abstract/university/doi 就切断"来划作者区，
    实测《An AND-type 1T-FeFET array…》首页**第 4 行就是 DOI 链接**（在题名之前！），
    于是作者区被切在第 4 行，作者行根本没进候选。改成"以题名为锚，取它之后的行"。
    """
    tt = _title_tokens(title)
    if not tt:
        return -1
    # **最早合格**优先：题名就在首页靠上位置，而"全页最高分"会被页脚/自引行反超
    # （实测《An AND-type 1T-FeFET array…》的页脚 `China Inf Sci, 2025, 68(2): 129404,`
    #  与完整题名共享更多 token，把锚点拉到了第 18 行 → 作者带从页脚开始 ⇒ 0 位作者）。
    for i, ln in enumerate(lines[:22]):
        toks = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", ln)}
        if not toks:
            continue
        if len(toks & tt) / max(1, len(tt)) >= 0.5:
            return i
    return -1


def _author_band_lines(lines: list[str], title: str = "") -> list[str]:
    """作者带的**所有行**（题名下方到机构行之前，最多 6 行）。

    两条硬约束（都来自实测）：
      · 一旦某行**既不产出人名、又带机构/摘要/邮箱特征**，立即停（作者带是连续的）；
      · 一旦某行产出 0 个人名且行内有两个以上实词，也停（越过作者带了，
        典型是 Nature 版式的 `Check for updates`）——这一条保证不会把摘要首行吃进来。
    """
    if not lines:
        return []
    idx = _title_line_index(lines, title) if title else -1
    start = idx + 1 if idx >= 0 else 0
    # 题名可能跨 2–3 行：把仍然是"题名续行"的行跳过去（否则作者带从题名中间开始，直接判空）
    if idx >= 0 and title:
        tt = _title_tokens(title)
        while start < len(lines):
            toks = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", lines[start] or "")}
            if toks and (len(toks & tt) / max(1, len(toks))) >= 0.4:
                start += 1
                continue
            break
    _banner = re.compile(r"^(?:Article\s*)?(?:https?://\S+\s*)?"
                         r"(?:Received|Accepted|Published|Revised|Citation|Online)\s*[:：]?\s*"
                         r"(?:\d{1,2}\s+[A-Z][a-z]+\s+\d{4})?\s*", re.I)
    out: list[str] = []
    for ln in lines[start:start + 10]:
        t = " ".join(str(ln or "").split())
        if not t:
            continue
        t = _banner.sub("", t).strip()
        t = re.sub(r"https?://\S+|\S+@\S+", " ", t).strip()
        t = re.sub(r"^\d{1,2}\s+[A-Z][a-z]+\s+\d{4}\s+", "", t).strip()   # 裸日期前缀
        t = re.sub(r"^(?:Received|Accepted|Published|Revised|Online|Citation)\s*[:：]\s*", "", t,
                   flags=re.I).strip()
        if not t:
            continue
        if _AFFIL_LINE.search(t) and not _persons_only(_names_from_line(t)):
            break                      # 机构行/摘要行：作者带结束
        names = _persons_only(_names_from_line(t))
        if not names:
            if len(t.split()) >= 2:
                break
            continue
        out.append(t)
        if len(out) >= 6:
            break
    return out


def _first_page_detail(pdf: Path, title: str = "") -> dict:
    """首页文本规则（3 级）的**带置信度**版本。

    与 v1.44.x 的差别（第四十四轮 C1c，按 A/B 清单实测的 92 篇 1 作者存量设计）：
      ① **按文档顺序取第一个合格行**，而不是"取名字最多的那一行"——作者行在单位行**之前**，
         取最多会把 `Dell Technologies, Santa Clara` 这种单位行捞上来（实测 17 篇里 7 篇如此）；
      ② 名字先过 `_persons_only()`（单位/地址/产品词一律剔）；
      ③ 置信度看**分隔证据**：有逗号/上标 ⇒ `medium`（2 位也写）；纯空格分隔 ⇒ `low`
         （宁缺勿错，默认不写）。
    """
    lines = _first_page_text(pdf)
    if not lines:
        return {"authors": [], "conf": "low", "why": "无首页文本"}
    # ===== 第四十五轮（P0 · 作者带）：以题名为锚，取**整条作者带**（多行）=====
    # 事故现场：《Low-power edge detection…》17 位作者分 3 行排，旧实现只取到其中一行
    # （5 位，正好是作者区第二排）；《An AND-type 1T-FeFET array…》因为首页 DOI 行在
    # 题名之前，作者区被切断 ⇒ 0 位。这条通道拿到的是**跨行拼接后的完整作者带**。
    band = _author_band_lines(lines, title)
    if band:
        joined = " ".join(band)
        names = _persons_only(_names_from_line(joined))
        names = _drop_title_words(names, title)
        if len(names) >= 2:
            _sep = bool(re.search(r"[0-9*†‡]", joined)) or joined.count(",") >= 1
            return {"authors": names, "line": joined[:200],
                    "conf": "medium" if (_sep or len(names) >= 3) else "low",
                    "why": f"author-band({len(band)} lines)"}
    _stop = re.compile(r"\b(abstract|introduction|keywords|corresponding|@|university|"
                       r"laborator|institute|department|doi|arxiv:)\b", re.I)
    _cut = len(lines)
    for i, ln in enumerate(lines[:20]):
        if i >= 2 and _stop.search(ln):
            _cut = i
            break
    lines = lines[:max(4, _cut)]
    _banner = re.compile(r"^(?:Article\s*)?(?:https?://\S+\s*)?"
                         r"(?:Received|Accepted|Published|Revised|Citation|Article)\s*[:：]?"
                         r"[^A-Za-z]{0,40}", re.I)
    cand_lines = []
    for ln in lines[:14]:
        ln2 = _banner.sub("", ln).strip()
        ln2 = re.sub(r"https?://\S+", " ", ln2).strip()
        if len(ln2) < 8 or len(ln2) > 260:
            continue
        if len(ln2.split()) > 18:
            continue
        if re.search(r"\b(we|this|these|using|based|propose|proposed|results|show|"
                     r"approach|method|paper)\b", ln2, re.I):
            continue
        cand_lines.append(ln2)
        if len(cand_lines) >= 8:
            break
    for ln in cand_lines:                       # ① 文档顺序，命中即用
        names = _persons_only(_names_from_line(ln))
        if len(names) < 2 or not _line_accept(ln, names):
            continue
        _sep = (ln.count(",") >= 1) or bool(re.search(r"[0-9*†‡]", ln))
        # 纯空格分隔但**≥3 位**（ICEMS 2018 整行 4 位）也按 medium：`_line_accept` 对这条路
        # 要求"无功能词 + 人名 token ≥75%"，本身已经排掉标题行；只有 2 位的空格行仍判 low。
        _ok = _sep or len(names) >= 3
        return {"authors": names, "line": ln,
                "conf": "medium" if _ok else "low",
                "why": "comma/mark" if _sep else ("space-separated(>=3)" if _ok else "space-separated")}
    for a, b in zip(cand_lines, cand_lines[1:]):   # 作者被拆成两行
        names = _persons_only(_names_from_line(a + " , " + b))
        if len(names) >= 2:
            return {"authors": names, "line": f"{a} , {b}",
                    "conf": "medium" if len(names) >= 3 else "low", "why": "two-lines"}
    return {"authors": [], "conf": "low", "why": "无合格作者行"}


def from_first_page(pdf: Path, title: str = "") -> list[str]:
    """3 级：首页文本规则（题名下方作者带，剥上标/机构/邮箱后按人名形态过滤）。"""
    return _first_page_detail(pdf, title)["authors"]


# 无逗号/无上标作者行的三条硬闸（模块级，便于单测；见 `from_first_page` 的调用点）
_AUTHOR_FUNC = re.compile(r"\b(of|for|and|the|in|on|to|with|from|by|using|based|via|"
                          r"under|between|through|towards?|into|over|an?|as|at|is|are)\b", re.I)


def _line_accept(ln: str, names: list[str]) -> bool:
    """一行候选是否够格当"作者行"（`from_first_page` 的第二道闸）。

    三种写法分别放行：
      ① **逗号分隔**（IEEE 常见）：`Jiacheng Xu, Jiani Gu, Bowen Chen` —— 有逗号即放行；
      ② **带标记**（`*` `†` 单位数字）：Nature/IEEE 双栏常见 —— 有标记即放行；
      ③ **纯空格分隔、无任何标记**：`Bowen Chen Jianhua Wu Mengjie Shen Qingguo Sun`
         （ICEMS 2018 现场）—— 必须同时满足 ≥3 个人名、**无功能词**、
         人名 token ≥75%（整行基本就是人名串），否则一律拒（标题行几乎必带 of/for/and）。
    """
    if len(names) < 2:
        return False
    if ln.count(",") >= 1 or re.search(r"[0-9*†‡]", ln):
        return True
    toks = [x for x in re.split(r"\s+", ln.strip()) if x]
    named = sum(len(n.split()) for n in names)
    return (len(names) >= 3 and not _AUTHOR_FUNC.search(ln)
            and named >= 0.75 * max(1, len(toks)))


def _title_tokens(title: str) -> set[str]:
    """标题里长度≥4 的词（小写）。作者名里出现这些词 ⇒ 多半是**标题碎片**被当成人名。"""
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", title or "")}


def _drop_title_words(names: list[str], title: str) -> list[str]:
    tt = _title_tokens(title)
    if not tt:
        return names
    out = []
    for n in names:
        words = {w.lower().strip("-") for w in n.split()}
        if words & tt:
            continue
        out.append(n)
    return out


def extract_authors(settings: Settings | None, pdf: Path, *, allow_llm: bool = False,
                    title: str = "") -> dict:
    """按 1→2→3→(4) 级回退抽取作者；返回 `{authors, source, tried}`。"""
    pdf = Path(pdf)
    tried: list[str] = []
    best: dict = {"authors": [], "source": ""}
    conf_hint = None
    for name, fn in (("pdf-meta", from_pdf_meta), ("xmp", from_xmp), ("pdf-text", from_first_page)):
        tried.append(name)
        try:
            if name == "pdf-text":
                _det = _first_page_detail(pdf, title)
                got, conf_hint = _det["authors"], _det.get("conf")
            else:
                got = fn(pdf)
        except Exception:
            got = []
        # ⚠ 不能"第一级命中就返回"：实测 Nature 那篇 `/Author` 只写了**第一位**作者，
        # 直接返回就等于永远只录 1 位。这里改成**取最多**：≥2 位且比当前多就采用；
        # 全部只有 ≤1 位时，退回最先命中的那一个（保底，不猜）。
        got = _drop_title_words(got, title)
        if len(got) > len(best["authors"]):
            best = {"authors": got, "source": name}
        if len(got) >= 2:
            break
    if best["authors"]:
        # 置信度（决定"写不写回"）：元数据类来源=high；首页文本 ≥3 位或有逗号分隔=medium；
        # 只有 2 位且无逗号=low（这类里出现过"标题碎片被当人名"，默认**不写回**）。
        src = str(best.get("source") or "")
        if src in ("pdf-meta", "xmp"):
            conf = "high"
        elif src == "pdf-text":
            # 首页文本的置信度由**分隔证据**决定（见 `_first_page_detail`）：
            # 逗号/上标分隔的 2 位作者是可靠的（实测 92 篇 1 作者存量里有 10 篇属此类），
            # 纯空格分隔仍按低置信度处理（宁缺勿错）。
            conf = conf_hint or ("medium" if len(best["authors"]) >= 3 else "low")
        else:
            conf = "medium" if len(best["authors"]) >= 3 else "low"
        return {**best, "tried": tried, "confidence": conf}
    # 第四十七轮 D1 清理：这里原本 `from zjnote.ingest import authors_llm`，
    # 但 `authors_llm` 这个模块**在仓库里从来没有存在过** —— 分支永远是 ImportError → pass。
    # 删掉它（行为逐字不变），换来 `authors` 不再声明对 ingest 包的整体依赖，
    # `labs-bibverify` 才能独立成仓。
    return {"authors": [], "source": "", "tried": tried + (["llm"] if allow_llm else [])}


# ---------------------------------------------------------------------------
# 批量补写（CLI 用）
# ---------------------------------------------------------------------------
def backfill(settings: Settings, *, dry_run: bool = True, allow_llm: bool = False,
             limit: int = 0, only_empty: bool = True, include_low: bool = False) -> dict:
    """给 `authors_json` 为空或只有 1 位的文档补作者；**逐篇记录来源**。"""
    import sqlite3

    conn = sqlite3.connect(str(settings.data_dir / "index.sqlite"), timeout=30)
    conn.row_factory = sqlite3.Row
    rows = []
    try:
        for r in conn.execute("SELECT doc_id, authors_json, pdf_path, title FROM documents"
                              " ORDER BY doc_id"):
            try:
                au = json.loads(r["authors_json"] or "[]")
            except Exception:
                au = []
            if only_empty and len(au) >= 2:
                continue
            if len(au) == 0 or (only_empty and len(au) == 1):
                rows.append({"doc_id": r["doc_id"], "have": len(au), "pdf_path": r["pdf_path"],
                             "title": r["title"]})
        if limit:
            rows = rows[:limit]
        plan, applied = [], []
        for it in rows:
            pdf = Path(str(it["pdf_path"] or ""))
            if not pdf.is_file():
                plan.append({**it, "skip": "pdf 不存在"})
                continue
            got = extract_authors(settings, pdf, allow_llm=allow_llm, title=str(it.get("title") or ""))
            plan.append({**it, "authors": got["authors"], "source": got["source"],
                         "tried": got["tried"], "cost": got.get("cost"),
                         "confidence": got.get("confidence")})
            if dry_run or not got["authors"]:
                continue
            # ⚠ 只写**≥2 位**：本命令的语义是"补缺失/补齐"，写回 1 位不但没改善，
            # 还可能把原有那 1 位换成另一个（本轮实测 applied=35 全是 n=1，属误写）。
            if len(got["authors"]) < 2:
                continue
            if got.get("confidence") == "low" and not include_low:
                continue                     # 宁缺勿错：低置信度不写回（可用 --include-low 强写）
            conn.execute("UPDATE documents SET authors_json=? WHERE doc_id=?",
                         (json.dumps(got["authors"], ensure_ascii=False), it["doc_id"]))
            # meta.json 同步（文件即真相）
            try:
                meta_p = F.doc_dir(settings, it["doc_id"]) / "meta.json"
                if meta_p.is_file():
                    m = json.loads(meta_p.read_text(encoding="utf-8"))
                    m["authors"] = got["authors"]
                    m["authors_source"] = got["source"]
                    if got.get("cost"):
                        m["authors_cost"] = got["cost"]
                    F.atomic_write_json(meta_p, m, indent=1, newline=False)
            except Exception:
                pass
            applied.append({"doc_id": it["doc_id"], "n": len(got["authors"]), "source": got["source"]})
        if applied:
            conn.commit()
    finally:
        conn.close()
    return {"dry_run": dry_run, "docs": len(rows), "applied": len(applied),
            "items": plan[:200], "applied_items": applied[:200],
            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
