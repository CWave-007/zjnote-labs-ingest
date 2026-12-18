# labs-ingest — 入库流水线（PDF/arXiv/Zotero → 元数据/分类/笔记/修复/迁移）

> 把乱名 PDF、arXiv 号、ZIP/目录或 Zotero 导出变成"可检索、可引用、可复核"的库内文档：
> 标题/作者清洗、外部元数据核验、分类落库、目录迁移、精读笔记、用户笔记双向同步、健康检查与修复。
> 结论永远是可读诊断，不静默成功；元数据宁缺勿错。

- **版本**：`1.54.0`（与主仓 zjnote 同号）｜**包名**：`labs_ingest`（25 个模块，约 1.0 万行）
- **依赖**：`labs-core/llm/reading/rag/taxonomy/survey/bibverify`（均 `==1.54.0`）、`pdfplumber>=0.11`、`requests>=2.31`
- **Python**：≥3.11｜**许可**：MIT

## 1. 定位：在 zjnote 里的位置

| 关系 | 说明 |
|---|---|
| 主仓来源 | `zjnote/ingest/` + `zjnote/notes/`（`seed_collections.py` 已迁至 `labs-core`，这里仅留兼容 shim） |
| 分层位置 | L2 入库；依赖阅读（译文/术语）、检索（建索引）、分类（`labs-survey`/`labs-taxonomy`）、核验（`labs-bibverify`）与 LLM |
| 谁依赖它 | 主仓 API/CLI（导入、修复、迁移、元数据回填、笔记）；其它子仓不依赖它 |
| 独立安装能做什么 | `import_pdf/import_arxiv` 全链路入库；Zotero CSL-JSON/BibTeX 导入；标题/作者/中文元数据清洗；分类落库与单篇改分类搬家；笔记生成与 `annotations.md` 同步；库健康检查/修复/删除/全库目录迁移 |
| 独立安装不做什么 | 不提供 HTTP/前端/任务队列；不实现 PDF 版面解析与检索；不实现分类算法与门类树（分别在 `labs-reading`/`labs-rag`/`labs-taxonomy`） |

## 2. 开源参考与依据

### 2.1 导入来源与外部格式（据代码实现）

| 来源/格式 | 代码中的处理 | 依据/说明 |
|---|---|---|
| **PDF** | `pdfplumber` 读首页/元数据；`pdf_preflight()` 只判"能打开、有页"（不判文本层，扫描件仍可入库） | `import_.py`；坏件在创建任何目录/库行之前拒绝 |
| **arXiv API + abs 页** | `fetch_arxiv_meta()` 按 `cache → API(Atom) → abs 页 citation_* meta` 三档取元数据；`import_arxiv()` 下载 `arxiv.org/pdf/<id>` 至 `data/import/incoming/` | `import_.py`；元数据缓存 30 天，只缓存成功结果；API 失败进冷却后走 abs 页 |
| **Zotero → CSL-JSON** | `zotero.parse_csl_json()`：`title/author(family/given)/issued.container-title/DOI/type` 等 | Zotero 的「导出 → CSL JSON」格式；**只做文件导入**，不做 Local API / `zotero.sqlite` |
| **Zotero → BibTeX** | `zotero.parse_bibtex()`：轻量解析 `@type{key, field={…}}`，支持嵌套花括号与引号 | 不依赖第三方 BibTeX 库；bibkey 进 `zotero_key` |
| **Crossref REST API** | `crossref.lookup()`：按 DOI 优先，否则标题检索（`query.bibliographic`，标题相似度 <0.9 不采用）；字段含 `container-title/volume/issue/page/publisher/issued/type` | `crossref.py`；只接受服务端明确返回的字段，写 `provenance`，30 天缓存；`authors` 参数保留但当前查询以标题为准 |
| **种子分类** | `<库根>/seed-collections.json`（schema `zjnote-seed-collections/1`）；`labs_ingest.seed_collections` 是 `labs_core.seed_collections` 的 shim | 仅 `collections` 为空时幂等导入，只导真实存在的论文，`ZJNOTE_SEED_COLLECTIONS=0` 可关 |
| **分类树与标准映射** | 分类规则在 `labs_taxonomy`；标准映射（GB/T 13745-2009、教育部 2022 目录、arXiv、ACM CCS 2012 等）在 `taxonomy.yaml` 的 `standards/mapping_policy` | `taxonomy.yaml` 明确声明：映射是**近似映射、非官方认定**（`mapping_policy.disclaimer`）；映射不参与分类打分 |

**版权/许可边界**：本仓不内联第三方代码；`pdfplumber`、`requests` 等依赖各自许可见 `NOTICE`。Zotero 导入只导元数据
（`pdf_missing=True`），不假装有附件；`rollback()` 只删 `source="zotero-import"` 且仍无 PDF/译文的条目。

### 2.2 分类、清洗与核验的分工（重要：活跃路径）

- **分类**：`labs_survey.classify`（同一份主仓 `ingest/classify.py`）负责 `classify_all()` 与 `set_manual()`：
  导入预分类只喂 `title` + `abstract_hint`；入库后再用首页正文（`page_layout.lines_json`）与 note 文本重算，
  `cats` 传空（arXiv 类目加分在当前路径未启用）；置信度 `<0.5` 落 `unclassified`；`source='manual'` 不覆盖；
  默认不重派已有方向的论文（`force=True` 才改派）；`set_manual()` 在目标方向与目录不同时调用
  `labs_taxonomy.relocate.move_paper()` 搬目录并重写索引。*本仓保留 `classify.py` 同源副本，但入库路径
  实际通过 `labs_survey` 导入*（`import_.py`/`zotero.py`/`rehome.py`）。
- **元数据核验/清洗**：`import_.py` 在分类前调用 `labs_bibverify.verify_record()`；`metadata.py` 负责
  异常标题清洗（URL 百分号编码/哈希后缀/扩展名/空白）、噪声作者清理、CNKI/万方学位论文版式抽取
  （`学位授予单位/指导教师/中图分类号` → `publisher/degree/advisor/isbn`，只填空）；`doctype.py` 判
  `paper/thesis/book/report/slides/unknown` 与 `meta_status`。*本仓保留 `bibverify/authors/titlefix/arxivmeta`
  同源副本，活跃路径统一从 `labs-bibverify` 导入*。
- **年份**：`year.normalize_year()` 是年份单一真源（arXiv ID/DOI 提交年、PDF 证据、Crossref、`bib` 年），
  抽不到就留空，不用"今年"兜底（`import_.py` 注释）。
- **受控 LLM 抽取**：`extract_llm.extract_fields()` 默认关闭；开启时每个值必须是首页原文子串
  （纯数字字段要求整词命中），否则丢弃并记入 `dropped`（`enrich(use_llm=True)`）。
- **分类树文件定位**：`labs_ingest.taxonomy` 是主仓同源快照，仍按 `zjnote/data/taxonomy.yaml` 约定找文件；
  独立安装请直接用 `labs-taxonomy`（随包携带 `data/taxonomy.yaml`）。

### 2.3 笔记与文档类型

- **精读笔记**（`notes_gen.py`）：前几页文本 → 结构化 `note.md`（TL;DR/核心贡献/方法/结果/存疑与局限/可复用点等）；
  只重写 `GEN_SECTIONS` 内的小节，用户手写小节（`与我的方向的关系`、批注等）经 `keep_blocks`/`merge_preserved`
  逐字保留；正文未覆盖的信息写"（原文片段未覆盖）"，不编造数字。
- **用户笔记**（`notes/service.py`）：SQLite `notes` 表为主存，`papers/<d>/<id>/annotations.md` 为可读镜像；
  `sync_md()` 写镜像并保留文件里非 zjnote 区段，`import_md()` 按 `note_id` 回读（缺 id 视为新笔记、
  文件中消失的笔记会被删除），并同步进检索块（`index_notes`）。文件以 `<!-- zjnote:notes:begin/end -->`
  与 `note_id` 注释标记（`labs-core.files` 提供渲染/解析）。
- **文档类型**：`doctype.detect_for_doc()` 先查 `page_layout` 首页/次页文本，再回退有限 PDF 探测；
  判不准给 `unknown` + `pending`，不阻断阅读/检索/翻译/笔记（`meta_status` 口径）。

### 2.4 去重、迁移、修复与删除

- **去重**：`import_pdf` 对同一 arXiv 复用既有 `doc_id`（按 enrich 更新，不另建）；非 arXiv 用
  `slug(title) + sha1(前 64KB)[:6]` 做稳定 id（标题不可信时用文件名 stem）；`check_duplicates()`
  只读预检（文件只按文件名里的 arXiv 号识别，不解析 PDF），返回 `unknown` 标记；导入返回 `duplicate` 摘要。
  Zotero 三档去重：DOI → arXiv → 规范化标题**精确键**（`_norm_title`：去标点/小写/截断 120 字符；
  `zotero.py` 模块 docstring 写到的 0.92 相似度阈值并未在代码中实现，以实际逻辑为准）。
- **单篇迁移**（`relocate.move_paper`）：`BEGIN IMMEDIATE` + 重试 20 次的单事务改写 `chunks/page_layout/
  page_tables/doc_tax/collection_docs/notes/documents`，同步移动目录、meta、侧车目录与侧车文件内 `doc_id`；
  失败回滚目录/meta 字节/侧车/索引，回滚不完整会如实报错。
- **全库迁移**（`rehome.py`）：`plan`（写 TSV）→ `apply`（分批 rename + journal，可断点续跑）→ `db`（单事务重写
  doc_id 与绝对路径列）→ `cache`/`bib`；`rollback` 逆放 journal（DB 需用冷备恢复，见模块 docstring）。
- **健康与修复**（`repair.py`）：`probe_pdf` 判页数/截断/HTML；`health` 更新 `documents.has_pdf` 并把体检摘要
  写入 `settings.pdf_health`（按"能否解析出页"判可用，`%%EOF` 仅作提示）；`repair` 默认 dry-run，从 arXiv
  重下并用 `pdfplumber` 验证后才替换；**不删原始文件**，坏件改名 `paper.pdf.corrupt-<ts>`；`repair_local`
  用本地源修复。孤儿目录可用 `orphans()` 只读发现、`register_orphans()` 补登记。
- **删除**（`remove.py`）：`impact()` 只读列出目录、表行、受影响综述切片；`remove()` 彻底删除（含
  `papers/`、`data/{translations,figures,render}`、7 张表），把引用它的 `survey_slices` 标 `stale`，
  并写审计 `data/qa/deleted_papers.jsonl`（只记元信息）；不删 `ask_messages`/`llm_cache`。
  **二次确认不在本函数内**，由上层界面负责。

## 3. 机制与正确性保障

**关键不变量**

1. **坏 PDF 不落库**：`pdf_preflight()` 失败在创建目录/写 meta/建索引之前返回 `rejected`。
2. **结论可读且分层**：`ingest_diagnosis()` 输出 `ok/partial/hard/soft/warnings/error`；标题不可信、
   `doc_tax` 缺失/未落位为硬缺陷；缺作者、标题偏短、笔记失败、分类提示为软缺陷；`ok=False` 时
   `partial=True` 表示"文件与块在、元数据待补"。
3. **元数据不静默覆盖**：`meta.json` 损坏先备份为 `meta.json.corrupt-<ts>` 并从 `documents.meta_json` 快照恢复，
   写 `meta_rebuilt` + warning；重新导入不会把已有作者写空；作者清洗只丢噪声不猜名；`meta_incomplete` 写字段名
   列表（`metadata.meta_incomplete_fields`）；缺字段 `meta_missing` 留空不编造。
4. **分类可审计、可手改**：`doc_tax.source='manual'` 不被自动分类覆盖；`classify_all` 清理文档已不存在的
   陈旧 `doc_tax` 行；改分类搬目录失败中止并回滚，不留下"目录已搬、库未改"的半套。
5. **文件真源、写路径原子**：`meta.json`/`ref.bib`/`annotations.md` 用 `files.atomic_write*`；`ref.bib` 只在
   不存在时写，失败进 `warnings` 不静默吞；`documents.meta_json` 快照与文件在收尾对齐。
6. **两阶段可选**：默认库调用保持同步（`phase="full"`）；Web 入口可用 `two_phase=True`（`phase="quick"`），
   笔记与整篇翻译交给 `enhance_document()`；阶段一不假装已完成（`enhance` 参数随返回体带出）。翻译/提案
   有预算与撤销：`translate_all_pages()` 页级并行（≤4）记失败页；提案默认 90 s 预算；`should_stop()`
   在步骤边界返回 `cancelled`。

**测试证据**：本仓 `tests/test_contract.py` 9 个测试函数，覆盖独立性、arXiv Atom/abs 黄金解析与坏输入、
CSL-JSON/BibTeX 归一、标题碎裂/元数据标题过滤、`ingest_warnings/ingest_diagnosis` 六段诊断、
笔记建/列/读/改/删与 `annotations.md` 落盘；Python 3.14 环境实测 `pytest tests -q` 为 9 passed。
主仓对应测试（主仓 `tests/`）：`test_round30_import.py`、`test_round34_authors.py`、`test_round45_bib.py`、
`test_round51_meta_fallback.py`、`test_round52_import_meta_fallback.py`、`test_round52_meta_placeholder.py`、
`test_round53_meta_edit.py`、`test_round48_import_perf.py`、`test_v150_import_checkpoint.py`、
`test_v150_import_failure.py`、`test_v151_zotero.py`。主仓 `docs/user/architecture.html` 的导入/笔记/真源表
与 `docs/user/classification.md`（分类方法与已知限制）是相关背景。

## 4. 快速开始

```bash
# 从同级源码安装依赖仓（或从索引安装对应包）
pip install -e ../labs-core ../labs-llm ../labs-reading ../labs-rag ../labs-taxonomy ../labs-survey ../labs-bibverify
pip install -e .
python -m labs_ingest --selftest
python -m pytest tests -q      # 9 passed；不联网
```

```python
import os
os.environ["ZJNOTE_HOME"] = "/path/to/your/library"
from labs_core.config import load_settings
from labs_ingest import import_ as ingest

# 纯离线导入：在 <库根>/zjnote.json 写 {"ingest": {"verify": false, "crossref": false}}
s = load_settings()
r = ingest.import_pdf(s, "/tmp/some-paper.pdf", domain="auto", note="none", translate=False)
print(r["ok"], r["partial"], r["doc_id"], r["warnings"], r["error"])
```

- `domain="auto"` 走 `labs-taxonomy` 分类；`note="tldr"|"full"` 需要模型；`translate=True` 需要模型与译文链路。
- 先预检重复：`ingest.check_duplicates(s, arxiv=["2401.00001"], files=["2401.00001.pdf"])`（只读）。
- 从 arXiv 导入：`ingest.import_arxiv(s, "2401.00001", note="none")`（需网络下载 PDF）。
- Zotero 元数据导入：

```python
from labs_ingest import zotero
recs = zotero.parse_csl_json(open("/tmp/zotero-csl.json", encoding="utf-8").read())  # 或 parse_bibtex
out = zotero.import_records(s, recs, domain="auto")   # 只导元数据 + meta-only 索引；pdf_missing=True
print(out["imported"], out["skipped"])
```

- 用户笔记：`from labs_ingest.notes import service as NS; NS.create(s, doc_id=..., content="…")`；
  手改 `annotations.md` 后用 `NS.import_md(s, doc_id)` 回读；`NS.sync_md(s, doc_id)` 重写镜像。
- 清理/修复/迁移入口：`metadata.backfill`、`repair.health/repair`、`rehome.plan/apply`、`relocate.move_paper`、
  `remove.impact/remove`；批量操作前请备份 `papers/` 与 `data/index.sqlite`。

## 5. 依赖与兼容

- **硬依赖**：`labs-core/llm/reading/rag/taxonomy/survey/bibverify`（均 `==1.54.0`）、`pdfplumber>=0.11`、
  `requests>=2.31`；Python ≥3.11。**可选**：`PyYAML>=6`（`labs-ingest[pyyaml]`；不装时 `labs-taxonomy`
  走内置解析）。
- **同号策略**：全部子仓与主仓同为 `1.54.0`；本仓 `src/` 由主仓派生（`.generated.json` 记录源 commit
  与逐文件哈希）；活跃导入/分类/核验路径分别调用 `labs_survey`/`labs_taxonomy`/`labs_bibverify`，
  请以这些仓的接口与测试为准。
- **许可注意**：本仓自身 MIT；硬依赖含 `labs-reading`（AGPL-3.0-or-later，核心依赖 PyMuPDF），
  因此含本仓的组合分发按主仓 `NOTICE` 的 AGPL 组合义务处理。数据布局沿用主仓约定：
  `papers/<domain>/<pid>/`、`data/import/`、`data/audit/`、`data/qa/`、`data/index.sqlite`。

## 6. 边界与非目标

- **不负责**：CLI/HTTP/前端/任务队列（主仓）、PDF 版面与翻译（`labs-reading`）、检索索引（`labs-rag`）、
  分类算法与门类树（`labs-taxonomy`/`labs-survey`）、引用渲染（`labs-core.cite`）。
- **不做**：Zotero Local HTTP API 或 `zotero.sqlite` 读取（只支持文件导出）；无 Key 时生成笔记/翻译；
  `zip_in.py` 的"四桶/日报"逻辑（只是 v0.1 冻结脚本 `library_root/scripts/ingest_daily.py` 的薄封装，
  脚本不存在时返回明确错误）；`authors_llm` 模块（历史不存在，已清理）；`labs_ingest.taxonomy` 的
  独立文件定位（见 §2.2）。
- **已知限制**：`import_pdf` 的元数据核验与 Crossref 补全会联网（可用 `ingest.verify/crossref=false` 关闭）；
  `pdf_preflight` 不判文本层；CNKI/万方中文元数据是版式启发式，只填空不覆盖；标题/作者清洗是保守规则，
  可能漏抽；`rehome.rollback` 只回滚目录，DB 需冷备；`remove()` 不可恢复且不做二次确认；`repair` 只从
  arXiv 重下（无 arXiv 的坏件需 `repair_local` 或人工）；`rehome` 是目录重排迁移工具，不是日常 API；
  `meta.json` 损坏恢复依赖 `documents.meta_json` 快照是否完整。

## 7. 许可与引用

- **本仓许可**：MIT（`LICENSE`，Copyright (c) 2026 zjnote contributors）；运行时依赖许可见 `NOTICE`。
- **组合分发**：硬依赖包含 `labs-reading`（AGPL-3.0-or-later）与 PyMuPDF 组合；组合分发按
  **AGPL-3.0-or-later** 履行义务，详见主仓 `LICENSE`、`LICENSE-AGPL-3.0-or-later.txt`、`NOTICE`、
  `SOURCE-OFFER.md`；本文件不构成法律意见。
- **仓库**：主仓 <https://github.com/CWave-007/zjnote>；本仓
  <https://github.com/CWave-007/zjnote-labs-ingest>。引用见主仓 `CITATION.cff`。
