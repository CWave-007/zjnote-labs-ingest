"""单篇改分类 → 移目录（v1.20.0，R19-③）。

为什么需要：导入路径先用"标题 + 摘要"给一个方向（决定落盘目录），入库后
`classify_all` 用"标题 + 首页正文"再算一次（写 `doc_tax`）。两者可能不一致
（实测 2505.19409：目录 `optics.sensing` vs doc_tax `ml.efficiency`），
而 v1.19.0 已经把"**目录名 = 学科方向**"定为全库不变量，不能又漂回去。

做法（与 v1.19 迁移同一套动作，但只针对一篇）：移动 `papers/<old>/<pid>` →
`papers/<new>/<pid>`，同步 `meta.json.domain`、`documents`（doc_id/domain/native_ref/
pdf_path/note_path）、`chunks`（doc_id/source_path）、`page_layout`、`page_tables`、
`doc_tax`、`collection_docs`、以及 `data/figures|translations/<doc__>` 缓存目录。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store


def _db_move(settings: Settings, old_doc_id: str, new_doc_id: str, new_domain: str,
             src: Path, dst: Path) -> None:
    """把索引里所有 `old_doc_id` 改指到 `new_doc_id`（**一个事务**，带锁重试）。

    为什么单独抽出来（第四十五轮 P2 现场事故）：旧实现把这几条 UPDATE 散在
    `move_paper` 里，`database is locked` 一抛，**目录已经改了、库里没改** ⇒
    文献变成"打不开"（`ml.efficiency/fea-based-…` 两篇就是这么废掉的）。
    现在统一走 `BEGIN IMMEDIATE` + 重试，失败也只回滚事务，调用方还能把目录改回去。
    """
    import time as _t
    conn = store.connect(settings)
    try:
        last = None
        for attempt in range(20):
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE chunks SET doc_id=? WHERE doc_id=?", (new_doc_id, old_doc_id))
                conn.execute("UPDATE chunks SET source_path=REPLACE(source_path, ?, ?)"
                             " WHERE source_path LIKE ?", (str(src), str(dst), str(src) + "%"))
                for tbl in ("page_layout", "page_tables", "doc_tax", "collection_docs", "notes"):
                    try:
                        conn.execute(f"UPDATE {tbl} SET doc_id=? WHERE doc_id=?",
                                     (new_doc_id, old_doc_id))
                    except sqlite3.Error:
                        pass
                # F-07 的根因之一：旧实现无条件把 pdf_path 写成 `<新目录>/paper.pdf`，
                # 于是"只有元数据+笔记、没有 PDF"的文献在库里凭空多出一个不存在的 pdf_path
                # → 之后任何"校验 pdf 存在"的逻辑都会失败。这里按**真实文件**写，没有就留空。
                _pid = new_doc_id.split("/", 1)[1]
                _real_pdf = F.pdf_path(settings, new_domain, _pid)
                cur = conn.execute(
                    "UPDATE documents SET doc_id=?, domain=?, native_ref=?, pdf_path=?, note_path=?"
                    " WHERE doc_id=?",
                    (new_doc_id, new_domain, str(dst), str(_real_pdf) if _real_pdf else "",
                     str(dst / "note.md") if (dst / "note.md").exists() else "", old_doc_id))
                if cur.rowcount != 1:
                    raise sqlite3.IntegrityError(f"documents 更新影响 {cur.rowcount} 行")
                conn.commit()
                return
            except sqlite3.OperationalError as e:      # 锁 / 忙
                last = e
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                _t.sleep(min(1.0 + attempt * 0.5, 4.0))
            except sqlite3.Error as e:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
        raise sqlite3.OperationalError(f"database is locked（重试 20 次仍失败：{last}）")
    finally:
        conn.close()


def move_paper(settings: Settings, old_doc_id: str, new_domain: str) -> dict:
    """把一篇文献迁到另一个方向（目录 + meta + 侧车目录 + 全部索引表 + doc_id）。

    **失败必须不留半套**（第四十五轮现场事故）：
    目录改名在前、索引更新在后；如果索引更新失败（实测：并发跑门禁/重抽时
    `database is locked`），现在会**把目录名改回去**，并把错误如实返回，
    调用方（`classify.set_manual`）据此中止后续写 `doc_tax` —— 文献保持原样、仍可打开。
    """
    old_domain, pid = F.split_doc_id(old_doc_id)
    new_domain = str(new_domain or "").strip().strip("/")
    if not new_domain or new_domain == old_domain:
        return {"ok": True, "doc_id": old_doc_id, "moved": False}
    src = F.paper_dir(settings, old_domain, pid)
    dst = F.paper_dir(settings, new_domain, pid)
    if not src.is_dir():
        return {"ok": False, "error": f"源目录不存在：{src}"}
    if dst.exists():
        return {"ok": False, "error": f"目标已存在：{dst}"}
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 迁移前先记下"这篇文献原本声不声明 PDF"：`_db_move` 之后 pdf_path 会被改写，
    # 再拿它判断就永远为真（F-07 实测踩过）。
    orig_pdf_declared = False
    try:
        _c0 = store.connect(settings)
        try:
            _r0 = _c0.execute("SELECT pdf_path FROM documents WHERE doc_id=?",
                              (old_doc_id,)).fetchone()
        finally:
            _c0.close()
        orig_pdf_declared = bool(str(_r0["pdf_path"] or "")) if _r0 else False
    except Exception:
        orig_pdf_declared = False
    src.rename(dst)
    new_doc_id = F.doc_id(new_domain, pid)

    # ---- 回滚（F-04）----
    # 旧实现只把**目录**改名回去：索引已经 commit 过，于是 DB 指向新 doc_id/新路径、
    # 文件却在旧目录 → "文献打不开"（第四十六轮 F-04 实测复现）。
    # 现在：目录 + meta（逐字节）+ 侧车目录 + 索引 **全部**撤销；任何一步撤不掉都如实报错，
    # 不再假装 `rolled_back: True`。
    mp = dst / "meta.json"
    orig_meta: bytes | None = mp.read_bytes() if mp.is_file() else None

    def _rollback(reason: str, *, undo_db: bool = False) -> dict:
        errs: list[str] = []
        for base in ("figures", "translations"):
            a = Path(settings.data_dir) / base / old_doc_id.replace("/", "__")
            b = Path(settings.data_dir) / base / new_doc_id.replace("/", "__")
            if b.is_dir() and not a.exists():
                try:
                    b.rename(a)
                except Exception as e:                          # noqa: BLE001
                    errs.append(f"侧车目录 {base}: {type(e).__name__}")
        if orig_meta is not None:
            try:
                F.atomic_write(mp, orig_meta.decode("utf-8"))
            except Exception as e:                              # noqa: BLE001
                errs.append(f"meta 还原: {type(e).__name__}")
        if dst.is_dir() and not src.exists():
            try:
                dst.rename(src)
            except Exception as e:                              # noqa: BLE001
                errs.append(f"目录还原: {type(e).__name__}")
        if undo_db:
            restored = False
            for _ in range(2):
                try:
                    _db_move(settings, new_doc_id, old_doc_id, old_domain, dst, src)
                    restored = True
                    break
                except Exception as e:                          # noqa: BLE001
                    errs.append(f"索引还原: {type(e).__name__}: {e}")
            if not restored:
                return {"ok": False, "rolled_back": False,
                        "error": f"{reason}；索引回滚失败，需人工修复（DB 仍指向 {new_doc_id}）："
                                 + "；".join(errs)}
        if errs:
            return {"ok": False, "rolled_back": False,
                    "error": f"{reason}；回滚不完整：" + "；".join(errs)}
        return {"ok": False, "error": reason, "rolled_back": True}

    # meta.json.domain（F-12：原子写；字节与旧实现一致 = indent 1 + 末尾换行）
    try:
        import json
        meta = json.loads(orig_meta.decode("utf-8")) if orig_meta is not None else {}
        meta["domain"] = new_domain
        if orig_meta is not None:
            F.atomic_write_json(mp, meta, indent=1, newline=True)
    except Exception:
        pass
    # 缓存目录
    for base in ("figures", "translations"):
        a = Path(settings.data_dir) / base / old_doc_id.replace("/", "__")
        b = Path(settings.data_dir) / base / new_doc_id.replace("/", "__")
        if a.is_dir() and not b.exists():
            try:
                a.rename(b)
            except Exception:
                pass
    # 索引（失败 ⇒ 目录改回去，不留半套）
    try:
        _db_move(settings, old_doc_id, new_doc_id, new_domain, src, dst)
    except Exception as e:                                     # noqa: BLE001
        # 索引事务已被 `_db_move` 自己回滚（没有半套），这里只需把 FS 侧撤干净
        return _rollback(f"索引更新失败（已回滚，文献仍可打开）：{type(e).__name__}: {e}")
    # 后置校验（F-07：位置前移到"改侧车内容"之前，缩小回滚面）
    # 旧判据是"库里的 pdf_path 必须是一个存在的文件"，于是**只有元数据+笔记、没有 PDF 的库**
    # 跨方向改分类必然失败并触发回滚（第四十六轮实测）。新判据分两条：
    #   ① 目录里必须有 meta.json（真源在，就还能打开）；
    #   ② 只有 documents **声明了** pdf_path 时，才要求真的能找到 PDF
    #      （用 `F.pdf_path` 按 meta 的 `pdf` 字段/glob 判定，而不是死认 "paper.pdf"）。
    try:
        conn = store.connect(settings)
        try:
            row = conn.execute("SELECT pdf_path FROM documents WHERE doc_id=?",
                               (new_doc_id,)).fetchone()
        finally:
            conn.close()
        if not mp.is_file():
            return _rollback("迁移后 meta.json 不存在（已回滚）", undo_db=True)
        if orig_pdf_declared and F.pdf_path(settings, new_domain, pid) is None:
            return _rollback("迁移后声明了 pdf 但找不到文件（已回滚）", undo_db=True)
    except Exception as e:                                     # noqa: BLE001
        return _rollback(f"迁移后校验失败（已回滚）：{type(e).__name__}", undo_db=True)

    # ===== 第四十五轮：侧车**文件内**的 doc_id 也要改 =====
    # 现场（`ee.drives/fea-based-… p2/p3`）：目录改名后文件里的 `doc_id` 还是旧值，
    # `qa tails` T10 按文件内 doc_id 报"stats 与内容不一致"，而且任何人按 doc_id 反查都会错。
    try:
        import json as _json
        for base in ("figures", "translations"):
            d0 = Path(settings.data_dir) / base / new_doc_id.replace("/", "__")
            if not d0.is_dir():
                continue
            for f in d0.glob("*.json"):
                try:
                    obj = _json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(obj, dict) and str(obj.get("doc_id") or "") == old_doc_id:
                    obj["doc_id"] = new_doc_id
                    tmp = f.with_suffix(f.suffix + ".tmp")
                    tmp.write_text(_json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
                    tmp.replace(f)
    except Exception:
        pass
    return {"ok": True, "doc_id": new_doc_id, "moved": True, "from": old_doc_id,
            "to_dir": str(dst)}
