"""Tests for GelonghuiParser — trailing site/promo noise removal (issue #34)."""

from pathlib import Path

from news.parser import registry
from news.parser.sites.gelonghui import GelonghuiParser

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://www.gelonghui.com/p/7887636"
NOISE_MARKERS = (
    "文中所涉行业仅为案例分析",
    "欢迎扫码关注",
    "格隆汇研究院",
    "7fc92-0d003604-6c6d-4c1c-891f-284abbdba58e",
    "免责声明：",
    "北京格隆汇投资顾问有限公司投研团队",
    "股市有风险，入市需谨慎。本文中的任何投资建议",
    "格隆汇声明：",
)


def _assert_clean(result):
    md = result["markdown"]
    assert "当卖水人开始下场" in result["title"]
    assert "大模型公司在底层老老实实卖水、卖算力" in md
    assert "变成手里还捏着几张底牌的关键分包商。" in md
    for marker in NOISE_MARKERS:
        assert marker not in md, marker
    assert result["quality"]["hard_fail"] is False


def test_811579_trailing_noise_removed_and_body_preserved():
    html = (FIXTURES / "gelonghui_7887636.html").read_text(encoding="utf-8")
    result = registry.parse("gelonghui-hot", html, URL)
    assert result is not None
    _assert_clean(result)


def test_fallback_path_also_drops_trailing_noise(monkeypatch):
    html = (FIXTURES / "gelonghui_7887636.html").read_text(encoding="utf-8")
    parser = GelonghuiParser()
    monkeypatch.setattr(parser, "_readability_extract", lambda *a, **k: None)
    result = parser.parse(html, URL)
    assert result is not None
    _assert_clean(result)


def test_existing_fixture_declare_block_removed():
    html = (FIXTURES / "gelonghui.html").read_text(encoding="utf-8")
    result = registry.parse("gelonghui-hot", html, "https://www.gelonghui.com/p/7798927")
    assert result is not None
    assert "格隆汇声明：" not in result["markdown"]
    assert "霍尔木兹海峡以东的限制区域" in result["markdown"]


def test_non_disclaimer_note_paragraph_preserved():
    parser = GelonghuiParser()
    html = (
        '<html><body><article class="article-with-html">'
        '<p>正文第一段，说明市场背景。</p>'
        '<p>注：以上数据为正常业务注释，并非站点的投资风险提示。</p>'
        '<p>正文最后一段，仍有后续分析内容。</p>'
        '</article></body></html>'
    )
    processed = parser._preprocess(html, "")
    assert "以上数据为正常业务注释" in processed
    assert "正文最后一段" in processed
