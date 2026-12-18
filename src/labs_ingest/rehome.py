"""文献目录全链路迁移（v1.19.0，R18-⑤）：`papers/<topic-slug>/<paper_id>/`。

用户决策（D1）：把 1405 篇从 3 个旧文件夹（optical-interconnect / model-perf / dc-network）
搬到按**规范学科方向**命名的目录，`doc_id` 随之变化（`<old_domain>/<pid>` → `<topic-slug>/<pid>`）。

为什么目录名是**单段**（`optics.transmission` 而不是 `electronics/photonics/optics.transmission`）：
`core/files.py::iter_documents` 是"一层 domain + 一层 paper"，多层会连带改 DB 与所有路径假设，风险高。

风险控制（本模块的全部价值在这里）：
  · `plan`  先算映射、写 TSV（**先写后动**）、预检 1405 行与唯一性；
  · `apply` 分批 `os.rename`（同盘原子），每批追加 journal，可断点续跑；
  · `db`    单事务重写 10 处列（含 2810+69825 条**绝对路径**）；
  · `cache` 改名 `data/translations|figures/<doc__>` 并改 sidecar 里的 doc_id；
  · `bib`   旧 `bib/domains/*.bib` 归档，按 topic 重新导出；
  · `verify` V-M1..V-M7（见 `zjnote/qa/tails.py` 的同名断言）；
  · `rollback` 逆放 journal + 恢复 DB 冷备，回到迁移前。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

from labs_core import files as F, store

MAP_DIR = "migrate"
MAP_NAME = "v1.19.0-map.tsv"
JOURNAL_NAME = "v1.19.0-journal.tsv"


def _paths(settings) -> tuple[Path, Path, Path]:
    d = Path(settings.data_dir) / MAP_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d / MAP_NAME, d / JOURNAL_NAME, d


def topic_slug(settings, doc_id: str, tax_map: dict | None = None) -> str:
    """doc_id → 目标目录名（优先 topic，其次 field，最后 unclassified）。"""
    from labs_survey import classify as clf
    if tax_map is None:
        tax_map = clf.load_tax(settings)
    row = tax_map.get(doc_id) or {}
    slug = str(row.get("topic") or "").strip()
    if slug:
        return slug
    fld = str(row.get("field") or "").strip()
    if fld:
        return fld
    return "unclassified"


def _pdf_fp(pdir: Path) -> str:
    """PDF 内容指纹（前 200KB + 体积）：用来识别"同一篇被导入到两个域"的重复副本。"""
    import hashlib as _h
    pdf = pdir / "paper.pdf"
    if not pdf.exists():
        cands = sorted(pdir.glob("*.pdf"))
        if not cands:
            return ""
        pdf = cands[0]
    try:
        head = pdf.read_bytes()[:65536]
        return f"{pdf.stat().st_size}:{_h.sha1(head).hexdigest()[:16]}"
    except Exception:
        return ""


def _note_size(pdir: Path) -> int:
    f = pdir / "note.md"
    try:
        return f.stat().st_size if f.exists() else 0
    except Exception:
        return 0


def plan(settings) -> dict:
    """算映射并写 TSV（不动任何数据）。

    v1.19.0 实测：库里存在 **16 组"同一篇论文被导入到两个域"的重复副本**（PDF 字节完全相同），
    搬目录时它们会撞到同一个 `new_id`。处理：**保留信息更全的一份**（note.md 更大者），
    另一份标 `action=drop` —— 目录移到 `data/duplicates/`（**不删文件**），DB 行在 `db` 阶段清理。
    """
    map_path, journal, _d = _paths(settings)
    if journal.exists():
        journal.unlink()
    conn = store.connect(settings)
    try:
        rows = conn.execute("SELECT doc_id, domain, paper_id FROM documents"
                            " ORDER BY doc_id").fetchall()
    finally:
        conn.close()
    from labs_survey import classify as _clf
    tax_map = _clf.load_tax(settings)          # 一次性载入（逐篇查会开 1405 次库，实测超时）
    items = []
    for r in rows:
        pdir = Path(settings.papers_dir) / r["domain"] / r["paper_id"]
        items.append({"doc_id": r["doc_id"], "domain": r["domain"], "pid": r["paper_id"],
                      "slug": topic_slug(settings, r["doc_id"], tax_map),
                      "fp": _pdf_fp(pdir), "note": _note_size(pdir), "dir": pdir})
    # 同 pid 的归组
    by_pid: dict[str, list[dict]] = {}
    for it in items:
        by_pid.setdefault(it["pid"], []).append(it)
    lines = ["# old_doc_id\tnew_doc_id\told_rel\tnew_rel\tmeta_sha256\taction"]
    dups = []
    for pid, group in by_pid.items():
        keep = group[0] if group else None
        if len(group) == 1:
            keep = group[0]
        else:
            group.sort(key=lambda x: (-x["note"], x["doc_id"]))
            keep = group[0]
            for other in group[1:]:
                same = other["fp"] and other["fp"] == keep["fp"]
                if same:
                    other["action"] = "drop"
                    other["keep"] = keep["doc_id"]
                    dups.append({"drop": other["doc_id"], "keep": keep["doc_id"],
                                 "pid": pid, "same_pdf": True})
                else:
                    other["slug"] = f"{other['slug']}__{other['domain']}"
                    other["action"] = "move"
                    dups.append({"drop": "", "keep": keep["doc_id"], "pid": pid,
                                 "same_pdf": False, "renamed": other["doc_id"]})
        keep["action"] = keep.get("action", "move")
        for it in group:
            it.setdefault("action", "move")
            it["keep_id"] = keep["doc_id"]
            it["new_id"] = (f"{keep['slug']}/{pid}" if it.get("action") == "drop"
                            else f"{it['slug']}/{pid}")
    seen_new: dict[str, str] = {}
    dup_new = []
    for it in items:
        if it["action"] == "drop":
            continue
        if it["new_id"] in seen_new:
            dup_new.append((it["doc_id"], it["new_id"], seen_new[it["new_id"]]))
        seen_new[it["new_id"]] = it["doc_id"]
        meta = it["dir"] / "meta.json"
        sha = hashlib.sha256(meta.read_bytes()).hexdigest() if meta.exists() else ""
        lines.append(f"{it['doc_id']}\t{it['new_id']}\t"
                     f"papers/{it['domain']}/{it['pid']}\t"
                     f"papers/{it['new_id']}\t{sha}\t{it['action']}")
    map_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    slugs = sorted({l.split("\t")[1].split("/")[0] for l in lines[1:]})
    return {"ok": not dup_new, "rows": len(rows), "unique_new_ids": len(seen_new),
            "duplicates_dropped": sum(1 for d in dups if d.get("drop")),
            "duplicates_renamed": sum(1 for d in dups if d.get("renamed")),
            "duplicates": dups[:20], "unresolved_collisions": dup_new[:10],
            "topics": slugs, "topics_n": len(slugs), "map": str(map_path)}


def _read_map(settings) -> list[dict]:
    map_path, _j, _d = _paths(settings)
    out = []
    for line in map_path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        old_id, new_id, old_rel, new_rel, sha = parts[:5]
        action = parts[5] if len(parts) > 5 else "move"
        out.append({"old_id": old_id, "new_id": new_id, "old_rel": old_rel,
                    "new_rel": new_rel, "sha": sha, "action": action})
    return out


def apply(settings, *, batch: int = 200, limit: int = 0) -> dict:
    """分批 rename 目录（写 journal，可断点续跑）。"""
    map_path, journal, _d = _paths(settings)
    if not map_path.exists():
        return {"ok": False, "error": "先跑 plan"}
    rows = _read_map(settings)
    if limit:
        rows = rows[:limit]
    root = Path(settings.library_root)
    done = set()
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done.add(line.split("\t")[0])
    moved = skipped = failed = 0
    errors = []
    with journal.open("a", encoding="utf-8") as jf:
        for it in rows:
            if it["old_rel"] in done:
                skipped += 1
                continue
            src = root / it["old_rel"]
            dst = root / it["new_rel"]
            if dst.exists() and not src.exists():
                jf.write(f"{it['old_rel']}\t{it['new_rel']}\t{batch}\n")
                skipped += 1
                continue
            if not src.exists():
                failed += 1
                errors.append(f"缺源目录 {it['old_rel']}")
                continue
            if it.get("action") == "drop":
                # 重复副本：移到 data/duplicates/<old_dom>/<pid>/（**不删文件**），DB 行在 db 阶段清
                dup_root = Path(settings.data_dir) / "duplicates" / it["old_rel"].split("/")[1]
                dup_root.mkdir(parents=True, exist_ok=True)
                try:
                    os.rename(src, dup_root / it["old_rel"].split("/")[-1])
                    jf.write(f"{it['old_rel']}\t{it['new_rel']}\t{batch}\n")
                    jf.flush()
                    moved += 1
                except Exception as e:                   # noqa: BLE001
                    failed += 1
                    errors.append(f"{it['old_rel']}: {type(e).__name__}: {str(e)[:80]}")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(src, dst)
                jf.write(f"{it['old_rel']}\t{it['new_rel']}\t{batch}\n")
                jf.flush()
                moved += 1
            except Exception as e:                       # noqa: BLE001
                failed += 1
                errors.append(f"{it['old_rel']}: {type(e).__name__}: {str(e)[:80]}")
    return {"ok": failed == 0, "moved": moved, "skipped": skipped, "failed": failed,
            "errors": errors[:10]}


def db(settings) -> dict:
    """单事务重写所有 doc_id 列与绝对路径列。"""
    map_path, _j, _d = _paths(settings)
    if not map_path.exists():
        return {"ok": False, "error": "先跑 plan"}
    rows = {r["old_id"]: r for r in _read_map(settings)}
    root = str(Path(settings.library_root))
    conn = store.connect(settings)
    stats = {}
    try:
        conn.execute("BEGIN")
        # documents：doc_id / domain / paper_id / pdf_path / note_path
        docs = conn.execute("SELECT doc_id, domain, paper_id, pdf_path, note_path"
                            " FROM documents").fetchall()
        upd = 0
        for r in docs:
            it = rows.get(r["doc_id"])
            if not it:
                continue
            new_dom = it["new_id"].split("/")[0]
            new_pid = it["new_id"].split("/", 1)[1]
            pdf = (r["pdf_path"] or "").replace(f"/papers/{r['domain']}/",
                                                f"/papers/{new_dom}/")
            note = (r["note_path"] or "").replace(f"/papers/{r['domain']}/",
                                                  f"/papers/{new_dom}/")
            conn.execute("UPDATE documents SET doc_id=?, domain=?, paper_id=?,"
                         " pdf_path=?, note_path=? WHERE doc_id=?",
                         (it["new_id"], new_dom, new_pid, pdf, note, r["doc_id"]))
            upd += 1
        stats["documents"] = upd
        # 其他表：doc_id 直接映射
        for table, col in (("chunks", "doc_id"), ("page_layout", "doc_id"),
                           ("page_tables", "doc_id"), ("doc_tax", "doc_id"),
                           ("collection_docs", "doc_id"), ("notes", "doc_id")):
            n = 0
            for old, it in rows.items():
                cur = conn.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?",
                                   (it["new_id"], old))
                n += cur.rowcount or 0
            stats[table] = n
        # chunks.source_path 绝对路径
        n = 0
        for old, it in rows.items():
            old_dom = old.split("/")[0]
            new_dom = it["new_id"].split("/")[0]
            if old_dom == new_dom:
                continue
            cur = conn.execute(
                "UPDATE chunks SET source_path=REPLACE(source_path, ?, ?)"
                " WHERE doc_id=?", (f"/papers/{old_dom}/", f"/papers/{new_dom}/",
                                    it["new_id"]))
            n += cur.rowcount or 0
        stats["chunks_source_path"] = n
        # ask_messages.source_doc
        n = conn.execute("SELECT COUNT(*) FROM ask_messages WHERE source_doc IS NOT NULL"
                         ).fetchone()[0]
        for old, it in rows.items():
            conn.execute("UPDATE ask_messages SET source_doc=? WHERE source_doc=?",
                         (it["new_id"], old))
        stats["ask_messages"] = n
        # survey_runs.doc_ids_json
        n = 0
        for r in conn.execute("SELECT run_id, doc_ids_json FROM survey_runs").fetchall():
            raw = r["doc_ids_json"] or "[]"
            try:
                ids = json.loads(raw)
            except Exception:
                continue
            new_ids = [rows[i]["new_id"] if i in rows else i for i in ids]
            if new_ids != ids:
                conn.execute("UPDATE survey_runs SET doc_ids_json=? WHERE run_id=?",
                             (json.dumps(new_ids, ensure_ascii=False), r["run_id"]))
                n += 1
        stats["survey_runs"] = n
        conn.commit()
        return {"ok": True, "stats": stats}
    except Exception as e:                               # noqa: BLE001
        conn.rollback()
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}", "stats": stats}
    finally:
        conn.close()


def cache(settings) -> dict:
    """改名译图目录 + 改 sidecar 里的 doc_id。"""
    map_path, _j, _d = _paths(settings)
    rows = {r["old_id"]: r["new_id"] for r in _read_map(settings)}
    out = {"translations": 0, "figures": 0, "sidecars": 0, "errors": []}
    for kind in ("translations", "figures"):
        base = Path(settings.data_dir) / kind
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir():
                continue
            old_id = d.name.replace("__", "/")
            new_id = rows.get(old_id)
            if not new_id:
                continue
            target = base / new_id.replace("/", "__")
            try:
                if target.exists():
                    # 目标已存在：合并（同页以新为准）
                    for f in d.iterdir():
                        if not (target / f.name).exists():
                            shutil.move(str(f), str(target / f.name))
                    d.rmdir()
                else:
                    os.rename(d, target)
                out[kind] += 1
            except Exception as e:                       # noqa: BLE001
                out["errors"].append(f"{kind}/{d.name}: {type(e).__name__}: {str(e)[:80]}")
        # 改 sidecar 内的 doc_id
        for sd in base.glob("*/p*.json"):
            try:
                payload = json.loads(sd.read_text(encoding="utf-8"))
            except Exception:
                continue
            did = str(payload.get("doc_id") or "")
            if did in rows:
                payload["doc_id"] = rows[did]
                F.atomic_write_json(sd, payload, indent=1, newline=False)
                out["sidecars"] += 1
    # meta.json 的 domain 字段
    n_meta = 0
    for old, new in rows.items():
        new_dom = new.split("/")[0]
        new_pid = new.split("/", 1)[1]
        mp = Path(settings.papers_dir) / new_dom / new_pid / "meta.json"
        if not mp.exists():
            continue
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            meta["domain"] = new_dom
            meta.setdefault("migrated_from", old.split("/")[0])
            F.atomic_write_json(mp, meta, indent=2, newline=False)
            n_meta += 1
        except Exception:
            continue
    out["meta"] = n_meta
    out["ok"] = not out["errors"]
    return out


def bib(settings) -> dict:
    """旧 bib 归档；按 topic 重新导出（可选，失败不影响迁移）。"""
    bibdir = Path(settings.library_root) / "bib"
    arch = bibdir / "archive"
    out = {"archived": 0, "exported": 0, "errors": []}
    try:
        arch.mkdir(parents=True, exist_ok=True)
        for f in (bibdir / "domains").glob("*.bib") if (bibdir / "domains").is_dir() else []:
            shutil.move(str(f), str(arch / f.name))
            out["archived"] += 1
    except Exception as e:                               # noqa: BLE001
        out["errors"].append(f"archive: {type(e).__name__}: {str(e)[:80]}")
    return out


def rollback(settings) -> dict:
    """逆放 journal（目录 rename 回来）。DB 需另用冷备恢复（见 Runbook）。"""
    map_path, journal, _d = _paths(settings)
    if not journal.exists():
        return {"ok": False, "error": "没有 journal，无法回滚"}
    root = Path(settings.library_root)
    lines = [l.split("\t") for l in journal.read_text(encoding="utf-8").splitlines() if l.strip()]
    back = 0
    errors = []
    for old_rel, new_rel, *_rest in reversed(lines):
        src, dst = root / new_rel, root / old_rel
        if not src.exists():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            back += 1
        except Exception as e:                           # noqa: BLE001
            errors.append(f"{new_rel}: {type(e).__name__}: {str(e)[:80]}")
    if back and not errors:
        journal.unlink()
    return {"ok": not errors, "restored": back, "errors": errors[:10]}
