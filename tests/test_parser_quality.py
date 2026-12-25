"""Tests for news.parser.quality — parse quality assessment pure function."""

from news.parser.quality import (
    assess_parse_quality,
    count_valid_media,
    detect_site_shell,
    is_valid_media_url,
)


def test_valid_media_url_modes():
    assert is_valid_media_url("https://x/a.jpg")
    assert is_valid_media_url("http://x/a.jpg")
    assert is_valid_media_url("//x/a.jpg")
    for u in ("", "data:image/gif;base64,R0=", "article.coverUrl", "/img/logo.png", "img/a.jpg"):
        assert not is_valid_media_url(u)
    for u in ("news/2026-12-22/images/a.jpg", "images/a.jpg", "/media/news/a.jpg"):
        assert not is_valid_media_url(u)          # parser_output 模式
        assert is_valid_media_url(u, media_mode="stored_content")


def test_video_link_counts_as_valid_media():
    # 直链视频文件算合法媒体：纯 <video src> 页（无文字无图）不因可见文字少而失败
    md = "[视频](https://cdn.x/v.mp4)"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is False and "media_only_invalid" not in q["flags"]
    assert count_valid_media(md) == 1


def test_video_link_collision_accepted():
    # 正文普通 <a>视频</a> 也被 markdownify 转成 [视频](url)——按"误放不误杀"的保守方向接受碰撞
    assert count_valid_media("[视频](https://www.youtube.com/watch?v=x)") == 1


def test_media_only_invalid_hard_fail():
    md = "![]()\n\n![](data:image/gif;base64,R0=)"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is True and q["kind"] == "parse_low_quality"
    assert "media_only_invalid" in q["flags"]


def test_empty_page_without_media_is_not_low_quality():
    q = assess_parse_quality("   ")
    assert q["hard_fail"] is False        # 无媒体引用，上游走 parse_empty


def test_template_noise_with_valid_image_hard_fail():
    md = "![](https://www.people.com.cn/img/logo.png)\n\n" + "a{color:red;}\nb{margin:0;}\nc{padding:1px;}\n" + "正文" * 30
    q = assess_parse_quality(md)
    assert q["hard_fail"] is True and "template_noise" in q["flags"]   # 不受"无合法媒体"约束


def test_template_noise_ignores_fenced_code():
    md = "```\na{color:red;}\nb{margin:0;}\nc{padding:1px;}\n```\n\n" + "正文" * 40
    assert assess_parse_quality(md)["hard_fail"] is False


def test_footer_only_huxiu_style_hard_fail():
    # 对齐真实观测的单行 footer-only 变体（huxiu 落库正文，65 字、唯一非空行命中强词"不代表…立场"）
    md = "本内容由作者授权发布，观点仅代表作者本人，不代表虎嗅立场。  如对本稿件有异议或投诉，请联系 tougao@huxiu.com。"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is True and "footer_only_noise" in q["flags"]   # 1/1 行命中 ≥ 0.6


def test_short_news_with_source_tail_passes():
    md = "新华社北京12月22日电 我国快递年业务量首次突破2000亿件，中西部寄递网络持续增强。（来源：新华社）"
    assert assess_parse_quality(md)["hard_fail"] is False   # 弱词单信号不命中


def test_wallstreetcn_chart_blurb_passes():
    # 51 字真实图表短评：不断言 too_short（51 ≥ TOO_SHORT_TEXT=50，边界贴阈值不断言），只断不硬失败
    md = "不断有人说大模型已经进入平台期、没什么进步空间了。可每次话音刚落，新模型又冒出来，把这些判断挨个打脸…"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is False


def test_too_short_flag_under_threshold():
    # 明显 <50 的短文才断言 too_short 诊断位
    md = "正文内容不足五十字的短句，仅作诊断标记验证。"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is False and "too_short" in q["flags"]


def test_no_image_diagnostic_only():
    q = assess_parse_quality("正文" * 60)
    assert q["hard_fail"] is False and "no_image" in q["flags"]


def test_stored_content_localized_image_counts_valid():
    md = "说明文字。\n\n![](news/2026-12-22/images/a.jpg)"
    q = assess_parse_quality(md, media_mode="stored_content")
    assert q["hard_fail"] is False and "media_only_invalid" not in q["flags"]

_SHELL_NAV = (
    "首页\n资讯\n快讯\n行情\n日历\nVIP会员\n大师课\n见闻历\n关于我们\n"
    "广告投放\n联系方式\n意见反馈\nICP备13019121号\n"
    "违法和不良信息举报电话: 021-60675200\n用户协议\n隐私政策\n版权声明\n"
    "版权所有\n© 2024 上海阿牛信息科技有限公司"
)


def test_site_shell_chrome_dom_drop():
    q = assess_parse_quality(_SHELL_NAV)
    assert q["drop"] is True and q["hard_fail"] is False
    assert "site_shell" in q["flags"]
    assert detect_site_shell(_SHELL_NAV) == (True, "site_shell")


def test_gate_shell_drop():
    md = "打开APP阅读全文\n扫码下载华尔街见闻APP\n[打开APP阅读](https://x)"
    q = assess_parse_quality(md)
    assert q["drop"] is True and "gate_shell" in q["flags"]
    assert detect_site_shell(md) == (True, "gate_shell")


def test_error_page_drop():
    md = "# 404\nPage Not Found\n您访问的页面不存在\n返回首页"
    q = assess_parse_quality(md)
    assert q["drop"] is True and "error_page" in q["flags"]
    assert detect_site_shell(md) == (True, "error_page")


def test_drop_flag_absent_on_normal_article():
    md = ("[首页](https://x) [资讯](https://x/2) [快讯](https://x/3)\n\n"
          "公司今天发布公告称，拟以现金方式收购另一家公司股权。")
    q = assess_parse_quality(md)
    assert q["drop"] is False and q["hard_fail"] is False
    assert "site_shell" not in q["flags"] and "gate_shell" not in q["flags"]
    assert "error_page" not in q["flags"]


def test_shell_exemptions_not_drop():
    for md in (
        "![](https://img.x/chart.png)\n\n今日市场涨跌一览",
        "[视频](https://cdn.x/v.mp4)\n\n扫码下载APP\n登录注册",
        "\n".join(["今日要闻第一条"] * 30),
    ):
        assert assess_parse_quality(md)["drop"] is False


def test_drop_and_hard_fail_both_reported():
    md = "![](data:image/png;base64,AAAA)\n\n扫码 下载APP 登录 注册"
    q = assess_parse_quality(md)
    assert q["drop"] is True and q["hard_fail"] is True
    assert "media_only_invalid" in q["flags"] and "site_shell" in q["flags"]
