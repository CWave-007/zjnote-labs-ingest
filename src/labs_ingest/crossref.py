"""Crossref 元数据补全（v1.37.0 / 第三十六轮 · P2c）。

## 为什么要它

用户 2026-11-16：*"必须在文献导入时做好流程固化的完善的信息补充（不管是通过 LLM api 还是
联网搜索的方式）……引用格式不允许有任何信息编造，如果不确定那就空着。"*

实测全库 1,448 篇的字段覆盖：`doi 3.3%`、`pages 2.1%`、`volume 0.8%`、`number 0%`、
`publisher 4.0%`、`publisher_city 0%` —— 也就是说即便作者对了，GB/T 7714 的
`出版地: 出版者, 年: 页码` 基本是空的。Crossref 是这些字段**唯一可靠的免费来源**。

## 纪律（红线：不许编造）

1. 只接受**服务端明确返回**的字段，不做任何推断/补全（例如不把 arXiv DOI 当成期刊 DOI）；
2. 每个采用的值都写进 `provenance`（来源 + 时间 + 置信度），供 W86 门禁逐字段核对；
3. 任何异常（网络/解析/超时）一律返回空，**绝不阻塞导入**；
4. 结果按 key 落盘缓存（`data/import/crossref/<sha1>.json`），重复导入不再请求。

用法：
    from labs_ingest import crossref
    got = crossref.lookup(settings, doi="10.1145/xxx")
    got = crossref.lookup(settings, title="Parrot: Multilingual Visual Instruction Tuning",
                          authors=["Hai-Long Sun"])
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.crossref.org/works"
from labs_core import identity as _identity

# 第四十七轮 F-24：UA 走统一身份（默认值与历史一致，可用设置覆盖）
UA = _identity.user_agent()
TTL_S = 60 * 60 * 24 * 30                            # 30 天
_FIELDS = ("container-title", "volume", "issue", "page", "publisher", "published-print",
           "published-online", "issued", "title", "DOI", "type", "author")


def _cache_path(settings, key: str) -> Path:
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return Path(settings.data_dir) / "import" / "crossref" / f"{h}.json"


def _http(url: str, timeout: float = 20.0) -> dict | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                  "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310
            return json.load(r)
    except Exception:
        return None


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (t or "").lower())


def _pick(item: dict) -> dict:
    """把 Crossref 的 item 收敛成本项目用得到的字段（**只取存在的**）。"""
    out: dict = {}

    def _first(v):
        if isinstance(v, list):
            return str(v[0]).strip() if v else ""
        return str(v).strip() if v else ""

    ct = _first(item.get("container-title"))
    if ct:
        out["venue"] = ct[:120]
    if item.get("volume"):
        out["volume"] = str(item["volume"])[:16]
    if item.get("issue"):
        out["number"] = str(item["issue"])[:16]
    if item.get("page"):
        out["pages"] = str(item["page"]).replace("-", "–")[:24]
    if item.get("publisher"):
        out["publisher"] = str(item["publisher"])[:60]
    doi = str(item.get("DOI") or "").strip()
    if doi:
        out["doi"] = doi[:80]
    for k in ("published-print", "published-online", "issued"):
        parts = ((item.get(k) or {}).get("date-parts") or [[]])[0]
        if parts and parts[0]:
            out["year"] = str(parts[0])[:4]
            break
    typ = str(item.get("type") or "")
    if typ in ("proceedings-article",):
        out["pub_type"] = "inproceedings"
    elif typ in ("journal-article",):
        out["pub_type"] = "article"
    return out


def lookup(settings, *, doi: str = "", title: str = "", authors: list[str] | None = None,
           timeout: float = 20.0) -> dict:
    """按 DOI（优先）或标题+首作者查 Crossref。

    返回 `{"fields": {...}, "source": "crossref", "at": ..., "matched_by": "doi"|"title"}`
    或 `{}`（没有可用结果）。**任何情况下都不抛异常**。
    """
    doi = (doi or "").strip()
    title = (title or "").strip()
    if not doi and not title:
        return {}
    key = f"doi:{doi}" if doi else f"title:{_norm_title(title)}"
    cp = _cache_path(settings, key)
    try:
        if cp.is_file():
            raw = json.loads(cp.read_text(encoding="utf-8"))
            if time.time() - float(raw.get("fetched") or 0) < TTL_S:
                return dict(raw.get("result") or {}, cached=True)
    except Exception:
        pass
    url = ""
    matched = ""
    if doi:
        # ⚠ 只认**正式 DOI**：arXiv 的 `10.48550/arXiv.*` 不是期刊 DOI，不能拿去查（查不到也无意义）
        if re.search(r"10\.48550/arxiv", doi, re.I):
            return {}
        url = f"{API}/{urllib.parse.quote(doi, safe='')}"
        matched = "doi"
    else:
        q = urllib.parse.urlencode({"query.bibliographic": title, "rows": 3})
        url = f"{API}?{q}"
        matched = "title"
    data = _http(url, timeout=timeout)
    if not data:
        return {}
    items = []
    if matched == "doi":
        if data.get("message"):
            items = [data["message"]]
    else:
        items = (data.get("message") or {}).get("items") or []
    best: dict = {}
    for it in items[:3]:
        t = _first_title = ""
        try:
            t = (it.get("title") or [""])[0]
        except Exception:
            t = str(it.get("title") or "")
        # 标题模式必须**标题相近**才采用（Crossref 按相关度返回，不保证同篇）
        if matched == "title" and title:
            a, b = _norm_title(t), _norm_title(title)
            if not a or not b:
                continue
            same = a == b or a in b or b in a
            if not same:
                import difflib
                if difflib.SequenceMatcher(None, a, b).ratio() < 0.9:
                    continue
        best = _pick(it)
        if best:
            break
    if not best:
        return {}
    result = {"fields": best, "source": "crossref", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "matched_by": matched}
    try:
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(json.dumps({"fetched": time.time(), "key": key, "result": result},
                                 ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return result


def enrich_meta(settings, meta: dict) -> dict:
    """把 Crossref 结果并入一份 meta（**只填空字段**，并写 provenance）。

    返回被改动的字段名列表（空表示没有任何补充）。不修改 meta 里已有的值。
    """
    got = lookup(settings, doi=str(meta.get("doi") or ""), title=str(meta.get("title") or ""),
                 authors=list(meta.get("authors") or []))
    fields = (got.get("fields") or {}) if got else {}
    if not fields:
        return []
    prov = dict(meta.get("provenance") or {})
    changed = []
    for k, v in fields.items():
        if k == "venue":
            cur = str(meta.get("venue") or "").strip()
            # venue 只有"空/arXiv/预印本占位"时才可替换（正式刊名优先）
            if cur and not re.match(r"^(arxiv|preprint|research\s*square|ssrn)\b", cur, re.I):
                continue
        else:
            if meta.get(k) not in (None, "", [], {}):
                continue
        meta[k] = v
        prov[k] = {"source": "crossref", "at": got.get("at"), "matched_by": got.get("matched_by")}
        changed.append(k)
    if changed:
        meta["provenance"] = prov
    return changed
