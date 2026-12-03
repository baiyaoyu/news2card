"""离线 MRTR 端到端测试：假站点 + 内存 FastMCP Client，跑通真实多轮往返。

覆盖：无摘要无封面双轮恢复、缓存幂等、封面 decline、全齐单轮、空摘要兜底。
"""

import asyncio
from pathlib import Path

from tests.conftest import client_factory, fake_site, make_article, srv  # noqa: F401


def test_no_summary_no_cover_two_rounds(srv, fake_site, client_factory):  # noqa: F811
    url = "https://www.zaobao.com/test/mrtr-a"
    fake_site[url] = make_article(url)

    async def run():
        async with client_factory() as c:
            r = await c.call("generate_news", {"url": url, "out_format": "all"})
            return r, c

    r, c = asyncio.run(run())
    sc = r.structured_content
    assert sc["ok"], sc
    assert len(sc["files"]) == 2 and all(Path(f).exists() for f in sc["files"])
    assert len(c.sampling_calls) == 1          # 第一轮：sampling 摘要
    assert len(c.elicit_calls) == 1            # 第二轮：封面表单
    content = c.sampling_calls[0].messages[0].content
    text = content[0].text if isinstance(content, list) else content.text
    assert "测试标题" in text and "正文段落一" in text   # 正文已嵌入提示词
    assert c.sampling_calls[0].system_prompt

    a = srv.cache.get_article(url)
    assert a.summary == ["要点一：发生某事", "要点二：另一件事"]   # 行首符号已剥除
    assert a.summary_origin == "客户端AI"
    assert a.hero_url == "good://cover.jpg"
    assert srv.cache.get_media(url)["hero"].startswith("data:image")

    # 重复调用：全缓存命中，handler 不再触发
    async def rerun():
        async with client_factory() as c2:
            r2 = await c2.call("generate_news", {"url": url, "out_format": "all"})
            return r2, c2

    r2, c2 = asyncio.run(rerun())
    assert r2.structured_content["files"] == sc["files"]
    assert c2.sampling_calls == [] and c2.elicit_calls == []


def test_cover_decline_renders_without_cover(srv, fake_site, client_factory):  # noqa: F811
    url = "https://www.zaobao.com/test/mrtr-b"
    fake_site[url] = make_article(url, summary=["页面要点一", "页面要点二"])

    async def run():
        async with client_factory(cover_action="decline") as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]
    assert len(c.sampling_calls) == 0          # 原生摘要用得上，不采样
    assert len(c.elicit_calls) == 1
    assert srv.cache.get_media(url)["hero"] == ""


def test_native_complete_single_round(srv, fake_site, client_factory):  # noqa: F811
    url = "https://www.zaobao.com/test/mrtr-c"
    fake_site[url] = make_article(url, summary=["页面要点一", "页面要点二"],
                                  hero_url="good://page-cover.jpg")

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]
    assert c.sampling_calls == [] and c.elicit_calls == []
    assert srv.cache.get_media(url)["hero"].startswith("data:image")


def test_empty_sampling_text_falls_back(srv, fake_site, client_factory):  # noqa: F811
    url = "https://www.zaobao.com/test/mrtr-d"
    fake_site[url] = make_article(url, hero_url="good://d.jpg")

    async def run():
        async with client_factory(sampling_text="") as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]
    assert len(c.sampling_calls) == 1
    assert srv.cache.get_article(url).summary == []   # 空摘要兜底，不阻塞渲染


def test_resume_round_without_cover_key_still_asks(srv, fake_site, client_factory):  # noqa: F811
    """摘要恢复轮的 input_responses 里没有 cover 键——不得误判为用户拒绝封面。"""
    url = "https://www.zaobao.com/test/mrtr-e"
    fake_site[url] = make_article(url)

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]
    assert len(c.sampling_calls) == 1
    assert len(c.elicit_calls) == 1   # 摘要轮后继续索要封面（修复过的回归点）
    assert srv.cache.get_article(url).summary_origin == "客户端AI"
