"""精读笔记生成：PDF 前几页 → 结构化 8 小节 note.md。

纪律：
  · 只写 `papers/<d>/<id>/note.md`，不动 meta.json 的用户字段；
  · 正文片段没覆盖的信息写"（原文片段未覆盖）"，禁止编数字；
  · 已有 note 且非 force → 跳过（断点续跑友好）；
  · **只刷新机器生成的小节**（TL;DR/核心贡献/方法/结果/存疑与局限/可复用点/引用块），
    其余小节（`与我的方向的关系`、`我的批注`、`日报视角（来源：…）` 等**非生成清单内**的）
    逐字保留——用户手改过的内容不许被模型重写（v1.19.0，R18-⑤ D4 / W49）。
"""
from __future__ import annotations

import re
import time

from labs_core.config import Settings
from labs_core import files as F
from labs_llm import budget, prompts

MAX_PDF_CHARS = 12000

# 机器生成（会被重写）的小节名（比较时去掉标点/空格并转小写，故 `TL;DR` 与 `tldr` 等价）
GEN_SECTIONS = ("tldr", "核心贡献", "方法", "结果", "存疑与局限", "可复用点", "引用块")

_HEAD_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.M)


def _norm_title(title: str) -> str:
    """标题归一：去首尾空白与尾部全/半角冒号（历史笔记里有 `## 结果  ` 这种尾随空格）。"""
    return re.sub(r"[\s:：]+$", "", (title or "").strip())


def _key(title: str) -> str:
    """比对小节的键：去掉所有标点与空白、转小写（`TL;DR` → `tldr`）。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", _norm_title(title).lower())


_GEN_KEYS = frozenset(_key(x) for x in GEN_SECTIONS)


def is_generated(title: str) -> bool:
    return _key(title) in _GEN_KEYS


def _body_of(text: str) -> str:
    """去掉 YAML front-matter，只留正文。"""
    if not text.startswith("---"):
        return text
    parts = text.split("---", 2)
    return parts[2] if len(parts) >= 3 else text


def split_sections(body: str) -> list[tuple[str, str]]:
    """按 `## ` 切分正文 → [(归一标题, 原始块文本)]。

    块文本包含标题行本身；保留小节必须**逐字**（含标题里原有的尾随空格），
    因此这里不做任何规范化，标题归一值只用于比对。
    """
    marks = list(_HEAD_RE.finditer(body))
    out: list[tuple[str, str]] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        out.append((_norm_title(m.group(1)), body[m.start():end].rstrip("\n")))
    return out


def keep_blocks(note_text: str) -> list[tuple[str, str]]:
    """取出必须逐字保留的小节块（生成清单之外的都算）。"""
    return [(t, blk) for t, blk in split_sections(_body_of(note_text)) if not is_generated(t)]


def merge_preserved(new_text: str, old_text: str) -> str:
    """把旧笔记里"非生成"小节按原位塞回新笔记（同标题就地替换，缺则追加到末尾）。"""
    keep = keep_blocks(old_text)
    if not keep:
        return new_text
    news = split_sections(new_text)
    blocks = [blk for _, blk in news]
    where = {t: i for i, (t, _) in enumerate(news)}
    tail: list[str] = []
    for title, blk in keep:
        if title in where:
            blocks[where[title]] = blk            # 就地保留（位置不变，内容逐字不变）
        elif blk not in tail:
            tail.append(blk)                      # 新笔记里没有这一节 → 补到末尾
    return "\n\n".join(b.strip("\n") for b in blocks + tail).strip() + "\n"


_POOL = None
_POOL_LOCK = __import__("threading").Lock()


def _pool():
    """**共享**一个抽取线程池（v1.19.0 第 9 轮修）。

    旧写法每个 doc 建一个 `ThreadPoolExecutor` 再 `shutdown(wait=False)`：超时的任务线程
    **不会被回收**，批量刷新几十篇后线程数暴涨、GIL 抖动，整批从 20 篇/分退化到 0 篇/分
    （实测两个 chunk 各卡 10 分钟且 0 完成）。改成进程内共享小池后恢复线性速度。
    """
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="pdfhead")
        return _POOL


def pdf_head(settings: Settings, doc_id: str, *, pages: int = 3, timeout: int = 60) -> str:
    """取前 N 页文本（pdfplumber 版，免费）。

    v1.19.0 第 9 轮补：**单篇硬超时**。真实语料里有病理 PDF（字体表损坏/超长绘图），
    `extract_text()` 会无限期卡住——批量刷新时表现为"整块 40 篇 10 分钟不动"（实测两次）。
    用单线程池 + `result(timeout)` 兜住：超时返回空串（走"仅元数据保守概述"分支），
    批次继续（线程会泄漏一个，但比整批停摆好）。
    """
    domain, pid = F.split_doc_id(doc_id)
    pdf = F.pdf_path(settings, domain, pid)
    if not pdf:
        return ""

    def _extract() -> str:
        import pdfplumber

        chunks = []
        try:
            with pdfplumber.open(str(pdf)) as doc:
                for page in doc.pages[:pages]:
                    t = page.extract_text() or ""
                    if t:
                        chunks.append(t)
        except Exception:
            return ""
        return ("\n".join(chunks))[:MAX_PDF_CHARS]

    from concurrent.futures import TimeoutError as _TE
    try:
        return _pool().submit(_extract).result(timeout=timeout)
    except _TE:
        return ""
    except Exception:
        return ""


def render_front(meta: dict) -> str:
    tags = meta.get("tags") or []
    if isinstance(tags, list):
        tags = ", ".join(str(t) for t in tags)
    arr = meta.get("authors") or []
    if isinstance(arr, list):
        arr = ", ".join(str(a) for a in arr[:6])
    return (
        "---\n"
        f"id: {meta.get('id','')}\n"
        f"title: {meta.get('title','')}\n"
        f"domain: {meta.get('domain','')}\n"
        f"authors: {arr}\n"
        f"year: {meta.get('year','')}\n"
        f"venue: {meta.get('venue','')}\n"
        f"bibkey: {meta.get('bibkey','')}\n"
        f"doi: {meta.get('doi','')}\n"
        f"tags: [{tags}]\n"
        f"updated: {time.strftime('%Y-%m-%d')}\n"
        "source: zjnote.ingest\n"
        "---\n\n"
    )


def generate_note(settings: Settings, doc_id: str, *, force: bool = False,
                  index: bool = True) -> dict:
    domain, pid = F.split_doc_id(doc_id)
    pdir = F.paper_dir(settings, domain, pid)
    meta = F.load_json(pdir / "meta.json", {}) or {}
    if not meta:
        return {"doc_id": doc_id, "status": "no_meta"}
    note_path = pdir / "note.md"
    if note_path.exists() and not force:
        return {"doc_id": doc_id, "status": "skip（已存在，--force 可重写）",
                "path": str(note_path)}

    from labs_llm.client import LLM
    body = pdf_head(settings, doc_id)
    with LLM(settings) as llm:
        try:
            budget.require(settings, llm.conn)
            prompt = prompts.get("NOTE_GEN").format(
                title=meta.get("title", ""), authors=meta.get("authors", ""),
                venue=meta.get("venue", ""), year=meta.get("year", ""),
                body=body or "（未能抽取正文，请仅基于元数据保守概述）")
            res = llm.chat("notes_gen", [{"role": "user", "content": prompt}],
                           prompt_version=prompts.version_of("NOTE_GEN"),
                           cache_meta={"doc": doc_id})
            text = res.text.strip()
        except budget.BudgetExceeded as e:
            return {"doc_id": doc_id, "status": f"budget: {e.reason}"}
        except Exception as e:
            return {"doc_id": doc_id, "status": f"error: {type(e).__name__}: {str(e)[:160]}"}

    text = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", text).strip()
    # 用户手改过的小节（与我的方向的关系/我的批注/日报视角…）逐字保留，只刷新机器小节
    kept = 0
    if note_path.exists():
        try:
            old = note_path.read_text(encoding="utf-8", errors="replace")
            kept = len(keep_blocks(old))
            text = merge_preserved(text, old).rstrip("\n")
        except Exception:
            kept = 0
    F.atomic_write(note_path, render_front(meta) + text + "\n")
    # 只重建这一篇的块（整库重建会让批量生成慢两个数量级）；批量时可关掉以免抢 DB 锁
    if index:
        from labs_rag import index as index_mod
        index_mod.index_document(settings, doc_id)
    return {"doc_id": doc_id, "status": "written", "path": str(note_path),
            "chars": len(text), "kept_sections": kept}


def regen_batch(settings: Settings, doc_ids: list[str], *, workers: int = 5,
                index: bool = False) -> dict:
    """批量（重）生成笔记：同进程 + 线程池并发。

    比"每篇起一个 CLI 进程"快一个数量级（省掉解释器启动与 pdfplumber 重复导入）。
    """
    from concurrent.futures import ThreadPoolExecutor

    stats: dict[str, int] = {}
    failures: list[dict] = []

    def one(did: str) -> tuple[str, dict]:
        try:
            r = generate_note(settings, did, force=True, index=False)
        except Exception as e:
            return did, {"status": f"error: {type(e).__name__}: {str(e)[:120]}"}
        return did, r

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i, (did, r) in enumerate(ex.map(one, doc_ids), start=1):
            st = str(r.get("status", "?"))
            key = st.split(":")[0]
            stats[key] = stats.get(key, 0) + 1
            if key not in ("written", "skip（已存在，--force 可重写）"):
                failures.append({"doc_id": did, "status": st})
            if i % 20 == 0:
                print(f"  [{time.strftime('%H:%M:%S')}] {i}/{len(doc_ids)} 成功 {stats.get('written', 0)}",
                      flush=True)
    if index:
        from labs_rag import index as index_mod
        for did in doc_ids:
            try:
                index_mod.index_document(settings, did)
            except Exception:
                pass
    return {"total": len(doc_ids), "stats": stats, "failures": failures[:30]}
