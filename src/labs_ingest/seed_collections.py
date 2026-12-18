"""兼容垫片（v1.54.0）：实现已迁至 `labs_core.seed_collections`。

原因：`rag.index` 与 `survey.slices` 需要导入种子分类（`col--demo`），而 `labs-ingest`
本身依赖 rag/survey；把实现放 ingest 会形成 `rag/survey → ingest → rag/survey` 的循环依赖
（`opensource/build_repos.py` 契约检查报"未声明的上行引用"）。种子分类只依赖 config/core，
迁到 core 后依赖方向单向：ingest/rag/survey/app → core。本模块仅保留旧导入路径兼容。
"""
from labs_core import seed_collections  # noqa: F401,F403,E402
