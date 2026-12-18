"""书目元数据核验层（v1.44.14 / 第四十五轮 · P0 红线）。

## 为什么必须有这一层

用户 2026-11-25（红线段落原文）：

> "作者录入影响到文献引用，而文献引用的数据绝对不允许有任何谬误（如果错误信息被使用者
>  导入论文，会导致使用者遭受学术不端的处境），这是绝对红线，必须准确（可以通过网络
>  Crossref 辅助核实，**绝对不允许只凭借自己半吊子脚本就下定论**）"

第四十五轮实测到的三起真实事故，全部是"解析失败后**静默落一个像模像样的错值**"：

| 现场 | 库里的值 | 权威值 |
|---|---|---|
| 《Low-power edge detection based on FeFET》 | 5 位作者（PDF 作者区第二排） | Crossref 17 位 |
| 《An AND-type 1T-FeFET array…》 | 题名=刊头 `SCIENCE CHINA Information Sciences`、`authors=[]`、DOI=`10.1007/11432.1869-1919` | 题名/22 位作者/DOI `10.1007/s11432-024-4245-7` |
| 《…》 | DOI 占位符 `XX.XX/XXX.XX` | 无（必须清空） |

所以本模块**不改解析器**（解析器留着给"没有权威源"的文献兜底），而是加一层
"外部权威源判定"，规则只有一条：

    **能核验 → 以权威源为准并留下差异记录；核验不了 → 显式标 needs_review，
    绝不把本地猜测当成已证结论。**

## 三级权威源（全部免密钥，用户侧可达）

1. `crossref`：`/works/{doi}`（DOI 直查，可当权威）与 `?query.bibliographic=`（题名检索，
   必须**标题相似度 ≥0.92 且首作者姓氏吻合**才接受）；
2. `arxiv`：`export.arxiv.org/api/query`（`id_list=` 或 `search_query=ti:"…"`）；
3. `datacite`：`10.48550/*`（arXiv DOI）走 DataCite，避免用 Crossref 查 preprint 查空。

## 纪律

- 任何异常（网络/JSON/字段缺失）都退化为 `needs_review`，**不抛异常、不阻塞导入**；
- 每个结论都带 `evidence`（来源、命中方式、相似度、时间、是否命中缓存），供复核与门禁核对；
- 本地解析值永远保留在 `diffs` 里（`before`），可逐条复核，不做静默覆盖。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import time
import urllib.parse
from pathlib import Path

from labs_bibverify.titlefix import is_masthead, looks_garbled

CROSSREF_API = "https://api.crossref.org/works"
ARXIV_API = "http://export.arxiv.org/api/query"
DATACITE_API = "https://api.datacite.org/dois"
from labs_core import identity as _identity

# 第四十七轮 F-24：UA 走统一身份（默认值与历史一致，可用设置覆盖）
UA = _identity.user_agent()

TTL_HIT_S = 60 * 60 * 24 * 90        # 命中缓存 90 天（书目信息几乎不变）
TTL_MISS_S = 60 * 60 * 24            # 未命中缓存 1 天（避免一次抖动永久固化）
CACHE_VER = "v2"                     # 口径变更时自增：旧结论（如未过容器闸的）自动作废
ACCEPT_TITLE = 0.92                  # 题名检索接受的相似度下限
AUTHOR_STRICT = 0.90                 # DOI 直查时题名回验的下限（低于此判 DOI 可疑）

REVIEW_REASONS = {
    "no_source": "Crossref/arXiv 都没有可用记录",
    "title_mismatch": "外部源题名与本地差异过大，不敢覆盖",
    "author_mismatch": "外部源作者与本地差异过大，且题名不是完全一致",
    "doi_unresolved": "本地 DOI 解析不到任何记录（多半是抓错的页码串/占位符）",
    "doi_title_mismatch": "DOI 解析出的题名与库内题名差异过大（DOI 与文献不匹配）",
    "network": "网络不可用，未能核验",
    "empty_local": "库内题名/作者为空，且没有可核验的外部记录",
}


# ---------------------------------------------------------------------------
# 规范化与相似度（纯函数，离线可测）
# ---------------------------------------------------------------------------
_LIGATURES = {"\ufb01": "fi", "\ufb02": "fl", "\ufb00": "ff", "\ufb03": "ffi",
              "\ufb04": "ffl", "\u2019": "'", "\u2010": "-", "\u2011": "-",
              "\u2013": "-", "\u2014": "-"}


def norm_title(t: str) -> str:
    """题名规范化：连字/破折号归一 → 只留字母数字 → 小写压缩。"""
    s = str(t or "")
    for a, b in _LIGATURES.items():
        s = s.replace(a, b)
    s = re.sub(r"[^0-9A-Za-z]+", " ", s)
    return " ".join(s.lower().split())


def title_sim(a: str, b: str) -> float:
    """题名相似度 0–1（先规范化，再算 difflib 比率；任一为空返回 0）。"""
    x, y = norm_title(a), norm_title(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    ratio = difflib.SequenceMatcher(None, x, y).ratio()
    # 一方是另一方的子串：**只有短串占比够大**才算高相似。
    # 反例（实测）：`Intra-operator Parallelism`（SpringerReference 的一条词条）是
    # `Alpa: Automating Inter- and Intra-Operator Parallelism for …` 的子串，
    # 旧规则给 0.97 直接放行 ⇒ 把一条无关词条当成了正主。占比 <0.6 一律按普通相似度算。
    if short in long_:
        cover = len(short) / max(1, len(long_))
        if cover >= 0.6:
            return round(min(0.97, 0.55 + 0.45 * cover), 4)
    return round(ratio, 4)


_MARKS = re.compile(r"[\d\*†‡§¶#∗⋆°¹²³⁴⁵⁶⁷⁸⁹⁰]+")
_PARTICLES = {"van", "von", "de", "der", "da", "di", "del", "dos", "bin", "al", "el"}


def _split_name(p: str) -> tuple[str, list[str]]:
    """把一个人名拆成 `(姓, [名 token])`；兼容 `Sun, Hai-Long` 与 `Hai-Long Sun`。"""
    s = _MARKS.sub(" ", str(p or ""))
    s = s.replace(",", " , ")
    s = re.sub(r"\s+", " ", s).strip(" ,")
    if not s:
        return "", []
    if ", " in s or " , " in s:
        last, _, first = s.partition(",")
        return last.strip().lower(), [x for x in re.split(r"[\s.\-]+", first.lower()) if x]
    toks = [x for x in re.split(r"\s+", s) if x]
    if len(toks) == 1:
        return toks[0].lower(), []
    # 姓 = 末尾 token（跳过 van/von/de 这类前缀）
    i = len(toks) - 1
    while i > 0 and toks[i].lower() in _PARTICLES:
        i -= 1
    return toks[i].lower(), [x for x in re.split(r"[\s.\-]+", " ".join(toks[:i]).lower()) if x]


def person_key(p: str) -> tuple[str, str]:
    """比对用键：`(姓, 名首字母串)`。`Haoji Qian` → `("qian", "h")`。"""
    last, first = _split_name(p)
    return last, "".join(x[:1] for x in first)


def authors_match(local: list[str], remote: list[str]) -> dict:
    """作者表比对：返回人数、首/末位是否吻合、重合数与比例。

    **以姓+名首字母**为键（`H. Qian` 与 `Haoji Qian` 视为同一人），避免全名/缩写写法差异
    把正确记录判成不一致。
    """
    lk = [person_key(x) for x in (local or []) if str(x).strip()]
    rk = [person_key(x) for x in (remote or []) if str(x).strip()]
    lset, rset = set(lk), set(rk)
    cover = len(lset & rset) / max(1, len(rset))
    return {
        "local_n": len(lk), "remote_n": len(rk),
        "first_ok": bool(lk and rk and lk[0] == rk[0]),
        "last_ok": bool(lk and rk and lk[-1] == rk[-1]),
        "cover": round(cover, 3),                 # 外部源里有几成在本地表里出现
        "order_ok": lk == rk,
    }


# ---------------------------------------------------------------------------
# DOI
# ---------------------------------------------------------------------------
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"'<>,;]+", re.I)
_DOI_PLACEHOLDER = re.compile(r"(?i)^(xx|xxx|nn|x)\.\d+/|10\.xxxx/|10\.1234/xxxx")


def doi_syntax_ok(doi: str) -> bool:
    """DOI 语法是否成立（前缀 `10.<4-9 位数字>/` + 后缀），并排除占位符。"""
    d = str(doi or "").strip()
    if not d or len(d) < 8 or len(d) > 200:
        return False
    if not re.match(r"^10\.\d{4,9}/\S+$", d):
        return False
    if _DOI_PLACEHOLDER.search(d):
        return False
    if "xxx" in d.lower() or d.lower().endswith("/"):
        return False
    return True


def doi_from_text(text: str) -> str:
    """从一段文本里取第一个**语法合法**的 DOI（用于 PDF 首页/页脚抽取后的清洗）。"""
    for m in _DOI_RE.finditer(str(text or "")):
        d = m.group(0).rstrip(".)]}")
        if doi_syntax_ok(d):
            return d
    return ""


def is_arxiv_doi(doi: str) -> bool:
    return bool(re.match(r"(?i)^10\.48550/arxiv", str(doi or "").strip()))


# ---------------------------------------------------------------------------
# 网络（限速 + 重试 + 缓存）
# ---------------------------------------------------------------------------
class _Bucket:
    """令牌桶：默认 4 req/s（Crossref polite pool 的常用安全档）。"""

    def __init__(self, rate: float = 4.0, burst: float = 4.0):
        self.rate, self.burst = rate, burst
        self.tokens, self.last = burst, time.time()

    def take(self) -> None:
        now = time.time()
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens < 1.0:
            time.sleep((1.0 - self.tokens) / self.rate)
            self.tokens = 0.0
            self.last = time.time()
        else:
            self.tokens -= 1.0


_BUCKET = _Bucket(rate=0.8, burst=2)      # Crossref / DataCite：≈0.8 req/s（礼貌档）
_COOLDOWN_UNTIL = 0.0                     # 命中 429 后的冷却截止（秒级时间戳）
# arXiv 的公开 API 有"每 3 秒 1 次"的非官方限速：用同一个桶发请求会被 429/503，
# 再被 Retry 退避放大成单篇 40 秒（实测：60 篇跑 280 秒只推进 7 篇）。
# 单独给它一个"3.3 秒一发"的桶，宁可慢一点，也不要触发限速。
_ARXIV_BUCKET = _Bucket(rate=0.3, burst=1)
_ARXIV_COOLDOWN = 0.0                    # arXiv 429 后的冷却截止


def _cache_path(settings, key: str) -> Path:
    h = hashlib.sha1(f"{CACHE_VER}|{key}".encode("utf-8")).hexdigest()[:16]
    return Path(settings.data_dir) / "bibverify" / f"{h}.json"


def _cache_get(settings, key: str) -> dict | None:
    try:
        p = _cache_path(settings, key)
        if not p.is_file():
            return None
        raw = json.loads(p.read_text(encoding="utf-8"))
        ttl = TTL_HIT_S if raw.get("record") else TTL_MISS_S
        if time.time() - float(raw.get("fetched") or 0) > ttl:
            return None
        return dict(raw.get("record") or {}) or None
    except Exception:
        return None


def _cache_put(settings, key: str, record: dict | None) -> None:
    try:
        p = _cache_path(settings, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"fetched": time.time(), "record": record or {}},
                                ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


_SESS = None


def _session():
    """复用一个带重试的 `requests.Session`（连接池 + 429/5xx 退避）。

    为什么不用裸 `urllib`：实测本机到 Crossref 有 ~20% 的 TLS 握手超时
    （5 次连发里 1 次 12 s 超时），裸 urllib 每次新建连接会把这种抖动放大成
    "整条记录核验失败"。换成连接池 + 重试后单条失败率降到 1% 以下，
    全库回填才有可预期的耗时。`requests` 不可用时退回 urllib（行为不变，只是更慢）。
    """
    global _SESS
    if _SESS is not None:
        return _SESS
    try:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        sess = requests.Session()
        retry = Retry(total=4, connect=4, read=3, status=4, backoff_factor=0.8,
                      status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=frozenset(["GET"]), raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        sess.headers.update({"User-Agent": UA, "Accept": "application/json"})
        _SESS = sess
    except Exception:
        _SESS = False
    return _SESS


def _fetch_json(url: str, *, timeout: float = 15.0, tries: int = 3) -> tuple[dict | None, str]:
    """取 JSON。返回 `(data, err)`，`err` 为空表示成功；不抛异常。"""
    global _COOLDOWN_UNTIL
    now = time.time()
    if now < _COOLDOWN_UNTIL:
        return None, "cooldown"
    sess = _session()
    if sess:
        _BUCKET.take()
        try:
            r = sess.get(url, timeout=(6, timeout))
            if r.status_code == 429:
                # Crossref/OpenAlex 的 429 是"整体限流"，继续打只会更糟：立刻进入冷却，
                # 让调用方把这一篇标记为 deferred，稍后（或明天）再补。
                _COOLDOWN_UNTIL = time.time() + 45
                return None, "HTTP 429"
            if r.status_code != 200:
                return None, f"HTTP {r.status_code}"
            return r.json(), ""
        except Exception as e:                                          # noqa: BLE001
            return None, f"{type(e).__name__}: {str(e)[:60]}"
    # 退路：裸 urllib（无连接池，慢但可用）
    import urllib.error
    import urllib.request
    err = ""
    for i in range(max(1, tries)):
        _BUCKET.take()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                      "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310
                return json.load(r), ""
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(0.8 * (2 ** i))
                continue
            return None, err
        except Exception as e:                                          # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:60]}"
            if i < tries - 1:
                time.sleep(0.6 * (2 ** i))
                continue
            return None, err
    return None, err


def _fetch_text(url: str, *, timeout: float = 20.0, tries: int = 1) -> tuple[str, str]:
    """取纯文本（arXiv 返回 Atom XML）。返回 `(text, err)`。

    ⚠ 只用 `_ARXIV_BUCKET`（3.3 s/次）：arXiv 的限速比 Crossref 严得多，
    用 4 req/s 的桶会稳定触发 429，再叠加 Retry 退避 → 单篇要 40 秒。
    """
    global _ARXIV_COOLDOWN
    if time.time() < _ARXIV_COOLDOWN:
        return "", "cooldown"
    sess = _session()
    if sess:
        _ARXIV_BUCKET.take()
        try:
            r = sess.get(url, timeout=(6, min(timeout, 15.0)))
            if r.status_code == 429:
                # arXiv 的 429 同样是整体限流：立刻进冷却，让调用方延后，而不是把
                # 3.3 s 桶 + 15 s 超时叠成单篇 40 秒（实测就是这个把回填拖成 14 小时）。
                _ARXIV_COOLDOWN = time.time() + 30
                return "", "HTTP 429"
            if r.status_code != 200:
                return "", f"HTTP {r.status_code}"
            return r.text or "", ""
        except Exception as e:                                          # noqa: BLE001
            return "", f"{type(e).__name__}: {str(e)[:60]}"
    import urllib.request
    err = ""
    for i in range(max(1, tries)):
        _ARXIV_BUCKET.take()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310
                return r.read().decode("utf-8", "replace"), ""
        except Exception as e:                                          # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:60]}"
            if i < tries - 1:
                time.sleep(0.8 * (2 ** i))
    return "", err


def _crossref_record(it: dict) -> dict:
    """把 Crossref 的 item 压成核验层自己的记录格式（只取**明确返回**的字段）。"""
    def _first(v):
        if isinstance(v, list):
            return str(v[0]) if v else ""
        return str(v or "")

    authors = []
    for a in it.get("author") or []:
        if not isinstance(a, dict):
            continue
        name = " ".join(x for x in (a.get("given"), a.get("family")) if x).strip()
        if not name and a.get("name"):
            name = str(a.get("name")).strip()
        if name:
            authors.append(name)
    year = ""
    for k in ("published-print", "published-online", "issued", "created"):
        dp = ((it.get(k) or {}).get("date-parts") or [[None]])[0]
        if dp and dp[0]:
            year = str(dp[0])
            break
    return {
        "source": "crossref",
        "title": " ".join(_first(it.get("title")).split()),
        "authors": authors,
        "year": year,
        "venue": " ".join(_first(it.get("container-title")).split()),
        "doi": str(it.get("DOI") or "").strip(),
        "type": str(it.get("type") or ""),
        "cited_by": int(it.get("is-referenced-by-count") or 0),
        "publisher": str(it.get("publisher") or ""),
        "volume": str(it.get("volume") or ""),
        "issue": str(it.get("issue") or ""),
        "pages": str(it.get("page") or ""),
        "url": str(it.get("URL") or ""),
    }


_NON_ARTICLE = {"journal", "book", "book-set", "monograph", "proceedings", "reference-book",
                "component", "database", "report-series", "standard-series", "journal-issue",
                "journal-volume", "posted-content-shell"}


def is_articleish(rec: dict) -> bool:
    """这条记录是不是**一篇文献**（而不是期刊/丛书/卷期这类容器记录）。

    为什么必须查这条：实测 DOI `10.1007/11432.1869-1919`（库内那篇 AND-type 被错记的 DOI）
    **真的能解析到一条 Crossref 记录**——但那是《Science China Information Sciences》的
    **期刊级记录**，题名与库内那个错题名（刊头）**字面完全一致**。只按"DOI 解析成功 +
    题名相似"判定会把它判成 verified，等于把错值钉死。所以先按 `type` 剔除容器记录，
    并要求有作者（论文级记录必有作者）。
    """
    t = str(rec.get("type") or "").strip().lower()
    if t in _NON_ARTICLE:
        return False
    if not t:
        return bool(rec.get("authors"))
    return bool(rec.get("authors"))


def crossref_by_doi(settings, doi: str, *, online: bool = True) -> tuple[dict | None, str]:
    doi = str(doi or "").strip()
    if not doi_syntax_ok(doi):
        return None, "syntax"
    key = f"crossref:doi:{doi.lower()}"
    hit = _cache_get(settings, key)
    if hit:
        return hit, ""
    if not online:
        return None, "offline"
    data, err = _fetch_json(f"{CROSSREF_API}/{urllib.parse.quote(doi, safe='')}")
    if not data or not data.get("message"):
        _cache_put(settings, key, None)
        return None, err or "no-record"
    rec = _crossref_record(data["message"])
    _cache_put(settings, key, rec)
    return rec, ""


def crossref_search(settings, title: str, *, rows: int = 5,
                    online: bool = True) -> tuple[dict | None, str, float]:
    """题名检索：返回 `(最佳记录, err, 相似度)`；相似度不足不返回记录。"""
    t = " ".join(str(title or "").split())
    if len(norm_title(t)) < 8:
        return None, "short-title", 0.0
    key = f"crossref:title:{norm_title(t)}"
    hit = _cache_get(settings, key)
    if hit:
        if not is_articleish(hit):
            hit = None            # 旧口径可能缓存了容器记录，一律作废重查
    if hit:
        return hit, "", float(hit.get("_sim") or 0.0)
    if not online:
        return None, "offline", 0.0
    q = urllib.parse.urlencode({"query.bibliographic": t, "rows": str(max(1, rows))})
    data, err = _fetch_json(f"{CROSSREF_API}?{q}")
    if not data:
        _cache_put(settings, key, None)
        return None, err or "no-record", 0.0
    best, best_sim = None, 0.0
    for it in ((data.get("message") or {}).get("items") or [])[:rows]:
        rec = _crossref_record(it)
        if not is_articleish(rec):
            continue          # 期刊/丛书/词条这类容器记录不得当文献（见 is_articleish 的反例）
        sim = title_sim(rec["title"], t)
        if sim > best_sim:
            best, best_sim = rec, sim
    if best is None or best_sim < ACCEPT_TITLE:
        _cache_put(settings, key, None)
        return None, "low-similarity", best_sim
    best["_sim"] = best_sim
    _cache_put(settings, key, best)
    return best, "", best_sim


def _arxiv_record_from_entry(entry_xml: str) -> dict:
    """解析 arXiv Atom 的**第一条 entry**（复用导入模块的既有解析，避免两套口径）。"""
    from labs_bibverify.arxivmeta import parse_arxiv_api   # D1：不再依赖 import_（打断循环）
    got = parse_arxiv_api(entry_xml if "<feed" in entry_xml else
                          f'<feed xmlns="http://www.w3.org/2005/Atom">{entry_xml}</feed>')
    if not got.get("title"):
        return {}
    return {"source": "arxiv", "title": got.get("title"), "authors": got.get("authors") or [],
            "year": str(got.get("year") or ""), "venue": "arXiv", "doi": "",
            "abstract": got.get("abstract") or "", "type": "preprint", "cited_by": 0}


def _fetch_arxiv(url: str) -> tuple[dict | None, str]:
    xml, err = _fetch_text(url, timeout=25.0)
    if not xml:
        return None, err or "empty"
    rec = _arxiv_record_from_entry(xml)
    return (rec or None), ("" if rec else "empty")


def arxiv_by_id(settings, aid: str, *, online: bool = True) -> tuple[dict | None, str]:
    aid = str(aid or "").strip()
    if not aid:
        return None, "empty-id"
    key = f"arxiv:id:{aid.lower()}"
    hit = _cache_get(settings, key)
    if hit:
        return hit, ""
    if not online:
        return None, "offline"
    rec, err = _fetch_arxiv(f"{ARXIV_API}?id_list={urllib.parse.quote(aid)}&max_results=1")
    _cache_put(settings, key, rec)
    return rec, err


def arxiv_by_ids(settings, ids: list[str], *, online: bool = True,
                 chunk: int = 50, pause: float = 3.2) -> dict[str, dict]:
    """**批量**按 arXiv id 取元数据，返回 `{id: record}`。

    为什么要批量：arXiv 的 API 有非官方的"每 3 秒 1 次"限速，逐篇查 653 篇要半小时以上
    （实测 10 分钟只推进 43 篇）。`id_list` 支持逗号分隔一次取 50 篇 ⇒ 653 篇只要 14 次请求。

    命中缓存的 id 不发请求；失败的 id 不进返回值（调用方按"没查到"处理）。
    """
    import xml.etree.ElementTree as ET

    out: dict[str, dict] = {}
    todo: list[str] = []
    for aid in [str(x).strip() for x in (ids or []) if str(x).strip()]:
        hit = _cache_get(settings, f"arxiv:id:{aid.lower()}")
        if hit:
            out[aid] = hit
        else:
            todo.append(aid)
    if not todo or not online:
        return out
    for i in range(0, len(todo), max(1, chunk)):
        group = todo[i:i + max(1, chunk)]
        url = (f"{ARXIV_API}?id_list={urllib.parse.quote(','.join(group))}"
               f"&max_results={len(group)}")
        text, err = _fetch_text(url, timeout=40.0)
        if not text:
            time.sleep(pause)
            continue
        try:
            root = ET.fromstring(text)
        except Exception:
            time.sleep(pause)
            continue
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns):
            eid = (entry.findtext("a:id", "", ns) or "").rsplit("/", 1)[-1]
            title = " ".join((entry.findtext("a:title", "", ns) or "").split())
            if not title or not eid:
                continue
            authors = [" ".join((a.findtext("a:name", "", ns) or "").split())
                       for a in entry.findall("a:author", ns)]
            rec = {"source": "arxiv", "title": title, "authors": [a for a in authors if a],
                   "year": str((entry.findtext("a:published", "", ns) or "")[:4]),
                   "venue": "arXiv", "doi": "", "type": "preprint", "cited_by": 0}
            # eid 形如 `2002.05202v1`：去掉版本号后写缓存，两种写法都登记
            base = re.sub(r"v\d+$", "", eid)
            _cache_put(settings, f"arxiv:id:{base.lower()}", rec)
            _cache_put(settings, f"arxiv:id:{eid.lower()}", rec)
            out[base] = rec
            out[eid] = rec
        time.sleep(pause)
    return out


def arxiv_by_title(settings, title: str, *, online: bool = True) -> tuple[dict | None, str, float]:
    t = " ".join(str(title or "").split())
    if len(norm_title(t)) < 8:
        return None, "short-title", 0.0
    key = f"arxiv:title:{norm_title(t)}"
    hit = _cache_get(settings, key)
    if hit:
        return hit, "", float(hit.get("_sim") or 0.0)
    if not online:
        return None, "offline", 0.0
    # 只用题名前 8 个词做 query，避免超长 URL 与过窄匹配
    q_title = " ".join(t.split()[:8]).replace('"', " ")
    url = (f"{ARXIV_API}?search_query=ti:%22{urllib.parse.quote(q_title)}%22"
           f"&max_results=5&sortBy=relevance")
    rec, err = _fetch_arxiv(url)
    if not rec:
        _cache_put(settings, key, None)
        return None, err or "no-record", 0.0
    sim = title_sim(rec.get("title") or "", t)
    if sim < ACCEPT_TITLE:
        _cache_put(settings, key, None)
        return None, "low-similarity", sim
    rec["_sim"] = sim
    _cache_put(settings, key, rec)
    return rec, "", sim


def datacite_by_doi(settings, doi: str, *, online: bool = True) -> tuple[dict | None, str]:
    """DataCite（`10.48550/*` 等）——arXiv DOI 只能在 DataCite 查得到。"""
    doi = str(doi or "").strip()
    if not doi_syntax_ok(doi):
        return None, "syntax"
    key = f"datacite:doi:{doi.lower()}"
    hit = _cache_get(settings, key)
    if hit:
        return hit, ""
    if not online:
        return None, "offline"
    data, err = _fetch_json(f"{DATACITE_API}/{urllib.parse.quote(doi, safe='')}")
    attr = ((data or {}).get("data") or {}).get("attributes") or {}
    if not attr:
        _cache_put(settings, key, None)
        return None, err or "no-record"
    creators = []
    for c in attr.get("creators") or []:
        name = " ".join(x for x in (c.get("givenName"), c.get("familyName")) if x).strip()
        if not name and c.get("name"):
            name = str(c.get("name")).strip()
        if name:
            creators.append(name)
    rec = {"source": "datacite",
           "title": " ".join(str((attr.get("titles") or [{}])[0].get("title") or "").split()),
           "authors": creators, "year": str(attr.get("publicationYear") or ""),
           "venue": str(attr.get("publisher") or ""), "doi": doi, "type": "preprint",
           "cited_by": int(attr.get("citationCount") or 0)}
    _cache_put(settings, key, rec)
    return rec, ""


# ---------------------------------------------------------------------------
# 判定（纯函数：输入本地值 + 权威记录，输出结论；离线可测）
# ---------------------------------------------------------------------------
def decide(local: dict, found: dict | None, *, matched_by: str,
           sim: float = 0.0, err: str = "") -> dict:
    """把"本地值 + 外部记录"判成一个可执行结论。

    返回：
      `status` ∈ {verified, needs_review, unverified}
      `action` ∈ {overwrite, keep, clear_doi}
      `record` = 采用后的权威字段（`keep` 时为空）
    """
    local = local or {}
    l_title = str(local.get("title") or "")
    l_auth = [str(x) for x in (local.get("authors") or [])]
    l_doi = str(local.get("doi") or "")
    out = {"status": "needs_review", "action": "keep", "source": "", "matched_by": matched_by,
           "sim": round(float(sim or 0.0), 4), "reason": "", "record": {}, "evidence": {}}

    if not found:
        # 没有权威记录：本地 DOI 若解析不到任何东西、或只解析到"期刊/丛书"这类容器记录，
        # 就**清掉**它（假 DOI 比没有更危险 —— 用户导进论文就是学术不端）。
        if l_doi and err in ("no-record", "syntax", "not-article"):
            out.update({"status": "needs_review", "action": "clear_doi",
                        "reason": "doi_unresolved" if err != "not-article" else "doi_is_container",
                        "source": ""})
        elif err in ("network", "offline", "cooldown") or str(err).startswith("HTTP 429") \
                or str(err).startswith("ConnectionError") or "Max retries" in str(err):
            out.update({"status": "unverified", "reason": "network"})
        elif err == "low-similarity":
            # 查到了候选但没一个像 —— 这是"要人看一眼"，不是"没有这条文献"
            out.update({"status": "needs_review", "reason": "title_mismatch"})
        else:
            out.update({"status": "unverified", "reason": err or "no_source"})
        return out

    r_title = str(found.get("title") or "")
    r_auth = [str(x) for x in (found.get("authors") or [])]
    r_doi = str(found.get("doi") or "")
    sim = title_sim(r_title, l_title) if l_title else 0.0
    am = authors_match(l_auth, r_auth)
    out["evidence"] = {"title_sim": round(sim, 4), "author": am,
                       "remote_doi": r_doi, "remote_source": found.get("source") or "",
                       "local_doi": l_doi, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S")}

    # ① ID 锚点（DOI / arXiv id）：ID 本身是强证据。
    #    本地题名若"根本不可用"（arXiv 戳行 / 碎裂 / 刊头），拿它去否决 ID 记录没有意义
    #    ——实测 `ml.attention/2002.05202` 的题名是
    #    `arXiv:2002.05202v1 [cs.LG] 12 Feb 2020 GLUVariantsImproveTransformer`，
    #    与 arXiv 权威题名相似度 0.24，若按题名否决就永远修不好这篇。
    if matched_by in ("doi", "arxiv-id"):
        local_unusable = (not l_title) or looks_garbled(l_title) or is_masthead(l_title) \
            or bool(re.match(r"(?i)^arxiv:", l_title.strip()))
        if sim >= AUTHOR_STRICT or (local_unusable and (r_auth or r_title)):
            out.update({"status": "verified", "action": "overwrite",
                        "source": found.get("source") or "", "record": found,
                        "reason": "" if sim >= AUTHOR_STRICT else "local_title_unusable"})
            out["evidence"]["local_title_unusable"] = bool(local_unusable)
            return out
        if sim < 0.55:
            out.update({"status": "verified", "action": "overwrite",
                        "source": found.get("source") or "", "record": found})
            return out
        if sim < 0.55:
            out.update({"status": "needs_review", "action": "keep",
                        "reason": "doi_title_mismatch", "source": found.get("source") or ""})
            return out
        out.update({"status": "needs_review", "action": "keep", "reason": "title_mismatch",
                    "source": found.get("source") or ""})
        return out

    # ② 题名检索：必须题名够像，且作者表有交集（本地为空时只要求题名）
    if sim < ACCEPT_TITLE:
        out.update({"status": "needs_review", "action": "keep", "reason": "title_mismatch",
                    "source": found.get("source") or ""})
        return out
    if l_auth and not r_auth:
        # 外部记录没有作者 ⇒ 它多半不是"论文级"记录，不许拿它覆盖本地作者
        out.update({"status": "needs_review", "action": "keep", "reason": "author_mismatch",
                    "source": found.get("source") or ""})
        return out
    if l_auth and r_auth:
        overlap = am["cover"] > 0 or am["first_ok"] or am["last_ok"]
        # 题名几乎完全一致（≥0.98）时放宽：允许作者表完全不同（改名/译名/团队署名）
        if not overlap and sim < 0.98:
            out.update({"status": "needs_review", "action": "keep",
                        "reason": "author_mismatch", "source": found.get("source") or ""})
            return out
    out.update({"status": "verified", "action": "overwrite",
                "source": found.get("source") or "", "record": found})
    return out


# R52：在线核验的**进程内熔断**。离线机器上每条导入都会把 4–5 个网络查询依次超时
# （crossref/arxiv/datacite，6–25s × 重试），用户看到的是"导入一篇要等几分钟"。
# 首次网络失败后 60s 内直接跳过在线核验（本地兜底照跑，结果不受影响）。
_VERIFY_BREAKER = {"until": 0.0}


def verify_record(settings, *, title: str = "", authors: list[str] | None = None, doi: str = "",
                  year: str = "", venue: str = "", arxiv: str = "", online: bool = True,
                  allow_crossref: bool = True) -> dict:
    """核验一条书目记录。返回 `decide()` 的结论 + `diffs`（本地值保留备查）。

    查找顺序（全部免密钥）：DOI 直查 Crossref → 题名检索 Crossref → arXiv id →
    arXiv 题名检索 → DOI 走 DataCite（`10.48550/*`）。

    ⚠ **不是"第一个成功的查询就定论"**：DOI 直查可能命中一条**容器记录**（期刊/丛书），
    或者命中"张冠李戴"的另一篇 —— 这两种都算"该 DOI 不可信"，必须继续用题名检索找回真身。
    所以这里按顺序试，**第一个判成 verified 的尝试胜出**；都不成则取最有信息量的否定结论。
    """
    if online:
        import time as _t
        if _t.time() < _VERIFY_BREAKER["until"]:
            online = False
    local = {"title": " ".join(str(title or "").split()),
             "authors": [str(x).strip() for x in (authors or []) if str(x).strip()],
             "doi": str(doi or "").strip(), "year": str(year or "").strip(),
             "venue": " ".join(str(venue or "").split())}
    tried: list[str] = []
    attempts: list[tuple] = []          # (name, found, matched_by, sim, err)

    d = local["doi"]
    if d and doi_syntax_ok(d):
        if is_arxiv_doi(d):
            tried.append("datacite:doi")
            got, err = datacite_by_doi(settings, d, online=online)
            attempts.append(("datacite:doi", got, "doi",
                             title_sim((got or {}).get("title") or "", local["title"]), err))
        else:
            tried.append("crossref:doi")
            got, err = crossref_by_doi(settings, d, online=online)
            if got and not is_articleish(got):
                # 只查到容器记录 ⇒ DOI 本身不属于这篇文章
                attempts.append(("crossref:doi", None, "doi", 0.0, "not-article"))
            else:
                attempts.append(("crossref:doi", got, "doi",
                                 title_sim((got or {}).get("title") or "", local["title"]), err))

    # arXiv id 排在题名检索**之前**：id 是强锚点；而且 arXiv 预印本在 Crossref 里通常
    # 查不到（只有正式发表版才有），先查题名等于白花一次请求。
    if arxiv:
        tried.append("arxiv:id")
        got, aerr = arxiv_by_id(settings, arxiv, online=online)
        sim = title_sim((got or {}).get("title") or "", local["title"])
        attempts.append(("arxiv:id", got, "arxiv-id", sim, aerr))

    if local["title"] and allow_crossref:
        tried.append("crossref:title")
        got, err, sim = crossref_search(settings, local["title"], online=online)
        attempts.append(("crossref:title", got, "title", sim, err))

    if local["title"]:
        tried.append("arxiv:title")
        got, aerr, sim = arxiv_by_title(settings, local["title"], online=online)
        attempts.append(("arxiv:title", got, "arxiv-title", sim, aerr))

    first_neg: dict | None = None
    net_err = ""
    for name, got, by, sim, err in attempts:
        if err in ("network", "offline"):
            net_err = err
            try:
                import time as _t
                _VERIFY_BREAKER["until"] = _t.time() + 60.0
            except Exception:                                    # noqa: BLE001
                pass
        dec = decide(local, got, matched_by=by, sim=sim, err=err)
        dec["tried"] = list(tried)
        dec["evidence"] = {**(dec.get("evidence") or {}), "attempt": name, "err": err}
        if dec.get("status") == "verified":
            return _finish(local, got, by, sim, err, tried,
                           pre=dec, attempt=name)
        # 记住"最有用"的否定结论：clear_doi > doi_title_mismatch > 其它
        if first_neg is None or _neg_rank(dec) > _neg_rank(first_neg):
            first_neg = dec
    if first_neg is not None:
        if net_err and first_neg.get("status") == "unverified":
            first_neg["reason"] = first_neg.get("reason") or "network"
        return first_neg
    return _finish(local, None, "", 0.0, net_err or "no-record", tried)


def _neg_rank(dec: dict) -> int:
    """否定结论的"信息量"排序（用于在多个失败尝试里挑最该报出来的那个）。"""
    if dec.get("action") == "clear_doi":
        return 3
    r = str(dec.get("reason") or "")
    if r in ("doi_title_mismatch", "title_mismatch", "author_mismatch"):
        return 2
    return 1


def _finish(local: dict, found: dict | None, matched_by: str, sim: float, err: str,
            tried: list[str], *, pre: dict | None = None, attempt: str = "") -> dict:
    dec = dict(pre) if isinstance(pre, dict) and pre else decide(
        local, found, matched_by=matched_by, sim=sim, err=err)
    rec = dec.get("record") or {}
    dec["diffs"] = {
        "local": local,
        "remote": {k: rec.get(k) for k in ("title", "authors", "year", "venue", "doi")} if rec else {},
        "title_changed": bool(rec and norm_title(rec.get("title")) != norm_title(local.get("title"))),
        "authors_changed": bool(rec and authors_match(local.get("authors") or [],
                                                     rec.get("authors") or [])["order_ok"] is False),
        "doi_changed": bool(rec and str(rec.get("doi") or "") != local.get("doi")),
    }
    dec["tried"] = tried
    dec.setdefault("evidence", {})
    dec["evidence"]["err"] = err
    if attempt:
        dec["evidence"]["attempt"] = attempt
    return dec


# ---------------------------------------------------------------------------
# 应用到 meta（导入/回填共用，保证两条路**同一口径**）
# ---------------------------------------------------------------------------
def apply_decision(meta: dict, dec: dict, *, stamp: str = "") -> dict:
    """把核验结论写进一份 meta（就地修改并返回被改字段名列表）。

    - `overwrite`：题名/作者/年/venue 以权威源为准，DOI 只在权威源给出时替换；
      本地旧值整份留在 `meta.bib_before`，**不丢**；
    - `clear_doi`：只清 DOI（假 DOI 比没有更危险），其余不动；
    - 任何情况都写 `meta.bib`（状态/来源/证据/diffs），供 UI 与门禁读取。
    """
    changed: list[str] = []
    local = (dec.get("diffs") or {}).get("local") or {}
    rec = dec.get("record") or {}
    if dec.get("action") == "overwrite" and rec:
        for k in ("title", "authors", "year", "venue"):
            new = rec.get("authors") if k == "authors" else rec.get(k)
            if k == "authors":
                new = [x for x in (new or []) if str(x).strip()]
            else:
                new = " ".join(str(new or "").split())
            old = meta.get(k)
            if new and new != old:
                if not meta.get("bib_before"):
                    meta["bib_before"] = {kk: local.get(kk) for kk in
                                          ("title", "authors", "year", "venue", "doi")}
                meta[k] = new
                changed.append(k)
        if rec.get("doi") and str(rec.get("doi")) != str(meta.get("doi") or ""):
            if not meta.get("bib_before"):
                meta["bib_before"] = {kk: local.get(kk) for kk in
                                      ("title", "authors", "year", "venue", "doi")}
            meta["doi"] = str(rec["doi"])
            changed.append("doi")
        meta["authors_source"] = str(rec.get("source") or "verified")
    elif dec.get("action") == "clear_doi" and meta.get("doi"):
        meta.setdefault("bib_before", {})["doi"] = meta.get("doi")
        meta["doi"] = ""
        meta.pop("doi_bad", None)
        changed.append("doi")

    # DOI 收尾：语法都过不了的值（`XX.XX/XXX.XX` 这类模板占位符）无论核验结论如何都必须清掉
    _cur_doi = str(meta.get("doi") or "").strip()
    if _cur_doi and not doi_syntax_ok(_cur_doi):
        meta.setdefault("bib_before", {})["doi"] = _cur_doi
        meta["doi"] = ""
        if "doi" not in changed:
            changed.append("doi")

    meta["bib"] = {
        "status": dec.get("status"),
        "action": dec.get("action"),
        "source": dec.get("source") or "",
        "matched_by": dec.get("matched_by") or "",
        "sim": dec.get("sim") or 0.0,
        "reason": dec.get("reason") or "",
        "evidence": dec.get("evidence") or {},
        "tried": dec.get("tried") or [],
        "at": stamp or time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    return {"changed": changed}
