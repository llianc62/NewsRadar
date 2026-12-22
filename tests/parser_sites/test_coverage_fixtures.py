# coding=utf-8
"""Coverage fixtures for default-chain and previously untested site parsers (item 74)."""

import re
from pathlib import Path

import pytest

from news.parser import registry

FIXTURES = Path(__file__).parent / "fixtures"

CASES = [
    ("jiemian-finance", "jiemian.html",
     "https://www.jiemian.com/article/15472460.html",
     "A股低价股正在经历一场无声的挤压", True),
    ("yicai-news", "yicai.html",
     "https://www.yicai.com/news/103501148.html",
     "原创环境式音乐剧《西风》", True),
    ("people", "people.html",
     "http://society.people.com.cn/n1/2026/1222/c1008-40855767.html",
     "清朗·整治短视频虚假人设乱象", False),
    ("chinacdc", "chinacdc.html",
     "https://www.chinacdc.cn/zxyw/202612/t20261221_1843733.html",
     "2026年度党务干部理论学习培训班", True),
    ("csrc-news", "csrc.html",
     "http://www.csrc.gov.cn/csrc/c100028/c7678684/content.shtml",
     "听取对当前资本市场和金融形势", False),
    ("gelonghui-hot", "gelonghui.html",
     "https://www.gelonghui.com/p/7798927",
     "霍尔木兹海峡以东的限制区域", True),
    ("huanqiu", "huanqiu.html",
     "https://china.huanqiu.com/article/4UX5YmzUL6d",
     "新时代文物追索返还成果展", True),
    ("ifanr", "ifanr.html",
     "https://www.ifanr.com/1702764",
     "OpenAI 宣称证出千禧年难题 BSD 猜想", True),
]


@pytest.mark.parametrize(
    "source_id,fixture,url,excerpt,has_image", CASES,
    ids=[c[0] for c in CASES],
)
def test_coverage_fixture(source_id, fixture, url, excerpt, has_image):
    html = (FIXTURES / fixture).read_text(encoding="utf-8", errors="replace")
    result = registry.parse(source_id, html, url)
    assert result is not None
    assert result["quality"]["hard_fail"] is False
    assert result["title"]
    assert excerpt in result["markdown"]
    if has_image:
        assert re.search(r"!\[[^\]]*\]\((?:https?:)?//", result["markdown"])
