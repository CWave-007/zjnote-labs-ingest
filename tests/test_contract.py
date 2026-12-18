"""labs-ingest 契约测试：元数据核验（离线可测部分）/ 标题清洗 / Zotero 解析 / 用户笔记。

边界说明：真正联网的 Crossref/arXiv 抓取**不在这里测**（契约测试必须离线可复现）。
这里锁住的是"喂给它一段真实格式的文本/JSON，它必须抽出正确字段"这一层 ——
元数据抽错是入库质量事故的第一现场（用户第 44 轮原话："作者块都是缺失或者异常的"）。

黄金值来源：主仓 zjnote v1.44.28 在同样输入上的实测输出（逐字签入）。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

from fixtures import make_settings, seed_pdf

ARXIV_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <title>Efficient   Serving of Large
      Language Models</title>
    <summary>We present vLLM, a system for LLM serving.</summary>
    <author><name>Wei Zhang</name></author><author><name>Ana Silva</name></author>
    <published>2024-05-17T00:00:00Z</published></entry></feed>"""

ARXIV_HTML = """<html><head>
<meta name="citation_title" content="Paged Attention Revisited">
<meta name="citation_author" content="Wei Zhang">
<meta name="citation_author" content="Ana Silva">
<meta name="citation_date" content="2023/09/12">
</head><body></body></html>"""

CSL_JSON = json.dumps([{
    "type": "article-journal",
    "title": "Co-packaged optics for 1.6T interconnects",
    "author": [{"family": "Mori", "given": "Kenji"}],
    "issued": {"date-parts": [[2025]]},
    "container-title": "Journal of Lightwave Technology",
    "DOI": "10.1109/JLT.2025.1234567",
}])

BIBTEX = """@inproceedings{zhang2024efficient,
  title = {Efficient Serving of Large Language Models},
  author = {Zhang, Wei and Silva, Ana},
  booktitle = {Proceedings of SoCC},
  year = {2024},
  doi = {10.1145/1234567.7654321}
}"""


def test_main_repo_not_importable():
    assert importlib.util.find_spec("zjnote") is None, "测试环境里存在主仓 zjnote，独立性验证无效"


def test_parse_arxiv_api_golden():
    """arXiv Atom XML → 元数据：标题折叠空白、作者有序、年份从 published 取。"""
    from labs_ingest import import_ as I
    got = I.parse_arxiv_api(ARXIV_XML)
    assert got == {
        "title": "Efficient Serving of Large Language Models",
        "abstract": "We present vLLM, a system for LLM serving.",
        "authors": ["Wei Zhang", "Ana Silva"],
        "year": 2024,
    }


def test_parse_arxiv_api_bad_input():
    """坏输入不抛异常、返回空 dict（入库主流程靠这个不中断）。"""
    from labs_ingest import import_ as I
    assert I.parse_arxiv_api("<not-xml") == {}
    assert I.parse_arxiv_api("") == {}


def test_parse_arxiv_abs_html_golden():
    """arXiv abs 页 meta 标签 → 元数据（日期 2023/09/12 取 2023）。"""
    from labs_ingest import import_ as I
    got = I.parse_arxiv_abs_html(ARXIV_HTML)
    assert got["title"] == "Paged Attention Revisited"
    assert got["authors"] == ["Wei Zhang", "Ana Silva"]
    assert got["year"] == 2023


def test_zotero_csl_json_golden():
    """CSL-JSON → 内部记录：作者归一、DOI 小写、venue 取名。"""
    from labs_ingest import zotero as ZO
    recs = ZO.parse_csl_json(CSL_JSON)
    assert len(recs) == 1
    r = recs[0]
    assert r["title"] == "Co-packaged optics for 1.6T interconnects"
    assert r["authors"] == ["Kenji Mori"]
    assert r["year"] == 2025
    assert r["venue"] == "Journal of Lightwave Technology"
    assert r["doi"] == "10.1109/jlt.2025.1234567"


def test_zotero_bibtex_golden():
    """BibTeX → 内部记录：bibkey 进 zotero_key，作者保留 '姓, 名' 原样。"""
    from labs_ingest import zotero as ZO
    recs = ZO.parse_bibtex(BIBTEX)
    assert len(recs) == 1
    r = recs[0]
    assert r["title"] == "Efficient Serving of Large Language Models"
    assert r["authors"] == ["Zhang, Wei", "Silva, Ana"]
    assert r["year"] == 2024
    assert r["doi"] == "10.1145/1234567.7654321"
    assert r["zotero_key"] == "zhang2024efficient"


def test_titlefix_goldens():
    """标题清洗黄金值：碎裂标题识别 + PDF 元数据标题过滤（'Microsoft Word - ' 必须丢掉）。"""
    from labs_ingest import titlefix as TF
    assert TF.looks_garbled("E S O L L M") is True
    assert TF.looks_garbled("Efficient Serving of Large Language Models") is False
    assert TF.sane_meta_title("Microsoft Word - paper_final.doc") == ""
    assert TF.sane_meta_title("Paged Attention for LLM Serving") == "Paged Attention for LLM Serving"


def test_ingest_warnings_and_diagnosis_golden():
    """入库诊断是**可读事实**而不是沉默：缺标题/缺作者必须点名，且区分 hard/soft。"""
    from labs_ingest import import_ as I
    meta = {"doc_id": "ml.serving/demo", "title": "", "authors": [], "year": None,
            "doi": "", "arxiv": "", "venue": ""}
    assert I.ingest_warnings(meta) == ["标题不可信（''）", "缺作者"]
    diag = I.ingest_diagnosis(meta)
    assert diag["ok"] is False and diag["partial"] is False
    assert diag["title_ok"] is False and diag["authors_missing"] is True
    assert diag["hard"] == ["标题不可信（''）"] and diag["soft"] == ["缺作者"]
    assert diag["error"] == "标题不可信（''）"


def test_notes_service_roundtrip(tmp_path):
    """用户笔记：建 → 列 → 读 → 删；并同步落盘到 annotations.md（真源是文件）。"""
    from labs_ingest.notes import service as NS
    s, _conn = make_settings(tmp_path)
    seed_pdf(s)
    n = NS.create(s, doc_id="ml.serving/demo", content="第一条笔记", kind="note")
    assert n["doc_id"] == "ml.serving/demo" and n["kind"] == "note" and n["note_id"]
    assert len(NS.list_notes(s, doc_id="ml.serving/demo")) == 1
    got = NS.get(s, n["note_id"])
    assert got is not None and got["content"] == "第一条笔记"
    md_path = pathlib.Path(NS.sync_md(s, "ml.serving/demo"))
    assert md_path.name == "annotations.md" and md_path.is_file()
    text = md_path.read_text(encoding="utf-8")
    assert "第一条笔记" in text and "<!-- zjnote:notes:begin -->" in text
    assert NS.update(s, n["note_id"], content="改过的笔记")["content"] == "改过的笔记"
    assert NS.delete(s, n["note_id"]) is True
    assert NS.get(s, n["note_id"]) is None
