"""Tests for NdrcParser — 发改委政策文件页正文与附件提取 (issue #37)."""

from pathlib import Path

from news.parser import registry
from news.parser.sites.ndrc import NdrcParser

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://zfxxgk.ndrc.gov.cn/web/iteminfo.jsp?id=20694"


def _fixture_html() -> str:
    return (FIXTURES / "ndrc_20694.html").read_text(encoding="utf-8")


def test_ndrc_818644_body_attachments_and_title_preserved():
    result = registry.parse("ndrc", _fixture_html(), URL)
    assert result is not None
    assert result["title"] == "关于印发《广州南沙深化粤港澳全面合作发展规划》的通知(发改区域〔2026〕1901号)"
    md = result["markdown"]
    assert "国家发展改革委关于印发《广州南沙深化粤港" in md
    assert "澳全面合作发展规划》的通知" in md
    assert "发改区域〔2026〕1901号" in md
    assert "广东省人民政府，国务院有关部门：" in md
    assert "现印发给你们，请结合实际认真组织实施。" in md
    assert "2026年12月29日" in md
    assert "附件名称" in md
    assert "《广州南沙深化粤港澳全面合作发展规划》" in md
    assert result["quality"]["hard_fail"] is False


def test_ndrc_818644_metadata_table_excluded():
    result = registry.parse("ndrc", _fixture_html(), URL)
    assert result is not None
    assert "公开事项名称：" not in result["markdown"]
    assert "索引号：" not in result["markdown"]


def test_ndrc_attachment_link_is_absolute():
    result = registry.parse("ndrc", _fixture_html(), URL)
    assert result is not None
    md = result["markdown"]
    expected = (
        "https://zfxxgk.ndrc.gov.cn/web/fileread.jsp?"
        "id=mmH0jp7cnA2G6ev5H3hMkw%3D%3D&oId=8U7VA%2BZFyH%2BFiqVu57R6PQ%3D%3D"
    )
    assert expected in md
    assert "](fileread.jsp" not in md


def test_ndrc_routes_by_url_domain_without_source_id():
    result = registry.parse("manual", _fixture_html(), URL)
    assert result is not None
    assert "广东省人民政府，国务院有关部门：" in result["markdown"]


def test_ndrc_unknown_layout_falls_back_to_generic_pipeline():
    html = (
        "<html><head><title>其他页面</title></head><body>"
        "<article><p>" + "普通正文内容，用于验证未识别版式时的兜底路径。" * 5 + "</p></article>"
        "</body></html>"
    )
    result = NdrcParser().parse(html, "https://zfxxgk.ndrc.gov.cn/web/iteminfo.jsp?id=1")
    assert result is not None
    assert "普通正文内容" in result["markdown"]
