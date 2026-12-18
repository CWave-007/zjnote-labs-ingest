"""zip / 目录入库：复用 v0.1 的 `scripts/ingest_daily.py`（四桶 + 日报吸收 + arXiv 限流），
入库完成后只把**新增的文档**交给 v1.0 的索引器补索引。

为什么要薄封装而不是重写：
  v0.1 那条流水线是 20+ 轮实战磨出来的（arXiv 429 退避、_vN 多版本选择、🗑️ 排除清单、
  日报/周报/月报吸收、可回放 plan）。重写只会丢细节；这里只需要给它接上 v1.0 的索引与文档模型。

用法：
    zjnote ingest zip --zip "new/每日文献检索与精读汇总_2026-10-24 18_42_06.zip" --brief --on-dup enrich
    zjnote ingest zip --zip X.zip --dry-run
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from labs_core.config import Settings
from labs_core import store


def _legacy_dir(settings: Settings) -> Path:
    return settings.library_root / "scripts"


def _doc_ids(settings: Settings) -> set[str]:
    conn = store.connect(settings)
    try:
        return {r[0] for r in conn.execute("SELECT doc_id FROM documents").fetchall()}
    finally:
        conn.close()


def run(settings: Settings, *, zip_path: str | None = None, dir_path: str | None = None,
        date: str | None = None, brief: bool = True, on_dup: str = "enrich",
        dry_run: bool = False, index_new: bool = True, timeout: int = 3600) -> dict:
    legacy = _legacy_dir(settings) / "ingest_daily.py"
    if not legacy.exists():
        return {"ok": False, "error": f"找不到 v0.1 入库脚本：{legacy}",
                "hint": "该脚本属 v0.1 冻结面；若已移入 archive/，请改用它或手工入库"}
    before = _doc_ids(settings)
    cmd = [sys.executable, str(legacy)]
    if zip_path:
        cmd += ["--zip", str(Path(zip_path).expanduser().resolve())]
    elif dir_path:
        cmd += ["--dir", str(Path(dir_path).expanduser().resolve())]
    else:
        return {"ok": False, "error": "需要 --zip 或 --dir"}
    if date:
        cmd += ["--date", date]
    if brief:
        cmd += ["--brief"]
    if on_dup in ("skip", "enrich"):
        cmd += ["--on-dup", on_dup]
    if dry_run:
        cmd += ["--dry-run"]
    cmd += ["--no-index"]          # 索引交给 v1.0

    env = dict(os.environ)
    env["PYTHONPATH"] = str(_legacy_dir(settings)) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(cmd, cwd=str(_legacy_dir(settings)), env=env,
                          capture_output=True, text=True, timeout=timeout)
    tail = (proc.stdout or "").strip().splitlines()[-25:]
    result = {"ok": proc.returncode == 0, "returncode": proc.returncode,
              "legacy_stdout_tail": tail,
              "legacy_stderr_tail": (proc.stderr or "").strip().splitlines()[-10:],
              "dry_run": dry_run}
    if dry_run or proc.returncode != 0:
        return result

    after = _doc_ids(settings)
    new_ids = sorted(after - before)
    result["new_docs"] = new_ids
    result["new_count"] = len(new_ids)

    if index_new and new_ids:
        from labs_rag import index as index_mod
        try:
            st = index_mod.index_documents(settings, new_ids, workers=3)
            result["index"] = {k: v for k, v in st.items() if k != "warnings"}
        except Exception as e:
            result["index_error"] = f"{type(e).__name__}: {e}"

    # 顺带把日报/周报/月报归档目录记一笔（v0.1 已写入 notes/reports/）
    rep = settings.library_root / "notes" / "reports"
    result["reports_dir"] = str(rep)
    plan = settings.library_root / "notes" / "reports" / ".survey_trigger.json"
    if plan.exists():
        try:
            result["survey_trigger"] = json.loads(plan.read_text(encoding="utf-8"))[-1]
        except Exception:
            pass
    return result
