"""文献导入：把 PDF（或 arXiv 号）变成库内一条完整记录。

阶段（每一步都可观测，失败可重试）：
  1. 接收  —— 上传文件落到 `data/import/incoming/`（或按 arXiv 号下载）
  2. 识别  —— 文件名/PDF 首页抽 arXiv 号与标题；无 ID 时用"标题哈希"做稳定 id
  3. 建元数据 —— `papers/<domain>/<id>/meta.json`（title/authors/year/venue/doi/pdf）
  4. 索引  —— `index.index_document(with_pdf=True)`（版面 + 块）
  5. 精读  —— 可选：生成 TL;DR 或完整精读笔记；可选：整篇翻译（用量更大）

设计原则：**文件即真相**——先落 PDF 与 meta，再建索引；任一步失败都留下可续跑的半成品。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from labs_core.config import Settings
from labs_bibverify.arxivmeta import parse_arxiv_abs_html, parse_arxiv_api, _year_of
from labs_ingest.year import normalize_year
from labs_core import files as F
from labs_core import store

ARXIV_RE = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?")


# F-19：本模块的**模块级缓存**就地登记（谁写缓存谁声明），
# `core.meminfo` 按固定顺序把它们拼成报告用的 REGISTRY（输出与旧版逐字一致）。
CACHES: list[tuple[str, str, str]] = [
    ("zjnote.ingest.import_", "_META_ARXIV_CACHE", "arXiv→doc_id 磁盘兜底索引"),
]


def _slug(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:limit] or "untitled").strip("-")


def _arxiv_of(name: str, text: str = "") -> str:
    for src in (name, text[:2000]):
        m = ARXIV_RE.search(src or "")
        if m:
            return m.group(1)
    return ""


# ---------------------------------------------------------------- arXiv 元数据（v1.26.0）
# 为什么必须有这一层（真 bug，W52 首跑抓到）：
#   `import_arxiv` 直接调 `import_pdf`，标题只能从 PDF 首页最大字号里猜。实测 `2406.02539`
#   （Parrot: Multilingual Visual Instruction Tuning）首页标题是**图形化排版**，pdfplumber 只抽出
#   一个 17.8pt 的字模 `M` → 标题变成 "M" → 分类器拿不到信号 → `doc_tax` **没有行** →
#   "入库成功"但其实是半成品（chunks 有、元数据错、分类缺）。
# 三档数据源（按可用性降级，全部离线可测）：
#   ① `data/import/meta/<ax>.json` 缓存（30 天）——避免重复打 arXiv；
#   ② arXiv API（Atom XML）——结构化最全，但实测会返回 429；
#   ③ abs 页 `citation_*` meta 标签——429 时唯一可用通道（实测 200 / 0.76 s）。
# 三档全失败 ⇒ 返回空 dict，由 `import_pdf` 记 `meta_incomplete` 并**不返回 ok**。
ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_ABS = "https://arxiv.org/abs"
UA = "zjnote/1.26 (local research library)"
META_TTL_S = 30 * 24 * 3600
_META_LAST = [0.0]
# arXiv API 失败后的冷却（秒）：实测 API 会返回 429，而 abs 页 200/0.76 s。
# 冷却期内直接走 abs 页，省掉"节流 3 s + 一次必败请求"（每篇导入 3–6 s）。
_API_DOWN_UNTIL = [0.0]
_API_COOLDOWN_S = 600.0
# arxiv → doc_id 的磁盘兜底索引（见 `_existing_doc`）：600 s 记忆，导入成功后写回。
_META_ARXIV_CACHE: dict = {"at": 0.0, "map": {}}
_META_ARXIV_TTL_S = 600.0


def _throttle(gap: float = 3.0) -> None:
    """arXiv 快抓的礼貌间隔（首次不等待）。"""
    wait = gap - (time.time() - _META_LAST[0])
    if _META_LAST[0] and wait > 0:
        time.sleep(wait)
    _META_LAST[0] = time.time()


def _http_get(url: str, timeout: float = 25.0) -> str:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310  固定 https 地址
        return r.read().decode("utf-8", "replace")


def _meta_cache(settings: Settings, ax: str) -> Path:
    return Path(settings.data_dir) / "import" / "meta" / f"{ax}.json"


def fetch_arxiv_meta(settings: Settings, ax: str, *, force: bool = False) -> tuple[dict, str]:
    """按 cache → API → abs 页 三档取元数据，返回 `(meta, source)`。

    `source` ∈ {"cache", "api", "abs", ""}；空串表示三档全失败（调用方必须把它当"元数据缺失"）。
    缓存只落**成功**结果（失败也缓存会让一次网络抖动永久固化）。
    """
    ax = (ax or "").strip()
    if not ax:
        return {}, ""
    cp = _meta_cache(settings, ax)
    if not force and cp.is_file():
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
            if time.time() - float(raw.get("fetched") or 0) < META_TTL_S and raw.get("title"):
                return {k: raw.get(k) for k in ("title", "abstract", "authors", "year")}, "cache"
        except Exception:
            pass
    meta: dict = {}
    src = ""
    if time.time() >= _API_DOWN_UNTIL[0]:
        try:
            _throttle()
            xml = _http_get(f"{ARXIV_API}?id_list={ax}&max_results=1")
            meta = parse_arxiv_api(xml)
            src = "api" if meta else ""
        except Exception:
            _API_DOWN_UNTIL[0] = time.time() + _API_COOLDOWN_S
            meta, src = {}, ""
    if not meta:
        try:
            _throttle()
            html = _http_get(f"{ARXIV_ABS}/{ax}")
            meta = parse_arxiv_abs_html(html)
            src = "abs" if meta else ""
        except Exception:
            meta, src = {}, ""
    if meta:
        try:
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps({"fetched": time.time(), "source": src, "arxiv": ax,
                                      **meta}, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        except Exception:
            pass
    return meta, src


def title_ok(title: str, stem: str = "") -> bool:
    """标题是否**可信**（v1.26.0）。

    判据（对应 §24.8 那条"宽松成功判定"）：
      · 至少含一个字母；
      · 长度 ≥8（实测 `"M"` 是 pdfplumber 抽到的单字模）；
      · 不是 PDF 文件名兜底值（`title == pdf.stem` 说明首页一个字都没抽到）；
      · 不是裸 arXiv 号。
    """
    t = " ".join((title or "").split())
    if not t or not any(ch.isalpha() for ch in t):
        return False
    if len(t) < 8:
        return False
    if stem and t.lower() == str(stem).strip().lower():
        return False
    if ARXIV_RE.fullmatch(t):
        return False
    return True


def pdf_preflight(pdf: Path) -> dict:
    """**入库前的 PDF 有效性预检**（v1.32.0 / 第 31 轮）。

    用户口径："损坏的 PDF 就不要导入进来，别装模作样入库；最后汇报里说明哪几篇失败"。
    这里只判**能不能打开、有没有页**——**不判文本层**（扫描件仍应入库，它还能读图，只是无文本）。
    实测：坏 PDF（30 字节垃圾）经 `extract_pdf` 要跑 **55 s** 才失败并**照样落盘建目录**；
    而 `pdfplumber.open` 对同一个文件会**立刻**抛异常 —— 所以预检既快又准。
    """
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            n = len(doc.pages)
            if n <= 0:
                return {"ok": False, "pages": 0, "reason": "PDF 没有页面"}
            _ = doc.pages[0]           # 触碰首页：加密/结构损坏会在这里抛
            return {"ok": True, "pages": n}
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "pages": 0,
                "reason": f"PDF 无法解析（{type(e).__name__}）"}


def _tf_is_placeholder(text: str) -> bool:
    try:
        from labs_bibverify import titlefix as _tf
        return bool(_tf.is_placeholder(text))
    except Exception:                                            # noqa: BLE001
        return False


def _tf_filename_title(pdf: Path) -> str:
    try:
        from labs_bibverify import titlefix as _tf
        return str(_tf.filename_title(pdf) or "")
    except Exception:                                            # noqa: BLE001
        return ""


def _first_page_title(pdf: Path) -> tuple[str, list[str]]:
    """首页标题（v1.31.0 / 第 30 轮重写：委托 `ingest/titlefix.py`）。

    旧实现按**字号**筛词再拼（`size >= top*0.82`），对 small-caps 排版的标题会把
    11.5 pt 的词身全部砍掉、只剩 14.35 pt 的首字母 —— 实测 25 篇里有 10 篇标题变成
    `A O -B M E I I C R A` 这种首字母串。新实现按**行**取字、按**字符间距**重建，
    并在结果仍不可信时退到 PDF 元数据 `/Title`（详见 `titlefix` 模块 docstring）。
    """
    try:
        from labs_bibverify import titlefix as _tf
        title, _src = _tf.best_title("", pdf)
        return title, []
    except Exception:
        return "", []


def _existing_doc(settings: Settings, ax: str) -> str:
    """库里是否已经有这个 arXiv 号的文献？返回其 `doc_id`（没有则空串）。

    v1.26.0（R25-①）：**重复导入不许造出第二份**。真 bug（本轮实测）：把一篇已在库的文献
    再导一次，若这次"预分类"给出的方向与库内目录不同（例如 `--note none` 会让预分类落
    `unclassified`），就会算出另一个 `doc_id` → 复制出第二份 PDF、第二套 chunks、第二行
    documents，而 `relocate` 因为目标目录已存在又不肯搬 → 库里同一篇论文出现两份。
    """
    if not ax:
        return ""
    try:
        conn = store.connect(settings)
        try:
            row = conn.execute(
                "SELECT doc_id FROM documents WHERE paper_id=? OR arxiv=?"
                " ORDER BY CASE WHEN has_note=1 THEN 0 ELSE 1 END, doc_id LIMIT 1",
                (ax, ax)).fetchone()
        finally:
            conn.close()
        if row:
            return str(row["doc_id"])
    except Exception:
        pass
    # 快路径：arXiv 文献的目录名就是 `<ax>` —— 只需在**每个门类目录**下探一层（10 次 stat）。
    try:
        for d in Path(settings.papers_dir).iterdir():
            if d.is_dir() and (d / ax / "meta.json").is_file():
                return f"{d.name}/{ax}"
    except Exception:
        pass
    # 慢路径（仅 Zotero 这类"只写 meta、不建 documents 行"的条目）：扫 meta.json。
    # 实测 drvfs 上 1400 篇要 **22 s**（`_existing_doc` 实测），所以加 600 s 记忆 +
    # 导入成功后主动写回缓存，避免批量导入时反复付这笔钱。
    now = time.time()
    _c = _META_ARXIV_CACHE
    if _c["at"] and now - _c["at"] < _META_ARXIV_TTL_S:
        return str(_c["map"].get(ax) or "")
    mapping: dict[str, str] = {}
    try:
        for mp in Path(settings.papers_dir).glob("*/*/meta.json"):
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                continue
            key = str(m.get("arxiv") or m.get("id") or "")
            if key:
                mapping[key] = f"{mp.parent.parent.name}/{mp.parent.name}"
    except Exception:
        pass
    _c["at"], _c["map"] = now, mapping
    return str(mapping.get(ax) or "")


def _split_author_field(raw: str) -> list[str]:
    """把 PDF `/Author` 字段切成人名列表（v1.35.0·A4）。

    实测一个字段里混着三种分隔符：`A; B`（分号）、`A, B, and C`（逗号 + and）、
    `A and B`（and）。**优先分号**（最不含歧义），其次 ` and `，最后才按逗号切 —— 因为
    `Smith, Jr.` 这类姓内逗号只在没有更强分隔符时才会误伤。
    """
    s = (raw or "").strip()
    if not s:
        return []
    if re.search(r"[;；]", s):
        parts = re.split(r"[;；]", s)
    elif re.search(r"\s+and\s+", s, re.I):
        parts = re.split(r"\s+and\s+", s, flags=re.I)
    elif s.count(",") >= 1:
        parts = s.split(",")
    else:
        parts = [s]
    return [p.strip(" ,.;") for p in parts if p.strip(" ,.;")]


def pdf_authors(pdf: Path) -> list[str]:
    """从 PDF 元数据 `/Author` 取作者（v1.35.0·A4）。

    为什么必须加这道：入库时 `authors` 只有两个来源（调用方 hint 或 arXiv 元数据），
    两者都没有就空着写进库。而实测 **Nov 2026 导入的 61 篇里 56 篇的 PDF 自带干净
    `/Author`**（`Ethan Lin; Akanksha Sarkar; …`）—— 这个字段一直没被读过，
    于是"新导入的论文全都没有作者"。清洗交给 `cite._clean_authors`（同一套规则，
    机构词/粘连串一律丢弃），保证"要么是真名，要么空着"，绝不猜。
    """
    try:
        import pdfplumber
        with pdfplumber.open(str(pdf)) as doc:
            md = doc.metadata or {}
    except Exception:
        return []
    raw = str(md.get("Author") or "").strip()
    if not raw:
        return []
    try:
        from labs_core.cite import _clean_authors
        return _clean_authors(_split_author_field(raw))
    except Exception:
        return []


# ---------------------------------------------------------------- 导入提速（r48 P2-A）
# 用户点名"文献导入偏慢"。这里做两件事，**都不改导入结果**（页数/块数/笔记/译文同源）：
#   ① 整篇翻译**页级并行**（旧的 `for p in range(1, total+1)` 串行换成页池，页与页互不依赖）；
#   ② 导入**两阶段**：同步关键路径只做"可用"（落盘+元数据+索引+分类），
#      精读笔记 / 整篇翻译交给后台"导入增强"任务（`enhance_document`）。
# 纪律：默认**同步语义不变**；两阶段必须显式开启（`ZJNOTE_IMPORT_TWO_PHASE=1`
# 或 `settings.raw.ingest.two_phase=true`）；`ZJNOTE_IMPORT_SYNC=1` 一键回退旧语义。
# 页级并行度另外可用 `ZJNOTE_TRANSLATE_PAGE_WORKERS` 覆盖（1 = 回到串行，用于 A/B 测量）。
PAGE_WORKERS_MAX = 4      # 页级并行上限：一页内部本来就有块级并发（translate.concurrency），
                          # 再往上加只会放大供应商限流风险，不会更快。
_SYNC_ENV = "ZJNOTE_IMPORT_SYNC"
_TWO_PHASE_ENV = "ZJNOTE_IMPORT_TWO_PHASE"


def _env_flag(name: str) -> bool | None:
    """读环境变量开关：未设置/空 → None；`0/false/no/off` → False；其余 → True。"""
    v = os.environ.get(name)
    if v is None or not str(v).strip():
        return None
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def two_phase_enabled(settings: Settings) -> bool:
    """是否启用"导入两阶段"。优先级（高→低）：

      ① `ZJNOTE_IMPORT_SYNC=1` —— **一键回退**，压过一切（出问题时不用改配置）；
      ② `settings.raw.ingest.two_phase`（布尔）—— 用户在设置里显式选过就用它；
      ③ `ZJNOTE_IMPORT_TWO_PHASE=1` —— 显式开启的临时开关；
      ④ 默认 **False**（同步语义）：新路径先行可开关，验收后再决定是否改默认。
    """
    if _env_flag(_SYNC_ENV):
        return False
    try:
        raw = ((settings.raw or {}).get("ingest") or {}).get("two_phase")
    except Exception:
        raw = None
    if isinstance(raw, bool):
        return raw
    env = _env_flag(_TWO_PHASE_ENV)
    if env is not None:
        return env
    return False


def web_two_phase_default(settings: Settings) -> bool:
    """**Web 导入（API 层）**的两阶段默认值 = **开**（r48 验收裁决）。

    为什么默认值分两层（这是刻意的，不是遗漏）：
      · **库层**（`import_pdf()` / `import_arxiv()` / CLI / 脚本 / 既有测试）→ **默认同步**：
        这些调用方依赖"一次调用就把笔记+翻译都做完"的语义，改成两阶段会让它们的断言、
        产物时序、甚至"函数返回即完整"的假设全部变形。所以 `two_phase=None` 解析结果仍是
        `two_phase_enabled()` = False。
      · **Web 层**（`POST /api/v1/import`）→ **默认两阶段**：用户点完导入要能立刻读，
        笔记/整篇翻译由后台"导入增强"任务补（任务条可见、可撤销、失败上屏）。
        API worker 显式 `two_phase=True`，不依赖库层默认值。

    仍然尊重的**关掉**方式（优先级高→低）：
      ① `ZJNOTE_IMPORT_SYNC=1`（运维一键回退，压过一切）；
      ② `settings.raw.ingest.two_phase` 显式布尔（设置页/`PUT /api/v1/settings`）；
      ③ `ZJNOTE_IMPORT_TWO_PHASE=0`（显式关）。
    """
    if _env_flag(_SYNC_ENV):
        return False
    try:
        raw = ((settings.raw or {}).get("ingest") or {}).get("two_phase")
    except Exception:
        raw = None
    if isinstance(raw, bool):
        return raw
    env = _env_flag(_TWO_PHASE_ENV)
    if env is not None:
        return env
    return True


def page_workers(settings: Settings, n_pages: int) -> int:
    """整篇翻译的**页级**并行度 = `min(4, translate.concurrency, 页数)`。

    `ZJNOTE_TRANSLATE_PAGE_WORKERS`（旧名，语义更明确）或 `ZJNOTE_TRANSLATE_WORKERS`
    （简写别名）可覆盖；`1` = 旧串行行为（只用于 A/B/回归测量）。
    """
    try:
        cap = int((settings.translate or {}).get("concurrency") or PAGE_WORKERS_MAX)
    except Exception:
        cap = PAGE_WORKERS_MAX
    env = (os.environ.get("ZJNOTE_TRANSLATE_PAGE_WORKERS")
           or os.environ.get("ZJNOTE_TRANSLATE_WORKERS"))
    if env and str(env).strip():
        try:
            cap = int(str(env).strip())
        except ValueError:  # r48-silent-ok: 元数据年份解析失败按缺失处理（写 NULL），不是数据丢失
            pass
    return max(1, min(PAGE_WORKERS_MAX, cap, max(1, int(n_pages))))


def _clear_note_error(settings: Settings, doc_id: str) -> None:
    """P6-4：笔记**生成成功后**清掉 `meta.json.note_error`（旧实现只写不清）。

    现场（p6-review）：某次生成失败写了 `note_error`，之后重试成功、`note.md` 已就位，
    但 `note_error` 一直挂在 meta 里 —— `ingest_diagnosis()` 的软缺陷、前端提示会**永久**
    报"精读笔记生成失败"。同步路径（`import_pdf`）与两阶段增强路径（`enhance_document`）
    都必须调用这里。只清这一个键；文件读写失败不影响主流程（软缺陷，best-effort）。
    """
    try:
        _d, _pid = F.split_doc_id(doc_id)
        _mp = settings.papers_dir / _d / _pid / "meta.json"
        if not _mp.is_file():
            return
        _m = json.loads(_mp.read_text(encoding="utf-8")) or {}
        if "note_error" not in _m:
            return
        _m.pop("note_error", None)
        F.atomic_write(_mp, json.dumps(_m, ensure_ascii=False, indent=1) + "\n")
    except Exception:  # r48-silent-ok: 清 note_error 是软缺陷修正的 best-effort（失败时 note.md 已在、体检会再现）
        pass


def _terms_before_translate(settings: Settings, doc_id: str, llm, *, target: str = "zh",
                            make_llm=None, timeout: float | None = None) -> dict:
    """**顺序不变量**（B3-03 / MC05-H6）：整篇翻译**之前**同步确保术语表。

    `docterms.ensure_build_wait()` 语义：已有表 → 毫秒级 `built`（翻译调用数/输出逐字节不变）；
    没有表 → 同步建（超时/失败**不阻断**，降级成 `pending`/`failed`，页侧车自己会标
    `terms_pending=True`，之后由 `retranslate_stale()` 补译）。

    中文文档（`doc_lang == target`）**不建表**：整篇会走页级中文短路，建表只是白花钱
    （与 B3-05 页级前置门同一条纪律）。
    """
    from labs_reading import docterms as _dt
    from labs_reading import translate as _tr
    if not _dt.enabled(settings):
        return {"state": "disabled", "cached": False, "waited_s": 0.0, "sig": "",
                "via": "", "error": ""}
    try:
        if _tr.doc_lang(settings, doc_id) == str(target):
            return {"state": "skipped", "cached": False, "waited_s": 0.0, "sig": "",
                    "via": "", "error": "中文原文（页级短路，不建术语表）"}
    except Exception:                                # noqa: BLE001  r48-silent-ok: 语言判定失败按未知处理（继续原路径，不阻断翻译）
        pass
    thinking = (settings.translate or {}).get("doc_terms_thinking") or None
    try:
        return _dt.ensure_build_wait(settings, doc_id, llm=llm, make_llm=make_llm,
                                     thinking=thinking, timeout=timeout)
    except Exception as e:                                       # noqa: BLE001
        # 建表是**增强**，任何意外都不许阻断翻译（MC05-H6 红线：失败只降级）
        return {"state": "failed", "cached": False, "waited_s": 0.0, "sig": "",
                "via": "import", "error": f"{type(e).__name__}: {str(e)[:160]}"}


def _retranslate_after_translate(settings: Settings, llm, doc_id: str, *, target: str,
                                 should_stop=None, progress=None) -> dict:
    """整篇翻译**之后**自动补译 stale 页（B3-03：表已就绪才有意义；预算内、可撤销）。

    只在文档已有术语表时跑：正常路径（翻译时就用了当前表）这里必然 0 页，
    因此**不会**多出任何 LLM 调用（正优化：正常路径调用数与输出逐字节不变）。
    """
    from labs_reading import docterms as _dt
    out = {"stale": 0, "retranslated": 0, "failed": 0, "stale_left": 0, "errors": []}
    try:
        if not _dt.enabled(settings) or not _dt.sig(settings, doc_id):
            return out
        limit = 0
        try:
            limit = int((settings.translate or {}).get("stale_max_pages") or 0)
        except (TypeError, ValueError):              # r48-silent-ok: 配置非法值按"不限页"处理
            limit = 0
        r = _dt.retranslate_stale(settings, llm, doc_id, limit=limit, target=target,
                                  should_stop=should_stop, progress=progress)
        out.update({"stale": int(r.get("stale") or 0),
                    "retranslated": int(r.get("retranslated") or 0),
                    "failed": int(r.get("failed") or 0),
                    "stale_left": int(r.get("stale_left") or 0),
                    "errors": list(r.get("errors") or [])[:8]})
        if out["stale"]:
            (progress or (lambda m: None))(
                f"术语补译：{out['retranslated']}/{out['stale']} 页"
                + (f"（仍落后 {out['stale_left']} 页）" if out["stale_left"] else ""))
    except Exception as e:                                       # noqa: BLE001
        out["errors"].append(f"{type(e).__name__}: {str(e)[:160]}")
    return out


def translate_all_pages(settings: Settings, doc_id: str, *, target: str = "zh",
                        source: str = "en", pages: list[int] | None = None,
                        skip_existing: bool = False,
                        should_stop=None, progress=None,
                        llm=None, make_llm=None, auto_stale: bool = True) -> dict:
    """整篇翻译（**页级并行**）：每页独立翻译 + 独立原子写 sidecar，页与页互不依赖。

    为什么可以并行：`translate_page_sentences` 只读版面（`page_blocks`）、只写
    `data/translations/<doc>/p<N>.json`（`write_sidecar` 内部 `tmp + os.replace` 原子写），
    页与页之间**没有任何共享写目标**；`LLM` 客户端本身按线程各持 sqlite 连接
    （`LLM.conn` 是 threading.local），并发调用是它的设计内用法。

    与旧实现（`for p in range(1, total+1)` 串行）的差别只有**顺序与失败粒度**：
      · 结果按页序回收（`ex.map` 保序），失败的页单独记录、可只重译那几页；
      · 每页开跑前查 `should_stop()`，撤销不再等"整个 for 循环跑完"。
    返回里的 `failed_pages` / `errors` 由调用方汇总成 `translate_failed_pages`。

    v1.47.0（B3-03 / MC05-H6）**顺序不变量**：先确保术语表（`_terms_before_translate`），
    再翻译（表就绪时 `terms_wait=True`，与旧行为逐字相同）；表建不成时降级为
    `terms_wait=False`（**不阻断**，页侧车标 `terms_pending=True`）。翻译完成后
    （`auto_stale=True`）自动补译 stale 页。返回体新增：
      · `terms_status`：`built` / `pending` / `failed` / `skipped` / `disabled`；
      · `stale_pages` / `retranslated` / `stale_pages_left` / `stale_errors`。

    `llm` / `make_llm`：测试与"调用方已有客户端"的场景可注入（不传则自建并负责关闭）。
    """
    from concurrent.futures import ThreadPoolExecutor

    from labs_llm.client import LLM
    from labs_reading import layout as L, translate as T

    say = progress or (lambda msg: None)
    total = int(L.page_blocks(settings, doc_id, 1).get("pages") or 0)
    if pages:
        want = [int(p) for p in pages if 1 <= int(p) <= total]
    else:
        want = list(range(1, total + 1))
    skipped: list[int] = []
    if skip_existing:
        # "做完"= 该页侧车里**至少有一条非空译文**。
        # 只看"文件存在/有 blocks"是不够的：LLM 整体失败时 `write_sidecar` 首次仍会写
        # 一页"空译"（P1-6 只拒"新空覆盖旧非空"），若把它当已完成，重试就会永远跳过这页。
        keep: list[int] = []
        for p in want:
            have = False
            try:
                for b in (T.load_overrides(settings, doc_id, p).get("blocks") or []):
                    if isinstance(b, dict) and b.get("target"):
                        have = True
                        break
            except Exception:
                have = False
            (skipped if have else keep).append(p)
        want = keep
    workers = page_workers(settings, len(want))
    out: dict = {"doc_id": doc_id, "target": target, "total_pages": total,
                 "workers": workers, "requested_pages": len(want) + len(skipped),
                 "translated_pages": 0, "ok_pages": [], "failed_pages": [],
                 "skipped_pages": sorted(skipped), "errors": {}, "cancelled": False,
                 # B3-03（只增字段）：顺序不变量的可观测结果
                 "terms_status": "", "terms_error": "", "stale_pages": 0,
                 "retranslated": 0, "stale_pages_left": 0, "stale_errors": []}
    if not want:
        # 没有要翻的页（`skip_existing` 已全译 / 版面 0 页）：
        #   · 文档**已有**术语表 ⇒ 仍要跑"篇后补译"（存量 stale 页正是这种形态：
        #     页都译过、但当年没术语表）—— 否则"整篇翻译完成后再补"就永远轮不到它；
        #   · 没有表 ⇒ 什么都不做（与改前逐字相同：不建表、不开 LLM）。
        _has_sig_pre = False
        try:
            from labs_reading import docterms as _dt0
            _has_sig_pre = bool(_dt0.enabled(settings) and _dt0.sig(settings, doc_id))
        except Exception:                                    # noqa: BLE001  r48-silent-ok: 预检失败按"没表"处理（退回旧行为，不阻断）
            _has_sig_pre = False
        if not (auto_stale and _has_sig_pre):
            return out

    def _run(_llm) -> list:
        # ① 顺序不变量：**建表 → 翻译**（表就绪才 terms_wait=True，与旧行为一致）
        _terms = _terms_before_translate(settings, doc_id, _llm, target=target,
                                         make_llm=make_llm)
        out["terms_status"] = str(_terms.get("state") or "")
        out["terms_error"] = str(_terms.get("error") or "")
        out["terms_cached"] = bool(_terms.get("cached"))
        out["terms_waited_s"] = float(_terms.get("waited_s") or 0.0)
        # 表没就绪（只有"超时未完成"这种在建态）时传 terms_wait=False：页级
        # `_terms_context` 不再重复同步建表（避免 N 页各建一遍），页侧车照旧落
        # `terms_pending=True` 供补译。**失败态不必传**：`_TERMS_TRIED` 已经记住这次失败，
        # 页级同步分支不会再建（`terms_should_build` 只是"还可再试"的上限判断）。
        # `make_llm` 只在调用方显式给定时才透传（保持既有 fake/第三方替换的调用签名兼容）。
        _page_kw: dict = {}
        if str(_terms.get("state") or "") == "pending":
            _page_kw["terms_wait"] = False
        if make_llm is not None:
            _page_kw["make_llm"] = make_llm

        def _one(p: int) -> tuple[str, int, str]:
            if should_stop and should_stop():
                return ("skip", p, "cancelled")
            try:
                res = T.translate_page_sentences(settings, _llm, doc_id, p, target=target,
                                                 source=source, **_page_kw)
                T.write_sidecar(settings, doc_id, p, res)
                # r48 P2-A：整页"一条译文都没有、且有块失败"= 这页没译成（旧实现只数"处理过几页"，
                # 于是供应商宕机时会报 15/15 页成功、其实全是空译）。空译侧车仍落盘（前端可见），
                # 但进 failed_pages → 可 `pages=[...]` 重试，且不会因 skip_existing 被永久跳过。
                _st = res.get("stats") or {}
                if ((res.get("blocks") or []) and int(_st.get("translated") or 0) == 0
                        and int(_st.get("failed") or 0) > 0):
                    return ("err", p, f"整页未译出（{int(_st.get('failed') or 0)} 块失败）")
                return ("ok", p, "")
            except Exception as e:                               # noqa: BLE001
                return ("err", p, f"{type(e).__name__}: {str(e)[:160]}")

        if not want:
            _outs = []
        elif workers <= 1:
            _outs = [_one(p) for p in want]
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(want))) as ex:
                _outs = list(ex.map(_one, want))      # map 保序 → 结果按页序回收
        # ② 篇后自动补译：stale 页（术语表已就绪时；正常路径必为 0 页 ⇒ 0 额外调用）
        if auto_stale and not any(k == "skip" for k, _p, _i in _outs):
            _rs = _retranslate_after_translate(settings, _llm, doc_id, target=target,
                                               should_stop=should_stop, progress=say)
            out.update({"stale_pages": _rs["stale"],
                        "retranslated": _rs["retranslated"],
                        "stale_pages_left": _rs["stale_left"],
                        "stale_errors": _rs["errors"]})
        return _outs

    if llm is not None:
        outs = _run(llm)
    else:
        with LLM(settings) as _llm:
            outs = _run(_llm)
    for kind, p, info in outs:
        if kind == "ok":
            out["ok_pages"].append(p)
        elif kind == "err":
            out["failed_pages"].append(p)
            out["errors"][str(p)] = info
        else:
            out["cancelled"] = True
    out["ok_pages"].sort()
    out["failed_pages"].sort()
    out["translated_pages"] = len(out["ok_pages"])
    if out["failed_pages"]:
        say(f"整篇翻译完成 {out['translated_pages']}/{len(want)} 页"
            f"（失败 {len(out['failed_pages'])} 页："
            f"{','.join(str(x) for x in out['failed_pages'][:8])}）")
    return out


def enhance_document(settings: Settings, doc_id: str, *, note: str = "tldr",
                     translate: bool = False, target: str = "zh",
                     progress=None, should_stop=None, llm=None) -> dict:
    """**阶段二（导入增强）**：把两阶段导入"延后"的精读笔记 + 整篇翻译补上。

    纪律（与同步路径逐条对齐，避免"两阶段"变成功能缩水）：
      · 笔记：`notes_gen.generate_note`，**已有非空 note.md 就跳过**（不覆盖用户改过/已生成的）；
        失败与同步路径同口径 —— 返回 `note_error` 且写进 `meta.json.note_error`（B39）；
      · 翻译：`translate_all_pages(..., skip_existing=True)`，已经译好的页不重译；
        失败页进 `translate_failed_pages`，可用 `pages=[...]` 只重译；
      · `ref.bib` / `enrich` 在**阶段一**已经写过，这里**不重复**（`ref.bib` 只在不存在时写，
        `enrich` 只填空字段，二者都是幂等的，所以即便重入也不会改写真值）。

    v1.47.0（B3-03）：返回体新增**术语可观测字段**
    `terms_status`（`built`/`pending`/`failed`/`skipped`/`disabled`）/ `stale_pages` /
    `retranslated` —— 任务结果里直接能看到"这篇的术语表建成了没有、补译了几页"。
    `llm` 供测试/已有客户端注入（不传则由 `translate_all_pages` 自建并关闭）。
    """
    say = progress or (lambda msg: None)
    t0 = time.time()
    out: dict = {"ok": True, "doc_id": doc_id, "note": "", "note_status": "", "note_error": "",
                 "translated_pages": 0, "translate_failed_pages": [],
                 "translate_skipped_pages": [], "errors": {}, "cancelled": False,
                 "timings": [],
                 # B3-03（只增字段）：术语顺序/补译的可观测结果（翻译没跑时为 0/""）
                 "terms_status": "", "terms_error": "", "stale_pages": 0,
                 "retranslated": 0, "stale_pages_left": 0}

    def _timed(name: str, fn):
        _t = time.time()
        r = fn()
        out["timings"].append({"step": name, "s": round(time.time() - _t, 2)})
        return r

    if should_stop and should_stop():
        out["cancelled"] = True
        return out

    if note in ("tldr", "full"):
        say(f"增强：生成精读笔记（{note}）")

        def _note() -> dict:
            from labs_ingest import notes_gen
            _d, _pid = F.split_doc_id(doc_id)
            _np = settings.papers_dir / _d / _pid / "note.md"
            try:
                if _np.is_file() and _np.stat().st_size > 0:
                    return {"status": "skip（已有笔记，不覆盖）", "path": str(_np)}
            except Exception:  # r48-silent-ok: 增强任务进度回调尽力而为；失败在 job result 里可见
                pass
            return notes_gen.generate_note(settings, doc_id, force=True)

        try:
            _r = _timed("精读笔记", _note)
            out["note_status"] = str(_r.get("status") or "")
            out["note"] = str(_r.get("path") or out["note_status"])
            if out["note_status"].split(":")[0] in ("error", "budget", "no_meta"):
                out["note_error"] = out["note_status"]
                out["ok"] = False
        except Exception as e:                                   # noqa: BLE001
            out["note_error"] = f"{type(e).__name__}: {str(e)[:160]}"
            out["ok"] = False
            say(f"增强：精读笔记失败（{type(e).__name__}）")
            # B39 同口径：失败必须能被前端/体检看见（软缺陷，不阻断翻译）
            try:
                _d2, _p2 = F.split_doc_id(doc_id)
                _mp = settings.papers_dir / _d2 / _p2 / "meta.json"
                _m = json.loads(_mp.read_text(encoding="utf-8")) if _mp.is_file() else {}
                _m["note_error"] = out["note_error"]
                F.atomic_write(_mp, json.dumps(_m, ensure_ascii=False, indent=1) + "\n")
            except Exception:  # r48-silent-ok: 失败痕迹写 meta 是 best-effort；错误本身已由 note_error 返回
                pass
        # P6-4：**成功后清掉上一轮的失败痕迹**（`note.md` 已就位却还挂着 note_error =
        # 体检/前端永久误报"精读笔记生成失败"）。失败路径已在上面写入，这里不再动。
        if not out["note_error"] and out["note_status"] \
                and out["note_status"].split(":")[0] not in ("error", "budget", "no_meta"):
            _clear_note_error(settings, doc_id)

    if translate:
        if should_stop and should_stop():
            out["cancelled"] = True
            return out
        say("增强：整篇翻译（页级并行）")
        try:
            _tr = _timed("整篇翻译", lambda: translate_all_pages(
                settings, doc_id, target=target, skip_existing=True,
                should_stop=should_stop, llm=llm,
                progress=lambda m: say(f"增强：{m}")))
            out["translated_pages"] = int(_tr.get("translated_pages") or 0)
            out["translate_failed_pages"] = list(_tr.get("failed_pages") or [])
            out["translate_skipped_pages"] = list(_tr.get("skipped_pages") or [])
            out["errors"].update(_tr.get("errors") or {})
            # B3-03：术语顺序/补译结果（失败也**在**结果里，不静默）
            out["terms_status"] = str(_tr.get("terms_status") or "")
            out["terms_error"] = str(_tr.get("terms_error") or "")
            out["stale_pages"] = int(_tr.get("stale_pages") or 0)
            out["retranslated"] = int(_tr.get("retranslated") or 0)
            out["stale_pages_left"] = int(_tr.get("stale_pages_left") or 0)
            out["cancelled"] = bool(_tr.get("cancelled")) or out["cancelled"]
            if out["translate_failed_pages"]:
                out["ok"] = False
        except Exception as e:                                   # noqa: BLE001
            out["ok"] = False
            out["errors"]["translate"] = f"{type(e).__name__}: {str(e)[:160]}"
            say(f"增强：整篇翻译中断（{type(e).__name__}: {str(e)[:80]}）")
    else:
        # 翻译没跑（`translate=False`）：仍把"应补译未补"的页数报出来（只读、毫秒级），
        # 让调用方/任务结果能看到这篇的术语欠账（B3-03 可观测）。
        try:
            from labs_reading import docterms as _dt
            if _dt.enabled(settings) and _dt.sig(settings, doc_id):
                out["terms_status"] = "built"
                out["stale_pages"] = len(_dt.stale_pages(settings, doc_id))
        except Exception:                                        # noqa: BLE001  r48-silent-ok: 附加统计失败不影响增强主结果
            pass

    out["total_s"] = round(time.time() - t0, 2)
    return out


def import_pdf(settings: Settings, pdf: Path, *, domain: str = "model-perf",
               note: str = "tldr", translate: bool = False, target: str = "zh",
               title_hint: str = "", abstract_hint: str = "",
               authors_hint: list[str] | None = None, year_hint: int | None = None,
               meta_source: str = "", progress=None, should_stop=None,
               propose: bool = True, two_phase: bool | None = None) -> dict:
    """导入单个 PDF。

    v1.20.0（R19-③）：新增 `abstract_hint` —— 从"每日推荐"入库时条目自带完整摘要，
    旧实现分类只喂 `title`（`classify(title=title, abstract="")`），**等于把最强的分类信号丢掉了**。
    v1.26.0（R25-①②）：新增 `authors_hint/year_hint/meta_source`，并把"宽松成功判定"改成**显式诊断**：
    标题不可信或缺分类行 ⇒ `ok=False` + `partial=True` + `warnings`（详见 `ingest_diagnosis`）。
    r48 P2-A：新增 `two_phase`。**库默认仍是同步**（`None` → `two_phase_enabled()` → False），
    这是刻意的：CLI/脚本/既有测试依赖"函数返回即完整"（笔记+翻译都做完），不能为 Web 提速改库语义。
    两阶段只在 **Web 导入**默认开启（`POST /api/v1/import` 由 API worker 显式传 `two_phase=True`，
    见 `web_two_phase_default()`）。
      · `two_phase=False`（默认口径）：旧同步语义，笔记 + 整篇翻译都在本调用内完成（翻译已页级并行）；
      · `two_phase=True`：**阶段一**（落盘/元数据/索引/分类/ref.bib/enrich 照旧，笔记与整篇翻译延后），
        返回体带 `phase="quick"` + `enhance={note,translate,target}`，由调用方（API）起后台增强任务
        `enhance_document()` 补齐。
    """
    _t_start = time.time()
    pdf = Path(pdf)
    if not pdf.is_file():
        return {"ok": False, "error": f"文件不存在：{pdf}"}
    # v1.32.0：**坏文件在创建任何目录/行之前就拒绝**（旧实现会先复制 PDF、写 meta、
    # 建 chunks、写 doc_tax，然后返回 ok=False —— 库里就多一条"装模作样"的半成品）。
    _pf = pdf_preflight(pdf)
    if not _pf.get("ok"):
        return {"ok": False, "rejected": True, "pages": 0,
                "error": str(_pf.get("reason") or "PDF 无法解析"),
                "name": pdf.name}
    _say_out = progress or (lambda msg: None)
    # r48 P2-A：分步计时**内置**收集（旧实现只有 api/app.py 的 `_say` 收，直调脚本拿不到
    # `timings` —— 基线 JSON 里 import_full 的 timings 是 null 就是这个原因）。
    _timings: list[dict] = []
    _t_last = [_t_start]

    def say(msg: str) -> None:
        _now = time.time()
        _timings.append({"step": str(msg)[:40], "s": round(_now - _t_last[0], 2)})
        _t_last[0] = _now
        _say_out(msg)

    _two_phase = two_phase_enabled(settings) if two_phase is None else bool(two_phase)
    # v1.31.0（第 30 轮）：**协作式撤销**。只在"步骤边界"检查（识别/元数据/索引/分类/精读/翻译/搬家），
    # 不打断正在进行的 PDF 解析 —— 这样取消不会留下半篇脏文档，代价是"当前这一步要跑完"。
    def _cancelled() -> bool:
        try:
            return bool(should_stop and should_stop())
        except Exception:
            return False

    def _stop_now() -> dict:
        say("已撤销（本步结束后停止）")
        return {"ok": False, "cancelled": True, "error": "已撤销",
                "doc_id": locals().get("doc_id") or ""}

    say("识别文献信息")
    title, _title_src = _first_page_title(pdf)
    title = title_hint or title
    # R52：**通用**兜底——首页/`/Title` 都不可用时，从文件名推标题（会议 PDF 常把标题写在
    # 文件名里：`Tu2D.2_3D Hybrid Bonded…pdf`）。不依赖任何会议模板。
    if not title or not title_ok(title, pdf.stem) or _tf_is_placeholder(title):
        _fn_title = _tf_filename_title(pdf)
        if _fn_title:
            say(f"标题兜底（文件名）：{_fn_title!r}")
            title = _fn_title
            _title_src = "filename"
    title = title or pdf.stem
    # v1.35.0（第 34 轮·A4）：**PDF /Author 兜底**。hint 和 arXiv 元数据都可能没有，
    # 而 PDF 里就带着——实测 56/61 篇（Nov 导入）能从这里拿到干净作者。
    _pdf_au = pdf_authors(pdf) if not authors_hint else []
    # v1.26.0（R25-①）：标题可信度**必须在入口就判**（不能等最后才看），
    # 因为不可信标题会连带毁掉分类（"M" → 分类器无信号 → 无 doc_tax 行）。
    ax = _arxiv_of(pdf.name, title)

    # ===== 第四十五轮（P0 红线）：**入库即核验书目元数据** =====
    # 用户原话："文献引用的数据绝对不允许有任何谬误……必须准确（可以通过网络 Crossref 辅助
    # 核实，绝对不允许只凭借自己半吊子脚本就下定论）"。
    # 实测事故：《An AND-type 1T-FeFET array…》题名抽成刊头 ⇒ doc_id/venue/DOI 全错；
    # 《Low-power edge detection…》17 位作者只录了第二排 5 位。
    # 这里放在**分类之前**：分类与目录名都吃 `title`，先定准再分类，避免"错题名 → 错方向"。
    _bib: dict = {}
    _bib_title, _bib_authors, _bib_doi, _bib_year, _bib_venue, _bib_src = \
        "", [], "", "", "", ""
    _local_authors: list[str] = []
    try:
        from labs_bibverify import authors as _au_bib
        from labs_bibverify import bibverify as _bv
        _local_authors = list(authors_hint or []) or list(_pdf_au or [])
        try:
            _det = _au_bib._first_page_detail(pdf, title)
            _got = [x for x in (_det.get("authors") or []) if str(x).strip()]
            if len(_got) > len(_local_authors):
                _local_authors = _got
        except Exception:
            pass
        _online = bool(((settings.raw or {}).get("ingest") or {}).get("verify", True))
        say("核验文献信息（Crossref/arXiv）")
        _bib = _bv.verify_record(settings, title=title, authors=_local_authors,
                                 year=str(year_hint or ""), arxiv=ax, online=_online)
        _rec = _bib.get("record") or {}
        if _rec:
            _bib_title = str(_rec.get("title") or "")
            _bib_authors = [str(a) for a in (_rec.get("authors") or []) if str(a).strip()]
            _bib_doi = str(_rec.get("doi") or "")
            _bib_year = str(_rec.get("year") or "")
            _bib_venue = str(_rec.get("venue") or "")
            _bib_src = str(_rec.get("source") or "")
        if _bib.get("status") == "verified":
            if _bib_title:
                title = _bib_title
            say(f"书目核验通过（{_bib.get('source')} · {_bib.get('matched_by')}）")
        elif _bib.get("status") == "needs_review":
            say(f"书目待复核：{_bib.get('reason') or '未知原因'}")
        else:
            say(f"书目未核验：{_bib.get('reason') or '无外部记录'}")
    except Exception as _e:                                  # noqa: BLE001
        _bib = {"status": "unverified", "reason": f"{type(_e).__name__}", "evidence": {}}

    # ===== 第四十九轮 B2-03：**异常标题清洗**（只修异常标题，正常标题一字不动） =====
    # 现场（MC-01 §11 MC01-H4/H7）：CNKI 学位论文的标题入库成
    # `%E7%94%B5...同%E6%AD%A-80cb892e`（URL 编码 + 8 位哈希后缀），真库两篇实测如此。
    # 不清洗会连带污染：文献池标题、检索 meta 块、引用、以及由标题派生的 doc_id
    # （`_slug` 把编码串切成 `e7-94-b5-...` 目录名，实测真的发生了）。
    # 规则与回填 CLI **同一份实现**（`ingest/metadata.clean_title`），避免两处口径漂移；
    # 正常标题 `clean_title` 原样返回 ⇒ 这里对 99.9% 的导入是零行为变化。
    from labs_ingest import metadata as _md
    _extra_warnings: list[str] = []
    _title_cleaned, _title_warns = _md.clean_title(title)
    _title_partial = False
    if _title_cleaned != title:
        say(f"标题清洗：{title!r} → {_title_cleaned!r}")
        title = _title_cleaned
        _extra_warnings.extend(_title_warns)
        # 编码串被截断 ⇒ 只救回半个标题：文献可用，但元数据必须标"待补"（pending）
        _title_partial = any("不完整" in w or "无法解码" in w for w in _title_warns)

    title_bad = (not title_ok(title, pdf.stem)) or _tf_is_placeholder(title)
    if title_bad:
        say(f"标题不可信（{title!r}）：元数据待补")
        _extra_warnings.append("标题待补")
    # v1.13.0（T12）：`domain="auto"`（或门类 slug）→ 用 taxonomy 细化到方向。
    # 与用户第 4① 条一致：没有精读/摘要等直观信息、或置信度不足 ⇒ 落「未分类（待定）」。
    tax_hint = {"requested": domain, "status": "manual"}
    if (domain or "") in ("auto", "") or "/" not in domain:
        try:
            from labs_taxonomy import taxonomy as _tax
            cls = _tax.classify(title=title, abstract=(abstract_hint or "").strip(),
                                has_notes=(note != "none"))
            # v1.18.0（R17-③）：`multi`（并列方向）与 `classified` 一样有主方向，
            # 导入路径必须一视同仁，否则并列的论文会被当成"方向待定"。
            # ⚠️ v1.20.0（R19-③）修：`path_of()["path"]` 是**三级层级路径**
            # （`electronics/photonics/optics.sensing`），旧代码直接拿它当 domain →
            # 新论文被写进 `papers/electronics/photonics/optics.sensing/<id>/`，
            # 与全库 `papers/<topic>/<id>/` 的约定冲突（实测 2505.19409 中招）。
            # 目录只用**最后一段**（topic slug），层级信息保留在 meta.tax / doc_tax 里。
            if cls.get("status") in ("classified", "multi") and cls.get("topic"):
                domain = str(_tax.path_of(cls["topic"])["path"]).split("/")[-1]
            elif cls.get("status") == "pending_topic" and cls.get("field"):
                domain = str(cls["field"]).split("/")[-1]
            else:
                domain = "unclassified"
            tax_hint.update({"status": cls.get("status"), "confidence": cls.get("confidence"),
                             "reason": cls.get("reason"), "resolved": domain})
            say(f"分类：{cls.get('status')}（{domain}）")
        except Exception as e:
            tax_hint.update({"status": "error", "error": str(e)[:120]})
            domain = "unclassified"
    duplicate_of = ""
    if ax:
        doc_id = f"{domain}/{ax}"
        # v1.26.0（R25-①）：已在库的 arXiv 文献 → **沿用原 doc_id**（enrich），
        # 否则"预分类这次给了别的方向"就会造出第二份（实测见 `_existing_doc` 注释）。
        _have = _existing_doc(settings, ax)
        if _have:
            duplicate_of = _have
        if _have and _have != doc_id:
            say(f"库里已存在同一 arXiv 文献（{_have}）→ 按 enrich 更新，不另建一份")
            doc_id = _have
    else:
        # R52：标题不可信时**不要**用垃圾标题生成 doc_id（会污染目录/引用/检索）；
        # 用文件名 stem 兜底（仍然稳定、可溯源）。
        _id_base = pdf.stem if title_bad else title
        doc_id = f"{domain}/{_slug(_id_base)}-{hashlib.sha1(pdf.read_bytes()[:65536]).hexdigest()[:6]}"

    d, pid = F.split_doc_id(doc_id)
    out_dir = settings.papers_dir / d / pid
    if out_dir.exists() and (out_dir / "meta.json").exists():
        say("已存在同名文献，按 enrich 处理")
    out_dir.mkdir(parents=True, exist_ok=True)
    target_pdf = out_dir / "paper.pdf"
    if pdf.resolve() != target_pdf.resolve():
        shutil.copy2(pdf, target_pdf)

    if _cancelled():
        return _stop_now()
    say("写元数据")
    meta_path = out_dir / "meta.json"
    meta = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                raise ValueError("meta.json 不是对象")
        except Exception as _e:                                  # noqa: BLE001
            # ===== 第四十九轮 B2-03（MC-01 §11 MC01-H7）：**损坏的 meta 不许静默重建** =====
            # 旧实现 `except Exception: meta = {}` 会把坏文件直接覆盖，作者/DOI/自定义 tags
            # 一并消失且没有任何告警（MC-01 故障注入 C4 实测：warnings 为空）。
            # 现在：① 坏文件原样备份成 `meta.json.corrupt-<ts>`；② 从 `documents.meta_json`
            # 旧快照恢复（再差也比空字典强）；③ 写 `meta_rebuilt` + 可见 warning。
            _bak = meta_path.with_name(f"meta.json.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
            try:
                import shutil as _sh
                _sh.copy2(meta_path, _bak)
            except Exception:                                    # noqa: BLE001
                _bak = None
            _snap = {}
            try:
                _c_snap = store.connect(settings, readonly=True)
                try:
                    _row_snap = _c_snap.execute(
                        "SELECT meta_json FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
                finally:
                    _c_snap.close()
                if _row_snap and _row_snap["meta_json"]:
                    _snap = json.loads(_row_snap["meta_json"]) or {}
            except Exception:                                    # noqa: BLE001
                _snap = {}
            meta = _snap if isinstance(_snap, dict) else {}
            meta["meta_rebuilt"] = True
            _extra_warnings.append(
                f"meta.json 损坏（{type(_e).__name__}）：已备份"
                + (f"为 {_bak.name}" if _bak else "失败")
                + ("，已用 documents 旧快照恢复" if _snap else "，旧快照不可用"))
            say(f"meta.json 损坏（{type(_e).__name__}）：已备份并重建（元数据可能需人工补全）")

    # 第四十九轮 B2-03：**作者清洗**（噪声作者置空 + warning）。真库实测 `authors=["CNKI"]`
    # 这种水印串会一路进引用/列表；规则同样在 `ingest/metadata.clean_authors`（与回填同源）。
    _authors_raw = (meta.get("authors") or list(_bib_authors or [])
                    or list(authors_hint or []) or list(_pdf_au or [])
                    # R52：首页 byline（span 级）此前只用于 Crossref 匹配、**从不落盘**，
                    # 导致"PDF `/Author` 是出版商、又无 arXiv/Crossref"时作者永远待补。
                    or list(_local_authors or []))
    _authors_clean, _author_warns = _md.clean_authors(_authors_raw)
    if _author_warns:
        _extra_warnings.extend(_author_warns)
    if list(_authors_raw or []) and not _authors_clean:
        say("作者清洗：全部为噪声/水印串 → 置空（元数据待补）")
    meta.update({
        "id": pid, "type": "paper", "title": title,
        # v1.26.0（R25-①）：作者/年份从 arXiv 元数据带进来（旧实现永远写空数组，
        # 于是"缺作者"其实是全库性的：新导入的 arXiv 文献从来没有作者）。
        # v1.35.0（P0·A4）：再补一级 **PDF `/Author`** —— hint 与 arXiv 元数据都没有时，
        # PDF 里那个字段是唯一还能用的真值（`authors_source` 记录来源，便于审计/回填）。
        "authors": _authors_clean,
        "authors_source": meta.get("authors_source") or (_bib_src or (
            ("arxiv" if meta_source else "hint") if authors_hint
            else ("pdf" if _pdf_au else ("page1" if _local_authors else "")))),
        # v1.39.1（第三十九轮 B41）：**抽不到年份就留空，不要猜"今年"**。
        # 旧实现兜底 `int(time.strftime("%Y"))`，于是 `2407.*`（2024 年 7 月）会被写成 2026，
        # 与 `enrich()` 的"不确定就空着"红线直接冲突，并污染年份筛选与综述时效打分。
        # 排序侧早已支持"缺值排最后"（见 api/app.py 的 `_sort_papers`），留空是安全的。
        # v1.51.0：年份单一真源；已有 meta.year 也参与校验，旧的“2026 兜底”会被纠正。
        "year": (_yn := normalize_year({
            **meta,
            "year": meta.get("year")
                    or (int(_bib_year) if str(_bib_year or "").isdigit() else None)
                    or (int(year_hint) if str(year_hint or "").isdigit() else None),
            "arxiv": ax or meta.get("arxiv") or meta.get("doi") or "",
        }, bib_year=_bib_year))["year"],
        "year_source": _yn.get("source") or meta.get("year_source") or "",
        # v1.20.0（R19-③）：预印本显示名统一 `arXiv`。旧导入写 "arXiv preprint"，
        # 直接撞上 W48 的"全库 venue 不许含预印本占位串"（实测 8 篇新导入全中招）。
        "venue": meta.get("venue") or _bib_venue or ("arXiv" if ax else ""),
        "doi": meta.get("doi") or _bib_doi, "arxiv": ax or meta.get("arxiv", ""),
        "url": (f"https://arxiv.org/abs/{ax}" if ax else meta.get("url", "")),
        "pdf": "paper.pdf", "bibkey": meta.get("bibkey") or pid.replace("-", "_"),
        "domain": d, "tags": meta.get("tags") or [], "status": meta.get("status") or "unread",
        "taxonomy": tax_hint,
        "rating": meta.get("rating") or 0, "code_url": meta.get("code_url"),
        "related": meta.get("related") or [],
        "added": meta.get("added") or time.strftime("%Y-%m-%d"),
        "source": "import-ui",
    })
    # 第四十五轮（P0）：核验台账进 meta —— UI 与 `qa` 门禁都从这里读，
    # `needs_review` 的篇必须在文献池里显式可见（本轮之前是静默进 unclassified）。
    if _bib:
        _local_before = {"title": title_hint or "", "authors": list(authors_hint or []) or [],
                         "doi": "", "year": str(year_hint or ""), "venue": ""}
        meta["bib"] = {"status": _bib.get("status") or "unverified",
                       "action": _bib.get("action") or "keep",
                       "source": _bib.get("source") or "", "matched_by": _bib.get("matched_by") or "",
                       "sim": _bib.get("sim") or 0.0, "reason": _bib.get("reason") or "",
                       "evidence": _bib.get("evidence") or {},
                       "tried": _bib.get("tried") or [],
                       "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if _bib.get("status") == "verified" and _local_before.get("title") \
                and _local_before["title"] != title:
            meta.setdefault("bib_before", _local_before)
    F.atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, indent=1) + "\n")

    # v1.35.0（第 34 轮·尾巴 ②）：**入库即写 ref.bib**。
    # 旧实现包内根本没有写 ref.bib 的代码（只有 scripts/fetch_meta.py 那条老管线写），
    # 于是 UI 导入的文献全都没有 ref.bib → `bib/domains/*.bib` 导出会静默漏掉它们。
    # 用同一个 BibTeX 渲染器（`cite.render_one(..., "bibtex")` 已含作者清洗与 key 兜底），
    # 只在文件不存在时写，避免覆盖用户手工改过的条目。
    # （`_extra_warnings` 在函数更早处初始化：标题/作者清洗与 meta 损坏告警都进同一列表。）
    try:
        _bib_path = out_dir / "ref.bib"
        if not _bib_path.is_file():
            from labs_core import cite as _cite
            _cite._CACHE.pop(doc_id, None)
            _bib = _cite.render_one(settings, doc_id, "bibtex")
            if _bib and _bib.lstrip().startswith("@"):
                # r48 P1-2a（A1/B1）：ref.bib 是**真源**，必须原子写；写失败不许静默吞（D125）。
                # 导入优先成功：失败只收进返回的 `warnings`，不抛、不中断。
                F.atomic_write(_bib_path, _bib + "\n")
    except Exception as _e:                                  # noqa: BLE001
        _extra_warnings.append(f"ref.bib 写入失败：{type(_e).__name__}: {_e}")

    if _cancelled():
        return _stop_now()
    say("建索引（版面 + 检索块）")
    from labs_rag import index as idx
    # 先落 `documents` 行（v1.20.0）：`classify_all` 靠 `load_papers` 读文档表，
    # 行不存在时"单篇分类"会静默什么都不做（实测三篇导入后 doc_tax 空就是这个原因）。
    n_chunks = idx.index_document(settings, doc_id, with_pdf=True)

    # v1.37.0（P2）：**导入即固化文献信息**。用户红线："引用格式不允许有任何信息编造，
    # 不确定就空着"。这里按 三级补全（PDF 首页 → arXiv DOI → Crossref）只填**空字段**，
    # 每个字段写 `provenance`，并把仍缺的字段写进 `meta_missing`（界面用红色标记提示）。
    # 任何异常都不阻塞导入（元数据可以后补，文献必须进库）。
    try:
        from labs_ingest import enrich as _enrich
        _use_cr = bool(((settings.raw or {}).get("ingest") or {}).get("crossref", True))
        _er = _enrich.enrich(settings, doc_id, meta, use_crossref=_use_cr)
        if _er.get("changed"):
            say(f"补全文献信息：{'/'.join(_er['changed'])}")
    except Exception:
        pass

    # v1.20.0（R19-③）：**写 doc_tax、按置信度决定是否留在分类里、并保证"目录名 = 学科方向"**。
    # ① 旧导入只写 meta.tax，`doc_tax` 表里没有这一行 → 新论文进不了任何 tax 切片，
    #    "综述增量提案"自然提不到它（用户第 3③ 条要验的就是这条链）；
    # ② 导入时用"标题+推荐摘要"定方向，`classify_all` 用"标题+首页正文"再算一次，
    #    两者可能不一致（实测 2505.19409：目录 optics.sensing vs doc_tax ml.efficiency）；
    # ③ 低置信度（<0.5）或并列方向的不该硬塞进某个方向——按 v1.18 的既定口径落
    #    `unclassified`（"待确认"），宁缺勿错（实测多语基准被分到 networks，conf 0.42）。
    if _cancelled():
        return _stop_now()
    tax_moved = None
    tax_row: dict | None = None
    try:
        from labs_survey import classify as _clf
        tax_floor = 0.5
        # v1.26.0（R25-②）：**无条件**写 `doc_tax`。旧代码只在"预分类命中 classified/multi/
        # pending_topic"时才调 `classify_all` —— 于是"预分类 unclassified"的论文（例如标题被
        # 抽成 "M" 的 2406.02539）**整条分类行永远不存在**，综述切片永远看不到它。
        # `classify_all` 本身对无信号论文会写 `status=unclassified, topic=NULL`（合法态），
        # 所以"写行"与"分类成功"是两件事：行必须有，分不分得出来另说。
        _clf.classify_all(settings, only=[doc_id], write_meta=True)
        from labs_core import store as _store
        _c = _store.connect(settings)
        try:
            _row = _c.execute(
                "SELECT topic, confidence, status FROM doc_tax WHERE doc_id=?",
                (doc_id,)).fetchone()
        finally:
            _c.close()
        tax_row = dict(_row) if _row else None
        _topic = str((_row["topic"] if _row else "") or "")
        _conf = float((_row["confidence"] if _row else 0) or 0)
        _status = str((_row["status"] if _row else "") or "")
        _want = _topic
        if _status == "manual":
            _want = _topic
        elif not _topic or _conf < tax_floor:
            _want = "unclassified"
            say(f"分类置信度 {_conf:.2f} < {tax_floor} → 落 unclassified（待确认）")
        if _want and _want != d:
            from labs_taxonomy import relocate as _rl
            _mv = _rl.move_paper(settings, doc_id, _want)
            if _mv.get("ok") and _mv.get("moved"):
                say(f"分类校正：{d} → {_want}（目录已搬，置信度 {_conf:.2f}）")
                tax_moved = _mv
                doc_id = _mv["doc_id"]
                d = _want
                # 搬家后重读分类行（doc_id 变了，旧行随 relocate 一起迁走，这里重新取一次）
                _c2 = _store.connect(settings)
                try:
                    _row2 = _c2.execute(
                        "SELECT topic, confidence, status FROM doc_tax WHERE doc_id=?",
                        (doc_id,)).fetchone()
                finally:
                    _c2.close()
                tax_row = dict(_row2) if _row2 else None
        tax_hint.update({"resolved": d, "confidence": _conf, "final_status": _status})
    except Exception as e:                                       # noqa: BLE001
        say(f"doc_tax 写入/分类校正失败（不影响入库）：{type(e).__name__}: {e}")

    if _cancelled():
        return _stop_now()
    note_path = ""
    if note in ("tldr", "full"):
        if _two_phase:
            # 阶段一不生成笔记：语义不变（`note` 参数仍然表示"要笔记"），只是执行延后到
            # `enhance_document`（返回体 `enhance.note` 把它带过去）。
            say(f"两阶段：精读笔记（{note}）延后到增强任务")
        else:
            say(f"生成精读笔记（{note}）")
            try:
                from labs_ingest import notes_gen
                r = notes_gen.generate_note(settings, doc_id, force=True)
                note_path = str(r.get("path") or r.get("note_path") or r.get("status") or "")
                # P6-4：**成功后清掉上一轮失败留下的 `note_error`**（只写不清会让这篇文献
                # 永远显示"精读笔记生成失败"）。`meta` 是内存副本（稍后整体写回），
                # 这里同时 pop 并落盘一份 —— 后面可能 `_cancelled()` 提前 return。
                _nst = str(r.get("status") or "")
                if _nst and _nst.split(":")[0] not in ("error", "budget", "no_meta"):
                    meta.pop("note_error", None)
                    _clear_note_error(settings, doc_id)
            except Exception as e:
                # v1.39.1（第三十九轮 B39）：**笔记失败必须上屏**。
                # 旧实现只把失败写进 `note` 字段（形如 `error: LLMError: ...`），而
                # `ingest_diagnosis` 只看标题/doc_tax/chunks，于是 `ok` 仍 True、`warnings` 仍空 ——
                # 实测 4 篇导入里 3 篇 `note` 是 error、却全部报成功，用户打开文献发现没有精读笔记。
                # 现在同时收进 `warnings`（软缺陷：不翻 ok，但要能被前端看见并可重试）。
                note_path = f"（精读失败：{type(e).__name__}: {e}）"
                meta["note_error"] = f"{type(e).__name__}: {str(e)[:160]}"

    if _cancelled():
        return _stop_now()
    pages_translated = 0
    translate_failed: list[int] = []
    _terms_status = ""          # B3-03：顺序不变量结果（built/pending/failed/…）
    _terms_error = ""
    _stale_pages = 0
    _retranslated = 0
    if translate:
        if _two_phase:
            say("两阶段：整篇翻译延后到增强任务")
        else:
            say("整篇翻译（页级并行）")
            try:
                _tr = translate_all_pages(settings, doc_id, target=target,
                                          should_stop=should_stop)
                pages_translated = int(_tr.get("translated_pages") or 0)
                translate_failed = list(_tr.get("failed_pages") or [])
                _terms_status = str(_tr.get("terms_status") or "")
                _terms_error = str(_tr.get("terms_error") or "")
                _stale_pages = int(_tr.get("stale_pages") or 0)
                _retranslated = int(_tr.get("retranslated") or 0)
                if _terms_status in ("pending", "failed"):
                    say(f"术语表未就绪（{_terms_status}）：翻译继续，稍后可补译"
                        + (f"（{_terms_error[:60]}）" if _terms_error else ""))
                if _tr.get("cancelled"):
                    say("整篇翻译：已撤销（剩余页未翻）")
            except Exception as e:                               # noqa: BLE001
                say(f"翻译中断：{type(e).__name__}: {e}")

    # v1.20.0（R19-③/M6）：**入库即触发受影响切片的增量提案**。
    # 用户第 3③ 条："这几篇论文涉及到的综述，同步做增量提案，确认一下是否会显得生硬"。
    # 只在该方向已经有综述版本时才做（没有基线版本时 propose 会返回 error，不必打扰）。
    # v1.26.0（R25-①）：提案是"锦上添花"，**不许把入库拖住**。事故：`survey_compile` 路由指向
    # 南湖 MaaS（`/models` 探活 ok、chat 被黑洞）时，单次提案要等 544.7 s（实测 llm_calls），
    # 一次导入被拖成十几分钟，用户看到的是"导入一直不完成"。现在给整个提案阶段一个总预算。
    proposals = {}
    _budget_s = 90.0
    try:
        _raw_ing = (getattr(settings, "raw", None) or {}).get("ingest") or {}
        _budget_s = float(_raw_ing.get("proposal_budget_s") or 90.0)
    except Exception:
        pass
    _pt0 = time.time()
    # v1.31.0（第 30 轮）：**综述增量提案默认走，但可关**。
    # 实测（2026-11-13）它是导入慢的真凶：两页的测试 PDF 单篇仍要 **151 s**，其中
    # `merge.propose()` 两次共 45 s + 96 s，而"建索引"只 0.03 s、"精读笔记" 9 s。
    # 批量导入时应当**搬出关键路径**（端点批量结束后单独起一个提案任务），
    # 这样每篇只花识别/索引/分类/笔记的钱，单篇从 ~150 s 降到 ~15 s。
    proposals: dict = {}
    if not propose:
        say("增量提案：批量模式下延后到导入结束后统一跑")
    try:
        if not propose:
            raise RuntimeError("skip")
        from labs_survey import merge as _merge, runs as _runs
        _conn = store.connect(settings)
        try:
            _slugs = [f"tax__{d}"] + [
                r["slug"] for r in _conn.execute(
                    "SELECT slug FROM survey_slices WHERE kind='col'").fetchall()]
        finally:
            _conn.close()
        # 该方向可能有更上层的 tax 切片（discipline / field）也覆盖它 → 一并提案
        try:
            from labs_taxonomy import taxonomy as _tx
            _node = _tx.path_of(d)
            if _node:
                _slugs = list(dict.fromkeys(
                    [f"tax__{_node['path'].replace('/', '-')}",
                     f"tax__{_node['field_path'].replace('/', '-')}"] + _slugs))
        except Exception:
            pass
        for _sl in dict.fromkeys(_slugs):
            if time.time() - _pt0 > _budget_s:
                say(f"增量提案超出 {_budget_s:.0f} s 预算 → 跳过剩余切片（不影响入库）")
                break
            try:
                if not _runs.current(settings, _sl):
                    continue
                r = _merge.propose(settings, _sl)
                if r.get("new_papers"):
                    proposals[_sl] = len(r["new_papers"])
                    say(f"综述增量提案：{_sl} +{len(r['new_papers'])} 篇")
            except Exception as e:                               # noqa: BLE001
                say(f"提案失败（{_sl}）：{type(e).__name__}: {str(e)[:80]}")
    except Exception as e:                                       # noqa: BLE001
        if propose:
            say(f"增量提案跳过：{type(e).__name__}: {str(e)[:60]}")

    # v1.26.0（R25-①②）：把"半成品"显式讲出来，并**不再一律 `ok=True`**。
    # 旧行为：只要 PDF 落盘、块切出来就 `ok=True`，于是标题 "M"、`doc_tax` 无行的文献
    # 在 UI 上显示"成功"（用户看到一篇标题为 M 的论文，还进了不去任何分类）。
    # ⚠️ 分类校正可能已经把目录搬走（`move_paper`），所以这里**必须按最终 doc_id 重算路径**：
    # 用搬家前的 `meta_path` 写回去会凭空重建一个只有 meta.json 的空壳目录（实测踩到）。
    _fd, _fpid = F.split_doc_id(doc_id)
    out_dir = settings.papers_dir / _fd / _fpid
    meta_path = out_dir / "meta.json"
    target_pdf = out_dir / "paper.pdf"
    # v1.26.0：`partial` 要判"文件与块是否真的在"，所以这两个参数必须传进去
    # （漏传时 chunks 默认 0 → partial 永远 False，半成品会被显示成"失败"而不是"待补"）。
    if ax:
        try:
            _META_ARXIV_CACHE["map"][ax] = doc_id
            _META_ARXIV_CACHE["at"] = _META_ARXIV_CACHE["at"] or time.time()
        except Exception:
            pass
    _diag = ingest_diagnosis(meta, tax_row, stem=pdf.stem,
                             has_pdf=target_pdf.is_file(), chunks=n_chunks)
    # 元数据/分类的**硬缺陷**写回 meta.json，便于 `fix-meta`/人工补全时一眼看到
    try:
        # v1.47.1（R51 B4-05b）：`meta_incomplete` 写**字段名列表**而不是布尔 ——
        # 布尔只回答"缺不缺"，回答不了"缺哪个"；W81-d 要按字段核、`meta backfill` 要按字段补，
        # 两处都读同一份归一逻辑（`metadata.meta_incomplete_fields`，缺作者/缺年份/标题不可信）。
        meta["meta_incomplete"] = _md.meta_incomplete_fields(
            meta, title_ok=bool(_diag.get("title_ok", True)), title_partial=_title_partial)
        meta["taxonomy_missing"] = bool(_diag["taxonomy_missing"])
        _all_warns = list(_diag["warnings"])
        for _w in _extra_warnings:
            if _w not in _all_warns:
                _all_warns.append(_w)
        meta["ingest_warnings"] = _all_warns
        # v1.47.0（第四十九轮 B2-01/B2-02）：**登记文档类型**（新体系字段，与 `type` 并存）。
        # 为什么写在这里（第二次 meta 写盘前）：
        #   · 此刻 `index_document` 已建好 page_layout —— 首页/次页正文可直接从库里取
        #     （`doctype.layout_text`，零额外 PDF 解析），页数用 `pdf_preflight` 已算出的 `_pf`；
        #   · 类型判据要吃"补全后的元数据 + 首页正文"，太早（第一次写盘前）这些还没齐；
        #   · 判不准一律 `unknown`/`pending`，**不阻断**入库（I3）。
        # 语义红线：`meta["type"]` 仍是历史兼容字段、值仍是 `"paper"`（上面 meta.update 里写死），
        # 本段**只加** `doc_type`/`meta_status`，不改 `type`、不改引用渲染（`cite._pub_type`）。
        # 性能：正常路径 = 2 次 page_layout 点查（毫秒级）；只有首页抽不出文本/标题编码异常的
        # 病理 PDF 才会打开 PDF（`doctype._probe_pdf` 有界 ≤3 页/10 s，见该模块 docstring）。
        try:
            from labs_ingest import doctype as _doctype
            _dt = _doctype.detect_for_doc(
                settings, doc_id, meta,
                pdf_path=(target_pdf if target_pdf.is_file() else None),
                pages_hint=(_pf.get("pages") if isinstance(_pf, dict) else None),
                return_text=True)
            meta["doc_type"] = _dt["doc_type"]
            meta["meta_status"] = _doctype.meta_status(
                _dt["doc_type"],
                meta_incomplete=bool(_diag["meta_incomplete"] or _title_partial))
            say(f"文档类型：{_dt['doc_type']}（{_dt['confidence']:.2f}）")
            # ===== 第四十九轮 B2-03 ③：**中文元数据**（CNKI/万方版式页首抽取） =====
            # 判据是版式标签（"学位授予单位："/"指导教师："/"中图分类号："），不是模型猜测；
            # 只填空字段（`cn_meta_updates`），正常标题永不覆盖。抽不到就留空（不编造）。
            try:
                _page_text = str(_dt.get("text") or "")
                if _page_text and _md.looks_cn_thesis(_page_text):
                    _cn = _md.extract_cn_meta(_page_text)
                    if _cn.get("signals"):
                        _cn_upd = _md.cn_meta_updates(
                            _cn, meta, title_anomalous=False)
                        _cn_upd.pop("title", None)   # 标题清洗已在入口完成，不二次覆盖
                        if _cn_upd:
                            meta.update(_cn_upd)
                            meta["cn_meta"] = {
                                "source": "pdf-front-pages",
                                "fields": sorted(_cn_upd),
                                "signals": list(_cn["signals"])[:10],
                                "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                            say("中文元数据：" + "/".join(sorted(_cn_upd)))
            except Exception as _cn_e:                           # noqa: BLE001
                # 中文元数据是"锦上添花"，失败不许影响入库；但要留痕（不许静默）。
                _extra_warnings.append(f"中文元数据抽取失败：{type(_cn_e).__name__}")
        except Exception as _e:
            # 判定器自身异常也必须留下**合法值**（I3：任何文档都有 doc_type，
            # unknown 不阻断阅读/检索/翻译/笔记）+ 一条可见 warning（不许静默）。
            meta.setdefault("doc_type", "unknown")
            meta.setdefault("meta_status", "pending")
            _dtw = f"文档类型判定失败：{type(_e).__name__}"
            try:
                meta.setdefault("ingest_warnings", []).append(_dtw)
            except Exception:
                pass
            # R52：这里必须也进 `_extra_warnings` —— 文件末尾会用
            # `_diag["warnings"] + _extra_warnings` **覆盖** `ingest_warnings`，
            # 只写 meta 的那份会被覆盖掉（实测 W-门/回填都看不到"判定失败"）。
            if _dtw not in _extra_warnings:
                _extra_warnings.append(_dtw)
        # 第四十四轮 A5i：**重新导入不许把作者"写空"**。
        # 现场（2026-11-25 实测 48 篇）：DB 里作者齐全、`meta.json` 却变成 `authors: []` +
        # `authors_source: ""` —— 说明有路径用"本次导入算出来的空作者"覆盖了既有值
        # （`/Author` 缺失的 PDF 每次都会算出空）。这里写盘前与既有文件合并：
        # 新值为空、旧值非空 ⇒ 保留旧值（`authors`/`authors_source` 一并保留）。
        try:
            if meta_path.is_file():
                _old = json.loads(meta_path.read_text(encoding="utf-8")) or {}
                if not (meta.get("authors") or []) and (_old.get("authors") or []):
                    meta["authors"] = _old["authors"]
                    if _old.get("authors_source"):
                        meta["authors_source"] = _old["authors_source"]
        except Exception:
            pass
        # 可见告警合并：标题/作者清洗、meta 损坏重建、中文元数据失败都进同一个列表
        # （`ingest_diagnosis` 的诊断 warning 在前，附加 warning 去重后追加）。
        try:
            _seen_warn = set(_diag["warnings"])
            meta["ingest_warnings"] = list(_diag["warnings"]) + [
                w for w in _extra_warnings if w not in _seen_warn]
        except Exception:
            pass
        F.atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
    except Exception:
        pass
    # v1.31.0（第 30 轮）：**收尾时刷一次 DB 的 meta 快照**。
    # `classify_all(write_meta=True)` 会在 `ensure_document_row` **之后**改写 meta.json 的
    # `taxonomy`，于是 `documents.meta_json` 停在旧快照 → `qa tails` 的 T7 报"meta_json 与
    # meta.json 不一致"（实测 2026-11-13：12 篇新导入全部命中）。快照必须与文件同源。
    try:
        from labs_rag import index as _idx_tail
        _idx_tail.ensure_document_row(settings, doc_id)
    except Exception:
        pass
    # v1.47.0（B2-01）：把**本篇**的 doc_type/meta_status 落到 `documents` 两列。
    # 两道写点、语义不同（都在本函数收尾，只写新入库这一篇；存量 1466 篇保持 NULL）：
    #   ① `ensure_document_row`（上一个 try）已从 meta.json 恢复整行、含这两列；
    #   ② 这里再 UPDATE 一次是**防御性兜底**：ensure 抛异常/该行由更早路径写入时仍然对齐；
    #      迁移未跑（旧库直连）会因缺列失败 → 静默跳过，不阻塞导入（I3）。
    try:
        _conn_dt = store.connect(settings)
        try:
            _conn_dt.execute("UPDATE documents SET doc_type=?, meta_status=? WHERE doc_id=?",
                             (meta.get("doc_type"), meta.get("meta_status"), doc_id))
            _conn_dt.commit()
        finally:
            _conn_dt.close()
    except Exception:
        pass
    return {"ok": bool(_diag["ok"]), "partial": bool(_diag["partial"]),
            "doc_id": doc_id, "title": title, "arxiv": ax,
            "chunks": n_chunks, "note": note_path, "translated_pages": pages_translated,
            # r48 P2-A：失败页显式汇总（旧实现一页失败就"翻译中断"，前面翻好的也跟着丢）
            "translate_failed_pages": translate_failed,
            # v1.47.0（B3-03 / MC05-H6）：顺序不变量 + 补译的可观测结果
            # （两阶段时翻译还没跑 ⇒ 全空/0，由增强任务的结果给终值）
            "terms_status": _terms_status, "terms_error": _terms_error,
            "stale_pages": _stale_pages, "retranslated": _retranslated,
            # r48 P2-A：两阶段。`phase="quick"` 时笔记/翻译未执行，`enhance` 是补跑参数；
            # `phase="full"` 是旧同步语义（默认）。`timings` 是**内置**分步计时（直调也拿得到）。
            "phase": "quick" if _two_phase else "full",
            "enhance": ({"note": note if note in ("tldr", "full") else "none",
                         "translate": bool(translate), "target": target}
                        if _two_phase else None),
            "timings": list(_timings),
            "total_s": round(time.time() - _t_start, 2),
            "pdf": str(target_pdf), "taxonomy": tax_hint,
            "warnings": _diag["warnings"] + _extra_warnings, "meta_incomplete": _diag["meta_incomplete"],
            "taxonomy_missing": _diag["taxonomy_missing"], "title_ok": _diag["title_ok"],
            "meta_source": meta.get("meta_source") or meta_source,
            "error": (_diag["error"] or None),
            "moved_from": (tax_moved or {}).get("from"), "proposals": proposals,
            # v1.27.0（S4）：重复入库要能被前端**弹窗提醒**（旧实现静默 enrich）
            "duplicate": _duplicate_info(settings, duplicate_of) if duplicate_of else None}


def _duplicate_info(settings: Settings, doc_id: str) -> dict:
    """库里那一条的摘要信息（给"已在库中"弹窗用）。"""
    out = {"doc_id": doc_id, "title": "", "domain": "", "added": "",
           "has_note": False, "has_pdf": False}
    try:
        conn = store.connect(settings)
        try:
            r = conn.execute(
                "SELECT doc_id, title, domain, added, has_note, has_pdf FROM documents WHERE doc_id=?",
                (doc_id,)).fetchone()
        finally:
            conn.close()
        if r:
            out.update({k: r[k] for k in ("doc_id", "title", "domain", "added")})
            out["has_note"] = bool(r["has_note"])
            out["has_pdf"] = bool(r["has_pdf"])
    except Exception:
        pass
    if not out["title"]:
        try:
            d, pid = F.split_doc_id(doc_id)
            mp = settings.papers_dir / d / pid / "meta.json"
            if mp.is_file():
                m = json.loads(mp.read_text(encoding="utf-8"))
                out["title"] = str(m.get("title") or "")
                out["added"] = str(m.get("added") or out["added"])
        except Exception:
            pass
    return out


def check_duplicates(settings: Settings, *, arxiv: list[str] | None = None,
                     files: list[str] | None = None) -> list[dict]:
    """重复入库**预检**（v1.27.0 S4）：不落盘、不改库，只回答"这条在不在库里"。

    `files` 只按**文件名里的 arXiv 号**识别（不在预检阶段解析 PDF，避免上传前长时间等待）；
    识别不到就标 `unknown=True`，导入后再由返回值里的 `duplicate` 兜底提示。
    """
    items: list[dict] = []
    for ax in (arxiv or []):
        key = str(ax or "").strip()
        if not key:
            continue
        axn = (ARXIV_RE.search(key) or [None, key])[1] if ARXIV_RE.search(key) else key
        have = _existing_doc(settings, axn)
        items.append({"key": key, "arxiv": axn, "duplicate": bool(have),
                      "info": _duplicate_info(settings, have) if have else None,
                      "unknown": False})
    for name in (files or []):
        nm = str(name or "")
        m = ARXIV_RE.search(nm)
        if not m:
            items.append({"key": nm, "arxiv": "", "duplicate": False, "info": None,
                          "unknown": True})
            continue
        axn = m.group(1)
        have = _existing_doc(settings, axn)
        items.append({"key": nm, "arxiv": axn, "duplicate": bool(have),
                      "info": _duplicate_info(settings, have) if have else None,
                      "unknown": False})
    return items


_UNSET = object()


def ingest_diagnosis(meta: dict, tax_row=_UNSET, *, stem: str = "",
                     has_pdf: bool = True, chunks: int = 0) -> dict:
    """入库"半成品"体检（v1.26.0）：判**元数据是否可信、分类行是否落地**。

    背景（真 bug，W52 首跑抓到）：`import_arxiv` 只要下到 PDF、切出 chunks 就返回 `ok=True`，
    但实测有论文 arXiv 元数据没取到 —— `title` 变成 `"M"`、`doc_tax` 没有行，
    用户看到的是一篇标题为 "M"、没有分类的"已入库"文献。
    所以这里把判据拆成两层：
      · **硬缺陷（`ok=False`）**：标题不可信 / 分类行缺失 / 分类未落位（有行但 status 非法）；
      · **软缺陷（只记 warning）**：缺作者 / 标题偏短（8–15 字）；
      · `partial=True` 表示"文件与块都在、但元数据或分类要人工补" —— 前端据此显示「待补元数据」，
        而不是二元的"成功/失败"。
    `tax_row` 传 `_UNSET` 表示"调用方不检查分类"（只体检元数据）。
    """
    m = meta or {}
    title = str(m.get("title") or "").strip()
    # R52：占位/模板串（如 "Conference title, upper and lower case…"）同样算"标题不可信"，
    # 否则它会被当成合法标题一路写进 meta_status=confirmed。
    _title_ok = title_ok(title, stem) and not _tf_is_placeholder(title)
    _auth_missing = not (m.get("authors") or [])
    hard: list[str] = []
    soft: list[str] = []
    if not _title_ok:
        hard.append(f"标题不可信（{title!r}）")
    elif len(title) < 15:
        soft.append(f"标题偏短（{len(title)} 字）")
    if _auth_missing:
        soft.append("缺作者")
    # v1.39.1（第三十九轮 B39）：精读笔记失败是**软缺陷**——不翻 ok（文献本身可用），
    # 但必须出现在 `warnings` 里，否则前端看到的是一句"导入成功"，打开却没有精读笔记。
    if m.get("note_error"):
        soft.append(f"精读笔记生成失败：{str(m['note_error'])[:120]}")
    # F-08：分类器自己报的"疑似误判"进软缺陷（不翻 ok，只提示；用户可开严格模式）
    _tax_warn = ((m.get("tax") or {}).get("warnings") or []) if isinstance(m.get("tax"), dict) else []
    for _w in list(_tax_warn)[:3]:
        soft.append(f"分类提示：{str(_w)[:140]}")
    tax_missing = False
    tax_unplaced = False
    if tax_row is not _UNSET:
        if tax_row is None:
            tax_missing = True
            hard.append("分类行缺失（doc_tax 无记录）")
        else:
            status = str((tax_row or {}).get("status") or "")
            topic = (tax_row or {}).get("topic")
            if not topic and status not in ("unclassified", "pending_topic"):
                tax_unplaced = True
                hard.append(f"分类未落位（status={status or '空'}）")
    ok = not hard
    return {"ok": ok, "partial": (not ok) and bool(has_pdf) and int(chunks) > 0,
            "title_ok": _title_ok, "authors_missing": _auth_missing,
            "taxonomy_missing": tax_missing, "tax_unplaced": tax_unplaced,
            # "元数据待补"= 标题/作者任一有问题（分类缺失另有 taxonomy_missing 标记）
            "meta_incomplete": (not _title_ok) or _auth_missing,
            "warnings": hard + soft, "hard": hard, "soft": soft,
            "error": "；".join(hard)}


def ingest_warnings(meta: dict, tax_row=_UNSET) -> list[str]:
    """兼容旧名：返回 `ingest_diagnosis()["warnings"]`（元数据 + 分类）。"""
    return list(ingest_diagnosis(meta, tax_row)["warnings"])


def import_arxiv(settings: Settings, arxiv_id: str, *, domain: str = "model-perf",
                 note: str = "tldr", translate: bool = False, target: str = "zh",
                 abstract_hint: str = "", title_hint: str = "",
                 authors_hint: list[str] | None = None,
                 progress=None, fetch_meta: bool = True,
                 should_stop=None, two_phase: bool | None = None) -> dict:
    """按 arXiv 号导入：下载 PDF 到 `data/import/incoming/`，再走 import_pdf。

    v1.26.0（R25-①）：**先取 arXiv 元数据再入库**。调用方没给 `title_hint/abstract_hint`
    （CLI、脚本、直接调用）时，旧实现只能靠 PDF 首页猜标题 —— 实测 `2406.02539` 会猜成 `"M"`。
    现在按 cache → API → abs 页 三档取；三档全失败才退回 PDF 解析，并由 `import_pdf` 记 `ok=False`。
    """
    import urllib.request
    say = progress or (lambda msg: None)
    ax = (ARXIV_RE.search(arxiv_id) or [None, arxiv_id])[1] if ARXIV_RE.search(arxiv_id) else arxiv_id.strip()
    ax = ax.split("v")[0] if re.fullmatch(r"\d{4}\.\d{4,5}v\d+", ax) else ax
    inc = settings.data_dir / "import" / "incoming"
    inc.mkdir(parents=True, exist_ok=True)
    pdf = inc / f"{ax}.pdf"
    if not pdf.is_file():
        say(f"下载 arXiv:{ax}")
        url = f"https://arxiv.org/pdf/{ax}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r, pdf.open("wb") as f:  # noqa: S310
                shutil.copyfileobj(r, f)
        except Exception as e:
            return {"ok": False, "error": f"下载失败：{type(e).__name__}: {e}"}
    meta_hint: dict = {}
    meta_src = ""
    # v1.35.0（第 34 轮·A3）**根因修复**。旧条件 `not (title_hint and abstract_hint)`
    # 把「要不要取元数据」错绑在「标题/摘要够不够」上：前端"每日推荐"入库时**必带**标题与
    # 摘要（v1.20.0 为了让它们参与分类），于是这个分支永远不执行 → `authors_hint` 恒空 →
    # 入库写 `authors: []`。实测 2026-11 的 61 篇 UI 导入里 60 篇没有作者，就是这个耦合 bug。
    # 现在按**字段**判断：标题/摘要/作者**任一**缺失就去取（缓存命中几乎零成本）；
    # 取回来的字段逐项 override，调用方给的 hint 仍然优先。
    if fetch_meta and not (title_hint and abstract_hint and authors_hint):
        say("取 arXiv 元数据")
        meta_hint, meta_src = fetch_arxiv_meta(settings, ax)
        if meta_src:
            say(f"元数据来源：{meta_src}")
        else:
            say("元数据取不到（API 与 abs 页均失败）：将按 PDF 首页解析并标「元数据待补」")
    return import_pdf(settings, pdf, domain=domain, note=note, translate=translate,
                      target=target,
                      abstract_hint=abstract_hint or str(meta_hint.get("abstract") or ""),
                      title_hint=title_hint or str(meta_hint.get("title") or ""),
                      authors_hint=list(authors_hint or meta_hint.get("authors") or []),
                      year_hint=meta_hint.get("year"),
                      meta_source=meta_src, progress=say, should_stop=should_stop,
                      two_phase=two_phase)
