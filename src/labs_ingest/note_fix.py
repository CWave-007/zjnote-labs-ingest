"""笔记缺口体检与零成本修补。

分级规则（写死，可复算）：
  OK            ≥4 个小节，TL;DR（去噪后）≥40 字，正文 ≥300 字，占位词 <2
  PLACEHOLDER   含 ≥2 个占位标记 或 正文 <300 字
  TLDR_WEAK     TL;DR 去噪后 <40 字，其余尚可
  SECTION_GAP   8 个小节里缺 ≥4 个

处置：
  · PLACEHOLDER / SECTION_GAP → 用 LLM 重生成（`ingest note --force`，另一条链路）
  · TLDR_WEAK → **零成本规则修补**：从该篇已有的「核心贡献 / 方法 / 结果」首句抽一句当 TL;DR，
    不调模型、不引入新信息（所以不会编造）。
"""
from __future__ import annotations

import csv
import json
import re
import shutil
import time
from pathlib import Path

from labs_core.config import Settings
from labs_core import files as F
from labs_core import store
from labs_survey.compile import strip_meta_noise

SECTIONS = ["TL;DR", "核心贡献", "方法", "结果", "与我的方向的关系", "存疑与局限", "可复用点",
            "引用块"]
PLACEHOLDER = ("无法从材料", "请提供完整", "需补充正文", "无法提取", "LLM 调用失败", "占位",
               "材料不足", "待精读后再补", "无料终端")
MIN_TLDR = 40
MIN_BODY = 300


def audit_one(pdir: Path) -> dict:
    nf = pdir / "note.md"
    if not nf.exists():
        return {"status": "NO_NOTE", "chars": 0, "sections": 0, "tldr_len": 0, "ph": 0}
    txt = nf.read_text(encoding="utf-8", errors="replace")
    body = re.sub(r"^---[\s\S]*?---", "", txt, count=1)
    secs = F.note_sections(body)
    have = sum(1 for s in SECTIONS if s in secs)
    tldr = strip_meta_noise(F.clean_section(F.section(body, ["TL;DR", "TLDR"])))
    ph = sum(body.count(p) for p in PLACEHOLDER)
    status = "OK"
    if have < 4:
        status = "SECTION_GAP"
    elif len(tldr) < MIN_TLDR:
        status = "TLDR_WEAK"
    if ph >= 2 or len(body.strip()) < MIN_BODY:
        status = "PLACEHOLDER"
    return {"status": status, "chars": len(body.strip()), "sections": have,
            "tldr_len": len(tldr), "ph": ph}


def audit(settings: Settings, *, write_report: bool = True) -> dict:
    rows = []
    for domain, pdir, meta in F.iter_documents(settings):
        did = F.doc_id(domain, str(meta.get("id") or pdir.name))
        info = audit_one(pdir)
        rows.append({"doc_id": did, "title": str(meta.get("title") or "")[:80],
                     "added": str(meta.get("added") or ""), **info})
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    need = [r for r in rows if r["status"] != "OK"]
    llm_need = [r for r in need if r["status"] in ("PLACEHOLDER", "SECTION_GAP", "NO_NOTE")]
    zero_cost = [r for r in need if r["status"] == "TLDR_WEAK"]

    out = {"total": len(rows), "counts": counts,
           "need": len(need), "llm_need": len(llm_need), "zero_cost_fixable": len(zero_cost),
           # v1.24.0（R23-D）：金额口径删除，改报"预估 token"（按每篇约 6k token 估）。
           "est_tokens": int(len(llm_need) * 6000)}
    if write_report:
        d = settings.library_root / "notes" / "reports"
        d.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d")
        md = d / f"note_gap_{day}.md"
        csvp = d / f"note_gap_{day}.csv"
        md.write_text("\n".join([
            f"# 笔记缺口报告（{day}）", "",
            f"- 论文总数：{len(rows)}",
            f"- 达标（OK）：{counts.get('OK', 0)}",
            f"- 需处置：{len(need)}（LLM 重生 {len(llm_need)} / 零成本规则补 {len(zero_cost)}）",
            f"- 预估 token（LLM 部分）：约 {out['est_tokens']:,}", "",
            "## 分级口径", "",
            "| 级别 | 规则 |", "|---|---|",
            "| OK | ≥4 小节，TL;DR 去噪后 ≥40 字，正文 ≥300 字，占位词 <2 |",
            "| PLACEHOLDER | 含 ≥2 个占位标记 或 正文 <300 字 |",
            "| TLDR_WEAK | TL;DR 去噪后 <40 字，其余尚可（可零成本补） |",
            "| SECTION_GAP | 8 小节里缺 ≥4 个 |", "",
            "## LLM 重生清单（前 60）", "",
            "| 文档 | 级别 | 正文字数 | TL;DR 字数 | 占位词 |", "|---|---|---|---|---|",
            *[f"| `{r['doc_id']}` | {r['status']} | {r['chars']} | {r['tldr_len']} | {r['ph']} |"
              for r in sorted(llm_need, key=lambda x: x["chars"])[:60]],
            "",
        ]), encoding="utf-8")
        with csvp.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        out["report"] = str(md)
        out["csv"] = str(csvp)
        # 供后续批量重生使用
        (d / f"note_gap_{day}.json").write_text(json.dumps(
            {"llm_need": [r["doc_id"] for r in llm_need],
             "zero_cost": [r["doc_id"] for r in zero_cost]},
            ensure_ascii=False, indent=1), encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# 零成本 TL;DR 修补
# ---------------------------------------------------------------------------

def derive_tldr(body: str) -> str:
    """从已有一节里抽一句当 TL;DR——不调模型，因此不可能编造。"""
    for sec in ("核心贡献", "方法", "结果"):
        raw = F.section(body, [sec])
        for line in raw.splitlines():
            line = strip_meta_noise(line)
            line = re.sub(r"^\s*[-*]\s*", "", line).strip()
            if len(line) >= 30:
                return F.clean_section(line, 220)
    # 退路：拿正文第一段
    for para in re.split(r"\n{2,}", strip_meta_noise(body)):
        p = para.strip()
        if len(p) >= 40 and not p.startswith("#"):
            return F.clean_section(p, 220)
    return ""


def fix_tldr(settings: Settings, doc_id: str, *, apply: bool = True) -> dict:
    domain, pid = F.split_doc_id(doc_id)
    pdir = F.paper_dir(settings, domain, pid)
    nf = pdir / "note.md"
    if not nf.exists():
        return {"doc_id": doc_id, "status": "no_note"}
    txt = nf.read_text(encoding="utf-8", errors="replace")
    m = re.match(r"^---\n.*?\n---\n", txt, re.S)
    front, body = (txt[:m.end()], txt[m.end():]) if m else ("", txt)
    new_tldr = derive_tldr(body)
    if len(new_tldr) < MIN_TLDR:
        return {"doc_id": doc_id, "status": "cannot_derive"}
    if not apply:
        return {"doc_id": doc_id, "status": "would_fix", "tldr": new_tldr}
    backup = pdir / f"note.md.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(nf, backup)
    if re.search(r"^##\s*TL;?DR\s*$", body, re.M | re.I):
        body = re.sub(r"(^##\s*TL;?DR\s*$)([\s\S]*?)(?=^##\s|\Z)",
                      lambda mm: mm.group(1) + "\n" + new_tldr + "\n\n", body, count=1,
                      flags=re.M | re.I)
    else:
        body = "\n## TL;DR\n" + new_tldr + "\n\n" + body.lstrip("\n")
    F.atomic_write(nf, front + body)
    return {"doc_id": doc_id, "status": "fixed", "tldr": new_tldr, "backup": str(backup)}


def fix_tldr_batch(settings: Settings, doc_ids: list[str], *, apply: bool = True) -> dict:
    stats: dict[str, int] = {}
    results = []
    for did in doc_ids:
        r = fix_tldr(settings, did, apply=apply)
        stats[r["status"]] = stats.get(r["status"], 0) + 1
        results.append(r)
    # 修完后重建这些篇的索引（只动 note 块）
    if apply:
        from labs_rag import index as index_mod
        for did in doc_ids:
            try:
                index_mod.index_document(settings, did)
            except Exception:
                pass
    return {"stats": stats, "results": results[:20]}
