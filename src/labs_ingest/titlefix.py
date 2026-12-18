"""标题抽取与修复（v1.31.0 / 第三十轮）。

## 为什么单开一个模块

用户 2026-11-13 报：批量导入的 25 篇里有 10 篇标题变成**首字母串**——
`A O -B M E I I C R A`、`W -S O C S S LLM I D A`、`R -E R L P -T E E P A`……

根因（已实测，见台账第 30 轮 §1.4）：旧实现 `_first_page_title()`（`ingest/import_.py`）
按**字号**筛词再拼：

```python
top = max(size)
keep = [w for w in words if size(w) >= top * 0.82]   # ← 一刀切掉 11.5pt 的词身
```

而那批 PDF 的标题是**小型大写字（small caps）**排版：每词首字母 14.35 pt、其余字母 11.5 pt。
`14.44 × 0.82 = 11.84` 正好把词身全砍掉，只剩首字母 → 拼出首字母串。

## 修法（三层，逐层兜底）

1. **按行取字重建**：用 `page.chars` 聚类成行，行内**最大字号**达标即整行入选（不再按字砍），
   再按**字符间距**决定要不要补空格（small caps 的字间距很小）。
2. **PDF 元数据 `/Title`**：合法就用（长度 12–300、不是文件名/`untitled`/`Microsoft Word`/`LaTeX`）。
3. **保守判定**：只有"当前标题明显碎裂"（单字母大写 token 占 ≥35%，或无小写且词数 ≥4）才替换；
   合法全大写标题（期刊体）**不动**。

全部本地、零模型调用（`--arxiv` 走 arXiv 公开接口时才联网）。
"""
from __future__ import annotations

import re
from pathlib import Path

# 明显不是标题的 /Title 值
_BAD_META = re.compile(r"^(untitled|microsoft word|latex|no title|unknown|paper|document)\b", re.I)

# 通用**模板占位串**判据（R52）。为什么必须泛化而不是按会议枚举：
# 大量出版商模板会把"填写说明"写进 PDF 元数据 /Title 或首页可见文字，例如
#   "Conference title, upper and lower case, bolded, 18 point type, centered"
#   "Insert title here" / "Author names and affiliations" / "Abstract" 占位行。
# 这些不是任何一篇论文的题名；命中即拒绝（作为 /Title 与 text 候选都要拒）。
_PLACEHOLDER_ANCHOR = re.compile(
    r"(?i)^\s*(conference|paper|article|manuscript)\s+title\b|"
    r"^\s*insert\s+(the\s+)?title|^\s*title\s*:?\s*$|\btitle\s+here\b|"
    r"^\s*(author|authors)\s*(names?|affiliations?)\b|^\s*affiliations?\b|"
    r"^\s*abstract\s*(—|:)?\s*$|^\s*keywords?\s*(—|:)?\s*$|"
    r"^\s*placeholder\b|^\s*type\s+your\s+title|^\s*replace\s+this")
# "排版指令"词：单个出现可能只是正常词汇；**≥2 个不同指令**同时出现时才判模板说明。
_INSTRUCTION_TOKENS = re.compile(
    r"(?i)\b(upper\s+and\s+lower\s+case|\d{1,2}\s*point\s*type|point\s+type|"
    r"bolded|italicized|centered|left[- ]justified|right[- ]justified|"
    r"double[- ]spaced|single[- ]spaced)\b")


def is_placeholder(text: str) -> bool:
    """这段文字是不是**模板/占位说明**（不是论文题名）。

    判据（保守，避免误伤真实标题）：
      ① 以"Conference/Paper title / Insert title / Author names / Abstract"等**开头**的说明行；或
      ② 同时含 **≥2 个不同排版指令词**（upper and lower case / 18 point type / bolded / centered…）。
    只出现一个指令词（例如真实标题里出现 "centered"）**不判占位**。
    """
    t = " ".join(str(text or "").split())
    if not t:
        return False
    if _PLACEHOLDER_ANCHOR.search(t):
        return True
    found = {m.group(1).lower() for m in _INSTRUCTION_TOKENS.finditer(t)}
    # 必须同时出现"排版规格"类证据（upper and lower case / N point type），
    # 光有 bolded/centered 这种普通词不算——避免误伤 "A centered study of bolded claims"。
    has_spec = bool(re.search(r"(?i)(upper\s+and\s+lower\s+case|\d{1,2}\s*point\s*type|point\s+type)", t))
    return has_spec and len(found) >= 2



# 刊头/期刊名（第四十五轮 · P0 红线）：这些词开头的行**永远不是论文题名**。
# 实测事故：《An AND-type 1T-FeFET array…》的首页第一、二行是
# `SCIENCE CHINA` / `Information Sciences`（14 pt，比题名的 12 pt 还大），
# 旧实现按"最大字号"选行 → 题名被录成刊名，进而 doc_id / venue / DOI 全部跟着错。
_MASTHEAD_RE = re.compile(
    r"(?i)^(science\s+china|nature(\s+\w+)?$|science\s*$|cell(\s+\w+)?$|ieee(\s+\w+)*|acm(\s+\w+)*|"
    r"proceedings\s+of|journal\s+of|transactions\s+on|applied\s+physics|physical\s+review|"
    r"optics\s+express|optics\s+letters|photonics\s+(research|technology)|"
    r"arxiv\s+preprint|research\s+article|review\s+article|original\s+article|"
    r"article\s*$|review\s*$|letter\s*$|communication\s*$|editorial\s*$|"
    r"advances?\s+in|frontiers\s+in|annals\s+of|bulletin\s+of|"
    r"international\s+journal|chinese\s+journal|acta\s+\w+|"
    r"第\s*\d+\s*卷|第\s*\d+\s*期)")
_JOURNAL_HINT = re.compile(r"(?i)\b(informations?\s+sciences?|transactions|journal|proceedings|"
                           r"letters|communications|magazine|review|advances|bulletin|annals)\b")


def is_masthead(text: str) -> bool:
    """这行/这段是不是**刊头、期刊名、栏目名**（不是论文题名）。"""
    t = " ".join(str(text or "").split())
    if not t:
        return False
    if _MASTHEAD_RE.match(t):
        return True
    # 短且整段都是"期刊词"：如 `Information Sciences` / `Nature Communications`
    toks = t.split()
    if len(toks) <= 4 and _JOURNAL_HINT.search(t) and not re.search(r"[.:;]", t):
        return True
    return False


def _title_like(text: str) -> bool:
    """候选行/块能不能当题名（题名形态的**必要条件**，全部可判定）。"""
    t = " ".join(str(text or "").split())
    if len(re.sub(r"[^A-Za-z]", "", t)) < 8:
        return False
    if is_placeholder(t):
        return False
    if is_masthead(t):
        return False
    if re.search(r"(?i)^(abstract|keywords?|index terms|introduction|received|accepted|"
                 r"published|revised|corresponding|doi|https?://|www\.)", t):
        return False
    if re.search(r"(?i)\b(university|institut|laborator|department|college|academy|school|"
                 r"hospital|corporation|inc\.?|ltd\.?|gmbh|press)\b", t):
        return False
    if re.search(r"@|https?://|\.(com|org|cn|net)\b", t):
        return False
    # 数字/符号占比过高（卷期行、日期行、DOI 行、表格行）
    digits = sum(1 for c in t if c.isdigit())
    if digits > max(3, 0.18 * len(t)):
        return False
    return True


def looks_garbled(title: str) -> bool:
    """标题是不是"碎裂"的（首字母串 / 几乎没小写字母）。

    判据（两条，任一命中即算碎裂）：
      ① 单字母大写 token 占比 ≥ 35%（且 token ≥ 3 个）—— 首字母串的典型形态；
      ② 完全没有小写字母、但有大写字母且 token ≥ 4 —— 除非它本来就是 acronym 标题，
         这类会走人工复核（脚本里单独列出来），不会被自动改写。
    ⚠️ 故意**不**把 `title_ok()` 的那套"必须有 ≥2 个字母的单词"混进来：那是"可信度"，
    这里是"排版碎裂"，两个问题不能用一个阈值糊过去。
    """
    t = " ".join(str(title or "").split())
    if len(t) < 8:
        return True
    toks = t.split()
    single = [x for x in toks if len(x) == 1 and x.isupper()]
    if len(toks) >= 3 and len(single) / len(toks) >= 0.35:
        return True
    # 全大写：**不能一律判坏**——期刊体标题本来就全大写（实测
    # `OPTICAL FIBER FLUORESCENCE THERMOMETERS BASED ON …` 是合法标题，被误判过一次）。
    # 真正碎裂的全大写特征是"词都很短"（首字母串），用**中位词长 ≤2** 区分。
    if not re.search(r"[a-z]", t) and re.search(r"[A-Z]", t) and len(toks) >= 4:
        lens = sorted(len(x) for x in toks)
        med = lens[len(lens) // 2]
        if med <= 2:
            return True
    return False


def sane_meta_title(title: str) -> str:
    """PDF 元数据里的 `/Title` 能不能直接当标题用（不能用返回空串）。"""
    t = " ".join(str(title or "").split())
    if is_placeholder(t):
        return ""
    if not (12 <= len(t) <= 300):
        return ""
    if _BAD_META.match(t):
        return ""
    if t.lower().endswith((".pdf", ".dvi", ".tex")):
        return ""
    # 至少要像人话：有 2 个词，或者有一个 ≥4 字母的小写单词
    if len(t.split()) < 2 and not re.search(r"[a-z]{4,}", t):
        return ""
    # 允许缩写标题（全大写）——但需要 ≥3 个词才算"像标题"
    if not re.search(r"[a-z]", t) and len(t.split()) < 3:
        return ""
    return t


def join_line_chars(chars: list[dict], *, gap_ratio: float = 0.22) -> str:
    """按 x 顺序拼接一行字符，**只在间距够大时补空格**。

    `chars` 是 pdfplumber 的 char dict（需含 `text` / `x0` / `x1` / `size`）。
    small caps 标题里同一单词内相邻字母的间距通常 < 0.1em，
    而词与词之间 ≈ 0.3–0.6em，所以用 `gap_ratio × size` 当分界。
    """
    if not chars:
        return ""
    out: list[str] = []
    prev_x1 = None
    prev_size = 12.0
    for c in sorted(chars, key=lambda z: float(z.get("x0") or 0)):
        ch = str(c.get("text") or "")
        if not ch:
            continue
        size = float(c.get("size") or prev_size or 12.0)
        x0 = float(c.get("x0") or 0)
        x1 = float(c.get("x1") or x0)
        if prev_x1 is not None:
            gap = x0 - prev_x1
            # 负间距（字距收紧）不补空格；明显大于阈值才补
            if gap > max(1.0, gap_ratio * max(size, prev_size)):
                out.append(" ")
        out.append(ch)
        prev_x1 = x1
        prev_size = size
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _line_rows(page, *, tol_ratio: float = 0.45) -> list[list[dict]]:
    """把字符按**基线行**聚类（容差随字号缩放）。返回按 top 从上到下的行列表。"""
    chars = [c for c in (page.chars or []) if str(c.get("text") or "").strip()]
    if not chars:
        return []
    rows: list[list[dict]] = []
    for c in sorted(chars, key=lambda z: (round(float(z.get("top") or 0), 1),
                                          float(z.get("x0") or 0))):
        if rows:
            last = rows[-1]
            ref = last[-1]
            size = float(ref.get("size") or 12.0)
            tol = max(1.2, tol_ratio * size)
            if abs(float(c.get("top") or 0) - float(ref.get("top") or 0)) <= tol:
                last.append(c)
                continue
        rows.append([c])
    return rows


def _row_info(row: list[dict]) -> dict:
    sizes = [float(c.get("size") or 0) for c in row]
    return {"text": join_line_chars(row),
            "size": max(sizes) if sizes else 0.0,
            "top": min(float(c.get("top") or 0) for c in row),
            "x0": min(float(c.get("x0") or 0) for c in row),
            "x1": max(float(c.get("x1") or 0) for c in row),
            "n": len(re.sub(r"[^A-Za-z]", "", join_line_chars(row)))}


def extract_title(pdf: str | Path) -> str:
    """从 PDF 首页抽标题（第四十五轮重写：**字号优先 + 刊头剔除**）。

    与旧实现的唯一差别就是"先剔刊头再按字号取"：

      · 旧实现直接取"页面上字号最大的行"，而《An AND-type 1T-FeFET array…》的首页
        `SCIENCE CHINA` / `Information Sciences`（刊头）字号比题名**还大** ⇒ 题名被录成刊名；
      · 现在先把刊头/期刊名/卷期行/机构行/URL 行剔掉（`_title_like` + `is_masthead`），
        再在**剩下的行**里取"字号 ≥ 最大值 ×0.82"的连续行（最多 3 行）拼成题名。

    为什么不用"块级打分"：试过一版按 `字号×字母数` 给连续块打分，结果摘要段（行多、字母多）
    反而压过题名（实测 7 篇里 5 篇选成摘要首段）。题名的判据是**字号最大且短**，
    不是"字数多"，所以这里回到字号优先，只补上刊头排除。
    """
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            if not doc.pages:
                return ""
            page = doc.pages[0]
            rows = _line_rows(page)
            if not rows:
                return ""
            h_page = float(page.height or 0) or 1.0
            infos = [_row_info(r) for r in rows]
            cand_rows = [x for x in infos
                         if x["n"] >= 8 and x["top"] / h_page <= 0.55 and _title_like(x["text"])]
            if not cand_rows:
                return ""
            top = max(x["size"] for x in cand_rows)
            picked: list[dict] = []
            for x in cand_rows:
                if x["size"] < top * 0.82:
                    continue
                if picked:
                    prev = picked[-1]
                    gap = x["top"] - prev["top"]
                    if gap > 1.9 * max(1.0, top):     # 不连续 ⇒ 已越过题名块
                        break
                picked.append(x)
                if len(picked) >= 3:
                    break
            text = re.sub(r"\s+", " ", " ".join(x["text"] for x in picked)).strip()
            if not _title_like(text):
                return ""
            return text[:300]
    except Exception:
        return ""


def meta_title(pdf: str | Path) -> str:
    """PDF 文档元数据里的标题（合法才返回）。"""
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            md = doc.metadata or {}
        return sane_meta_title(md.get("Title") or "")
    except Exception:
        return ""


def best_title(current: str, pdf: str | Path) -> tuple[str, str]:
    """给一篇文献挑最佳标题。返回 `(title, source)`，`source` ∈ {keep, text, meta}。

    规则（保守）：
      · 当前标题**不像坏的** → 原样保留（`keep`）——合法全大写/缩写标题不会被误改；
      · 坏 → **先**用 `/Title`（`meta`，通常大小写最规范）；
      · `/Title` 不可用 → 用按行重建的抽取结果（`text`）；
      · 都不行 → 保留原值（`keep`），由人复核。
    """
    cur = " ".join(str(current or "").split())
    if cur and not looks_garbled(cur) and not is_masthead(cur) and not is_placeholder(cur):
        return cur, "keep"
    # 坏标题：**优先用 `/Title`**——它通常是作者/期刊给的"正确大小写"版本，
    # 而我们按行重建出来的往往是全大写字（small caps 的可见形态），可读性差一档。
    mt = meta_title(pdf)
    if mt and not looks_garbled(mt) and not is_masthead(mt) and not is_placeholder(mt):
        return mt, "meta"
    cand = extract_title(pdf)
    if cand and not looks_garbled(cand) and not is_masthead(cand) and not is_placeholder(cand):
        return cand, "text"
    return cur, "keep"


# 会话码（OFC 等会议文件名常见：`Tu2D.2_…`、`M2E.4 …`）、日期前缀、arXiv 号
_SESSION_PREFIX_RE = re.compile(r"^[A-Za-z]{1,3}\d+[A-Za-z]*\.\d+[A-Za-z0-9.]*[\s_-]*")
_ARXIV_NAME_RE = re.compile(r"^\d{4}\.\d{4,5}(v\d+)?")
_DATE_PREFIX_RE = re.compile(r"^(19|20)\d{2}[-_年.]?\d{1,2}[-_月.]?\d{1,2}[-_日.]*")


def filename_title(pdf: str | Path) -> str:
    """从 PDF **文件名**推一个像标题的串（通用兜底，不依赖任何会议模板）。

    为什么需要：会议/期刊作者常把文件名写成 `会话码_标题.pdf`，而 PDF 内部文字层
    可能损坏/不可抽（或 `/Title` 是模板占位）。文件名里的标题是**可溯源的真值**。
    规则（保守）：去扩展名 → 去会话码/arXiv 号/日期前缀 → 下划线/多余连字符换空格 →
    命中 `_title_like` 且不像占位串才采用；否则返回空串。
    """
    try:
        stem = Path(str(pdf)).stem
    except Exception:                                            # noqa: BLE001
        return ""
    t = str(stem).replace("_", " ").replace("--", " ")
    t = re.sub(r"\s{2,}", " ", t).strip()
    for _ in range(2):
        t = _SESSION_PREFIX_RE.sub("", t).strip()
        t = _DATE_PREFIX_RE.sub("", t).strip()
        t = _ARXIV_NAME_RE.sub("", t).strip()
    t = re.sub(r"^[\s\-–—.:]+", "", t)
    t = re.sub(r"[\s\-–—.:]+$", "", t)
    if len(t.split()) < 2:
        return ""
    if not _title_like(t) or is_placeholder(t):
        return ""
    return t[:300]
