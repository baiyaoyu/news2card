"""封面占位图过滤与摘要门槛的单元测试（离线，不触网）。"""

from bs4 import BeautifulSoup

import server
from news2card.extract_zaobao import _extract_hero, _is_real_image
from tests.conftest import make_article


def test_is_real_image_real_cdn_accepted():
    assert _is_real_image("https://cassette.sphdigital.com.sg/image/zaobao/abc.jpg")
    assert _is_real_image("https://dss0.zbstatic5.com/image/zaobao/xyz.webp")


def test_is_real_image_placeholders_rejected():
    # 站点默认占位图（JSON-LD 常填这个）与社交分享图都不算真封面
    assert not _is_real_image(
        "https://dss0.zbstatic5.com/web2/_astro/pic-default.B3kZzJ_A.png")
    assert not _is_real_image(
        "https://www.zaobao.com.sg/_web2/assets/social-share.png")
    assert not _is_real_image("data:image/png;base64,AAAA")
    assert not _is_real_image("/relative/path.png")


def test_extract_hero_jsonld_placeholder_falls_back_to_dom():
    """JSON-LD 给占位图时，应回落到 DOM 里的真实正文图（修复点）。"""
    soup = BeautifulSoup(
        '<html><body><article><img src="https://dss0.zbstatic5.com'
        '/image/zaobao/real-photo.jpg" alt="实拍"/></article></body></html>',
        "lxml")
    ld = {"image": {"url":
                    "https://dss0.zbstatic5.com/web2/_astro/pic-default.B3kZzJ_A.png"}}
    hero = _extract_hero(soup, ld, soup.find("article"))
    assert hero is not None and "image/zaobao" in hero.url


def test_extract_hero_jsonld_placeholder_no_dom_gives_none():
    soup = BeautifulSoup("<html><body><article></article></body></html>", "lxml")
    ld = {"image": {"url":
                    "https://www.zaobao.com.sg/_web2/assets/social-share.png"}}
    assert _extract_hero(soup, ld, soup.find("article")) is None


def test_extract_hero_jsonld_real_accepted():
    soup = BeautifulSoup("<html><body><article></article></body></html>", "lxml")
    ld = {"image": [{"url":
                     "https://cassette.sphdigital.com.sg/image/zaobao/abc.jpg"}]}
    hero = _extract_hero(soup, ld, soup.find("article"))
    assert hero is not None and hero.url.endswith("abc.jpg")


def test_native_summary_gate():
    good = make_article("u1", summary=["一条足够长的页面摘要要点示例文字",
                                       "第二条页面摘要要点示例文字"])
    assert server._native_summary_usable(good)
    # 澎湃式 80 字截断导语：总量勉强但不算要点（与 CLI 级联同标准，>80 才算）
    thepaper_like = make_article(
        "u2", source_id="thepaper",
        summary=["近日，多所高校下发了开展科研论文自查工作的通知，对本校科研成果、论文开展“倒查”。",
                 "2026年10月31日，广州铁路职业技术学院科技产业处下发通知：根据广东省教"])
    assert not server._native_summary_usable(thepaper_like)
    assert not server._native_summary_usable(make_article("u3"))


def test_usable_hero_blanks_placeholder():
    art = make_article("u", hero_url=(
        "https://dss0.zbstatic5.com/web2/_astro/pic-default.B3kZzJ_A.png"))
    media = {"hero": "data:image/png;base64,AAAA"}
    assert server._usable_hero(art, media) is False
    assert media["hero"] == ""                     # 占位图被清空，触发索要封面
    real = make_article("u2", hero_url="good://real.jpg")
    assert server._usable_hero(real, {"hero": "data:image/png;base64,AAAA"}) is True
    assert server._usable_hero(real, {"hero": ""}) is False
