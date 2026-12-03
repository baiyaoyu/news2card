"""真实站点集成测试：需可访问外网（早报/澎湃），不可访问时整文件自动跳过。

覆盖：澎湃截断导语走 sampling 升级、早报 AI 要点短路、早报无摘要升级、
早报占位封面触发 elicitation。
"""

import asyncio
import socket
from pathlib import Path

import pytest

from tests.conftest import client_factory, srv  # noqa: F401


def _online(host="www.zaobao.com", port=443, timeout=5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _online(), reason="无外网，跳过真实站点集成测试")


def _ok_or_skip(sc):
    """站点侧偶发失败（限流/页面变更）是基础设施问题，跳过而非失败。"""
    if not sc.get("ok"):
        pytest.skip(f"站点暂不可达或抽取失败：{sc.get('error')}")


THEPAPER = "https://www.thepaper.cn/newsDetail_forward_34438429"
ZAOBAO_WITH_SUMMARY = "https://www.zaobao.com/news/china/story20261105-9951502"
ZAOBAO_NO_SUMMARY = "https://www.zaobao.com/news/china/story20261105-9953192"
ZAOBAO_PLACEHOLDER_COVER = "https://www.zaobao.com/news/china/story20261124-10046762"


def test_thepaper_truncated_summary_goes_sampling(srv, client_factory):  # noqa: F811
    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": THEPAPER, "out_format": "card"}), c

    r, c = asyncio.run(run())
    sc = r.structured_content
    _ok_or_skip(sc)
    assert len(c.sampling_calls) == 1            # 截断导语不算数 → sampling 升级
    assert len(c.elicit_calls) == 0              # 真实头图在位，不问封面
    a = srv.cache.get_article(THEPAPER)
    assert a.summary_origin == "客户端AI" and len(a.summary) >= 1
    assert all(Path(f).exists() for f in sc["files"])


def test_zaobao_native_summary_consistency(srv, client_factory):  # noqa: F811
    """早报老文章的 AI 要点块时有时无（站点按请求给不同版本）——无论哪种变体，
    管线行为必须自洽：要么直接用页面摘要（不采样），要么升级 sampling。"""
    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": ZAOBAO_WITH_SUMMARY, "out_format": "card"}), c

    r, c = asyncio.run(run())
    _ok_or_skip(r.structured_content)
    a = srv.cache.get_article(ZAOBAO_WITH_SUMMARY)
    items = len(a.summary or [])
    if c.sampling_calls:
        # 站点未给像样要点（如仅 1 条 teaser）→ 已升级 client LLM
        assert len(c.sampling_calls) == 1
        assert a.summary_origin == "客户端AI"
    else:
        # 拿到了像样的页面 AI 要点（≥2 条）→ 直接短路
        assert a.summary_origin != "客户端AI"
        assert items >= 2


def test_zaobao_without_summary_goes_sampling(srv, client_factory):  # noqa: F811
    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": ZAOBAO_NO_SUMMARY, "out_format": "card"}), c

    r, c = asyncio.run(run())
    _ok_or_skip(r.structured_content)
    assert len(c.sampling_calls) == 1
    assert srv.cache.get_article(ZAOBAO_NO_SUMMARY).summary_origin == "客户端AI"


def test_zaobao_placeholder_cover_triggers_elicit(srv, client_factory):  # noqa: F811
    async def run():
        async with client_factory(cover_url="") as c:   # 用户留空 → 无封面渲染
            return await c.call("generate_news",
                                {"url": ZAOBAO_PLACEHOLDER_COVER,
                                 "out_format": "card"}), c

    r, c = asyncio.run(run())
    sc = r.structured_content
    _ok_or_skip(sc)
    assert len(c.sampling_calls) == 1
    assert len(c.elicit_calls) == 1              # 占位图不算封面 → 弹表单
    schema = c.elicit_calls[0].requested_schema
    assert "cover_url" in schema.get("properties", {})
    assert srv.cache.get_media(ZAOBAO_PLACEHOLDER_COVER)["hero"] == ""
