"""用户笔记：SQLite 为主存，`papers/<d>/<id>/annotations.md` 为可读镜像（双向同步）。

为什么双写：SQLite 可被删除重建，而"我的标注"是不可再生的（它不在任何论文里）。
文件镜像让用户能直接用 Obsidian/编辑器改，也不会因为删库而丢。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store


def new_id() -> str:
    return hashlib.sha1(f"{time.time_ns()}".encode()).hexdigest()[:12]


def create(settings: Settings, *, doc_id: str, content: str, kind: str = "note",
           page: int | None = None, char_start: int | None = None,
           char_end: int | None = None, quote: str | None = None,
           rects: list[dict] | None = None, tags: list[str] | None = None,
           origin: str = "user", conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or store.connect(settings)
    store.migrate(settings, conn)
    try:
        nid = new_id()
        now = store.now()
        kind = "excerpt" if kind == "excerpt" else "note"
        conn.execute(
            "INSERT INTO notes(note_id, doc_id, kind, content, quote, page, char_start, char_end,"
            " rects_json, tags_json, origin, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (nid, doc_id, kind, content, quote, page, char_start, char_end,
             json.dumps(rects or [], ensure_ascii=False),
             json.dumps(tags or [], ensure_ascii=False), origin, now, now))
        conn.commit()
        sync_md(settings, doc_id, conn=conn)
        index_notes(settings, conn=conn, doc_id=doc_id)
        return get(settings, nid, conn=conn) or {}
    finally:
        if own:
            conn.close()


def update(settings: Settings, note_id: str, **fields) -> dict | None:
    allowed = {"content", "quote", "tags_json", "kind", "page", "char_start", "char_end", "rects_json"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return get(settings, note_id)
    sets.append("updated_at=?")
    args.append(store.now())
    conn = store.connect(settings)
    try:
        conn.execute(f"UPDATE notes SET {', '.join(sets)} WHERE note_id=?", args + [note_id])
        conn.commit()
        row = get(settings, note_id, conn=conn)
        if row and row.get("doc_id"):
            sync_md(settings, row["doc_id"], conn=conn)
            index_notes(settings, conn=conn, doc_id=row["doc_id"])
        return row
    finally:
        conn.close()


def delete(settings: Settings, note_id: str) -> bool:
    conn = store.connect(settings)
    try:
        row = get(settings, note_id, conn=conn)
        cur = conn.execute("DELETE FROM notes WHERE note_id=?", (note_id,))
        conn.commit()
        if row and row.get("doc_id"):
            sync_md(settings, row["doc_id"], conn=conn)
            index_notes(settings, conn=conn, doc_id=row["doc_id"])
        return cur.rowcount > 0
    finally:
        conn.close()


def get(settings: Settings, note_id: str, conn: sqlite3.Connection | None = None) -> dict | None:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        row = conn.execute("SELECT * FROM notes WHERE note_id=?", (note_id,)).fetchone()
        return _row(row) if row else None
    finally:
        if own:
            conn.close()


def list_notes(settings: Settings, *, doc_id: str | None = None, kind: str | None = None,
               limit: int = 200, conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        q = "SELECT * FROM notes"
        where, args = [], []
        if doc_id:
            where.append("doc_id=?"); args.append(doc_id)
        if kind:
            where.append("kind=?"); args.append(kind)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [_row(r) for r in conn.execute(q, args).fetchall()]
    finally:
        if own:
            conn.close()


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("rects_json", "tags_json"):
        try:
            d[k.replace("_json", "")] = json.loads(d.get(k) or "[]")
        except Exception:
            d[k.replace("_json", "")] = []
        d.pop(k, None)
    return d


# ---------------------------------------------------------------------------
# md 镜像
# ---------------------------------------------------------------------------

def sync_md(settings: Settings, doc_id: str, conn: sqlite3.Connection | None = None) -> str:
    """把该论文的笔记写成 annotations.md（保留文件里非 zjnote 区段的内容）。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        domain, pid = F.split_doc_id(doc_id)
        pdir = F.paper_dir(settings, domain, pid)
        if not pdir.is_dir():
            return ""
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM notes WHERE doc_id=? ORDER BY created_at", (doc_id,)).fetchall()]
        block = F.render_annotations(rows)
        path = pdir / "annotations.md"
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        if F.ANNO_BEGIN in old and F.ANNO_END in old:
            head = old.split(F.ANNO_BEGIN, 1)[0]
        else:
            head = (old + "\n\n") if old.strip() else ""
        F.atomic_write(path, head + block)
        return str(path)
    finally:
        if own:
            conn.close()


def import_md(settings: Settings, doc_id: str, conn: sqlite3.Connection | None = None) -> dict:
    """从 annotations.md 回读（用户手改后同步）。以 note_id 对齐；缺 id 视为新笔记。"""
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        domain, pid = F.split_doc_id(doc_id)
        path = F.paper_dir(settings, domain, pid) / "annotations.md"
        if not path.exists():
            return {"doc_id": doc_id, "added": 0, "updated": 0, "removed": 0}
        entries = F.parse_annotations(path.read_text(encoding="utf-8"))
        existing = {r["note_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM notes WHERE doc_id=?", (doc_id,)).fetchall()}
        added = updated = 0
        seen = set()
        for e in entries:
            nid = e.get("note_id") or ""
            content = (e.get("content") or "").strip()
            if not content:
                continue
            if nid and nid in existing:
                seen.add(nid)
                if content != (existing[nid]["content"] or "").strip():
                    conn.execute("UPDATE notes SET content=?, quote=?, updated_at=? WHERE note_id=?",
                                 (content, e.get("quote") or existing[nid]["quote"],
                                  store.now(), nid))
                    updated += 1
            else:
                nid = nid or new_id()
                conn.execute(
                    "INSERT OR REPLACE INTO notes(note_id, doc_id, kind, content, quote, page,"
                    " created_at, updated_at, origin) VALUES(?,?,?,?,?,?,?,?,?)",
                    (nid, doc_id, e.get("kind", "note"), content, e.get("quote"),
                     e.get("page"), e.get("created_at") or store.now(), store.now(), "user"))
                added += 1
        removed = 0
        for nid in existing:
            if nid not in seen:
                conn.execute("DELETE FROM notes WHERE note_id=?", (nid,))
                removed += 1
        conn.commit()
        index_notes(settings, conn=conn, doc_id=doc_id)
        return {"doc_id": doc_id, "added": added, "updated": updated, "removed": removed}
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# 入索引（笔记必须可被问答检索）
# ---------------------------------------------------------------------------

def index_notes(settings: Settings, conn: sqlite3.Connection | None = None,
                doc_id: str | None = None) -> int:
    own = conn is None
    conn = conn or store.connect(settings)
    try:
        q = "SELECT * FROM notes"
        args: list = []
        if doc_id:
            q += " WHERE doc_id=?"
            args.append(doc_id)
        rows = conn.execute(q, args).fetchall()
        n = 0
        for r in rows:
            st = "excerpt" if r["kind"] == "excerpt" else "note_user"
            text = (r["content"] or "").strip()
            if r["quote"]:
                text = f"{r['quote']}\n\n{text}".strip()
            if not text:
                continue
            cid = hashlib.sha1(f"note|{r['note_id']}|{text[:64]}".encode()).hexdigest()
            conn.execute(
                "INSERT OR REPLACE INTO chunks(chunk_id, doc_id, source_path, page, char_start,"
                " char_end, kind, source_type, heading, text) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (cid, r["doc_id"], f"notes/{r['note_id']}", r["page"] or 0,
                 r["char_start"] or 0, r["char_end"] or 0, "user_note", st,
                 "我的笔记", text))
            n += 1
        conn.commit()          # FTS 由 0002 迁移的触发器增量同步，无需整表 rebuild
        return n
    finally:
        if own:
            conn.close()
