"""入库流水线（元数据核验 / 笔记生成 / 四桶 / 修复）（labs_ingest）。

从乱名 PDF/ZIP/Zotero 导出到"可检索的库内文档"：文件名解析、元数据核验 （Crossref/arXiv）、作者与标题清洗、笔记生成、分桶落盘、去重与修复。含用户笔记同步。

由 opensource/build_repos.py 从主仓生成，请勿手改；改主仓或 repos.yml 后重跑。
"""
__version__ = "1.54.0"
