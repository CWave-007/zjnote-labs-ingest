"""受校验的 LLM 字段抽取（v1.37.0 / 第三十六轮 · P2d）。

## 定位：**只做抽取，不做补全**；默认关闭

用户红线（2026-11-16）：*"文献引用格式不允许有任何信息编造，如果不确定那就空着。"*

因此这一层与"让模型补元数据"有本质区别：
  · 输入是**我们已有的原文**（PDF 首页文本 / 版权行），输出只能是**原文里出现过的片段**；
  · 每个字段都要过 `verify_extracted()`：值必须是原文的**子串**（忽略空白与全/半角差异），
    不是就整条丢弃 —— 模型即使"编得很像"，也会在这一步被拦住；
  · 默认 `enrich(use_llm=False)`：Crossref + PDF 规则已能覆盖绝大多数正式发表信息，
    这一步只在用户显式开启且有原文证据时才用。

## 为什么还留它

规则抽取（`published.extract`）擅长 `DOI:`、`© 2026 IEEE`、`Proc. of …` 这类**固定形态**；
但"卷期页码"在不同出版社的排版里形态各异（`Vol. 12, No. 3, pp. 45–67` /
`12(3):45-67` / `45–67, Mar. 2026`）。这类**形态多变但文本明确**的字段，正是 LLM 擅长的"抽取"任务。
"""
from __future__ import annotations

import re

WANT = ("venue", "doi", "volume", "number", "pages", "publisher", "year")

PROMPT = """下面是一篇论文首页的文本。请**只从这段文本里**抽取文献信息，抽不到就返回 null。
严禁推断、补全、改写或使用你的先验知识（例如不要根据会议缩写猜刊名，不要补全 DOI 前缀）。

要抽取的字段（JSON 对象，缺失填 null）：
- venue: 期刊/会议全名（原文写法）
- doi: DOI（形如 10.xxxx/…，原文里必须有）
- volume / number / pages / publisher / year

只输出 JSON，不要 markdown 围栏。

<文本>
{text}
</文本>"""


def _norm(s: str) -> str:
    """归一化：去掉所有空白、统一全/半角标点，供子串校验用。"""
    s = str(s or "")
    s = s.replace("—", "-").replace("–", "-").replace("−", "-")
    s = s.replace("“", '"').replace("”", '"').replace("’", "'")
    return re.sub(r"\s+", "", s).lower()


_NUMERIC = re.compile(r"\d+(?:[-–—]\d+)?")


def _numeric_in_text(val: str, src: str) -> bool:
    """纯数字类字段（volume/number/pages/year）必须**整词**命中，不能是长数字的一段。

    为什么单独处理：`"3"` 是 `"10.1145/3767295.3769370"` 的子串、`"12"` 可能落在页码里，
    裸子串校验会把模型瞎猜的卷期号全部放行 —— 这正是"编造"最容易溜进来的口子。
    """
    for m in re.finditer(re.escape(val), src):
        before = src[m.start() - 1] if m.start() else ""
        after = src[m.end()] if m.end() < len(src) else ""
        if not (before.isdigit() or after.isdigit()):
            return True
    return False


def verify_extracted(fields: dict, text: str) -> tuple[dict, dict]:
    """校验：**每个值都必须是原文的子串**，否则丢弃。返回 `(kept, dropped)`。

    `dropped` 里带原因（`not_in_text` / `too_long` / `empty`），便于审计"模型想编什么"。
    纯数字字段（卷/期/页/年）额外要求整词命中，见 `_numeric_in_text`。
    """
    src = _norm(text)
    kept: dict = {}
    dropped: dict = {}
    for k, v in (fields or {}).items():
        if k not in WANT:
            continue
        if v in (None, "", [], {}):
            continue
        s = str(v).strip()
        if not s:
            continue
        if len(s) > 160:
            dropped[k] = {"value": s[:60], "why": "too_long"}
            continue
        n = _norm(s)
        if not n:
            continue
        if _NUMERIC.fullmatch(n.strip()):
            ok = _numeric_in_text(n, src)
        else:
            ok = n in src
        if ok:
            kept[k] = s
        else:
            dropped[k] = {"value": s[:60], "why": "not_in_text"}
    return kept, dropped


def extract_fields(llm, text: str, *, max_tokens: int = 400) -> dict:
    """调模型抽字段并**立即校验**；返回 `{fields, dropped}`（异常时返回空）。

    调用方负责决定是否采用（本函数不写盘、不改 meta）。
    """
    text = str(text or "").strip()
    if not text or llm is None:
        return {"fields": {}, "dropped": {}}
    try:
        data, _res = llm.chat_json(
            "extract_meta",
            [{"role": "user", "content": PROMPT.format(text=text[:6000])}],
            prompt_version="extract_meta.v1", max_tokens=max_tokens, timeout=60)
    except Exception as e:                                        # noqa: BLE001
        return {"fields": {}, "dropped": {}, "error": f"{type(e).__name__}: {str(e)[:80]}"}
    if not isinstance(data, dict):
        return {"fields": {}, "dropped": {}, "error": "非 JSON 对象"}
    kept, dropped = verify_extracted(data, text)
    return {"fields": kept, "dropped": dropped}
