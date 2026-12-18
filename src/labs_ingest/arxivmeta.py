"""arXiv 元数据解析（纯函数、零第三方依赖）。

第四十七轮 D1：从 `ingest/import_.py` 抽出来。原因：`bibverify.py` 需要 `parse_arxiv_api`，
而 `import_.py` 又需要 `bibverify` —— 两者互相 import（惰性导入也照旧是循环）。
把这两个纯解析函数挪到独立模块后：
  · 循环依赖消失 → `labs-bibverify` 可以单独成仓（第 9 个子仓）；
  · 解析逻辑有明确的归属，`import_`/`bibverify` 都只是调用方；
  · 行为零变化（函数体逐字搬移，见 tests/test_round47_fixes.py 的等价断言）。
"""
from __future__ import annotations

import re


def _year_of(text: str) -> int | None:
    m = re.search(r"(19|20)\d{2}", text or "")
    return int(m.group(0)) if m else None


def parse_arxiv_api(xml: str) -> dict:
    """从 arXiv API 的 Atom XML 取**第一条 entry** 的元数据（离线可测）。"""
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        root = ET.fromstring(xml)
    except Exception:
        return {}
    entry = root.find("a:entry", ns)
    if entry is None:
        return {}
    title = " ".join((entry.findtext("a:title", "", ns) or "").split())
    abstract = " ".join((entry.findtext("a:summary", "", ns) or "").split())
    authors = [" ".join((a.findtext("a:name", "", ns) or "").split())
               for a in entry.findall("a:author", ns)]
    published = entry.findtext("a:published", "", ns) or ""
    if not title:
        return {}
    return {"title": title, "abstract": abstract,
            "authors": [a for a in authors if a],
            "year": _year_of(published)}


def parse_arxiv_abs_html(html: str) -> dict:
    """从 abs 页的 `citation_*` meta 标签取元数据（离线可测）。

    arXiv 的 abs 页是**单篇**页面，所以直接取第一个 `citation_title`；
    `citation_author` 会出现多次（每位作者一条），顺序即作者顺序。
    """
    import html as _html

    def one(name: str) -> str:
        m = re.search(r'<meta\s+name="%s"\s+content="([^"]*)"' % name, html or "", re.I)
        return _html.unescape(m.group(1)).strip() if m else ""

    def many(name: str) -> list[str]:
        return [_html.unescape(v).strip() for v in re.findall(
            r'<meta\s+name="%s"\s+content="([^"]*)"' % name, html or "", re.I) if v.strip()]

    title = re.sub(r"\s+", " ", one("citation_title"))
    if not title:
        return {}
    authors = [re.sub(r"\s+", " ", a) for a in many("citation_author")]
    # arXiv 给的是 "Sun, Hai-Long" 这种姓前名后；统一成 "Hai-Long Sun"（与库内口径一致）
    norm: list[str] = []
    for a in authors:
        if "," in a:
            last, _, first = a.partition(",")
            a = f"{first.strip()} {last.strip()}".strip()
        norm.append(a)
    return {"title": title,
            "abstract": re.sub(r"\s+", " ", one("citation_abstract")),
            "authors": norm,
            "year": _year_of(one("citation_date"))}
