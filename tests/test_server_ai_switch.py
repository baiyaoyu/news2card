"""SERVER_AI_SUMMARY 开关：开启后服务端自带 LLM 直出摘要/时间线锐评，不发 sampling；
失败不回退 MRTR（文章走内置级联兜底，锐评失败按 summary=False 语义返回）。"""

import asyncio

import pytest

import server
from news2card import summarizers
from tests.conftest import client_factory, fake_site, make_article  # noqa: F401


@pytest.fixture()
def ai_on(monkeypatch):
    monkeypatch.setattr(server, "_server_ai_cfg", lambda: (True, "gemini"))


@pytest.fixture()
def ai_off(monkeypatch):
    monkeypatch.setattr(server, "_server_ai_cfg", lambda: (False, "gemini"))


FAKE_TIMELINE = {
    "generated_at": "2026-11-25 00:00:00", "hours": 24, "source": ["zaobao"],
    "limit": 4, "cover_mode": "crawl", "total": 2,
    "news": [{"title": "新闻A", "time": "08:00", "source": "联合早报",
              "url": "u1", "is_hotspot": True},
             {"title": "新闻B", "time": "09:00", "source": "澎湃新闻",
              "url": "u2", "is_hotspot": False}],
    "timeline": {}, "hotspot": {"title": "新闻A"},
    "source_counts": {"联合早报": 1, "澎湃新闻": 1}, "ai_summary": None,
}


def test_cfg_parsing(monkeypatch):
    cases = [("", (False, "gemini")), ("0", (False, "gemini")),
             ("false", (False, "gemini")), ("off", (False, "gemini")),
             ("no", (False, "gemini")),
             ("1", (True, "gemini")), ("gemini", (True, "gemini")),
             ("kimi", (True, "kimi")), ("KIMI", (True, "kimi"))]
    for raw, expected in cases:
        monkeypatch.setattr(summarizers, "cfg", lambda k, raw=raw: raw)
        assert server._server_ai_cfg() == expected, raw


def test_article_summary_uses_server_llm(srv, fake_site, client_factory,  # noqa: F811
                                         ai_on, monkeypatch):
    url = "https://www.zaobao.com/test/ai-on"
    fake_site[url] = make_article(url)
    monkeypatch.setattr(summarizers, "resolve",
                        lambda a, mode, llm: (["要点A", "要点B"], "Gemini"))

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]
    assert c.sampling_calls == []                # 开关开启：不发 sampling
    a = srv.cache.get_article(url)
    assert a.summary == ["要点A", "要点B"]
    assert a.summary_origin == "Gemini"


def test_article_summary_llm_failure_no_mrtr(srv, fake_site, client_factory,  # noqa: F811
                                             ai_on, monkeypatch):
    url = "https://www.zaobao.com/test/ai-fail"
    fake_site[url] = make_article(url)
    monkeypatch.setattr(summarizers, "resolve", lambda a, mode, llm: ([], "无"))

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]            # 失败也不回退 MRTR，出无摘要卡片
    assert c.sampling_calls == []
    assert srv.cache.get_article(url).summary == []


def test_timeline_commentary_server_llm(srv, client_factory, ai_on, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "_fetch_news_timeline",
                        lambda *a, **k: dict(FAKE_TIMELINE))
    monkeypatch.setattr(summarizers, "chat_text",
                        lambda prompt, llm: "锐评：全是泡沫")

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news_timeline",
                                {"hours": 24, "source": ["zaobao"], "limit": 4,
                                 "cover": "crawl", "summary": True}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ai_summary"] == "锐评：全是泡沫"
    assert c.sampling_calls == [] and c.elicit_calls == []


def test_timeline_commentary_failure_means_summary_false(  # noqa: F811
        srv, client_factory, ai_on, monkeypatch):
    monkeypatch.setattr(server, "_fetch_news_timeline",
                        lambda *a, **k: dict(FAKE_TIMELINE))
    monkeypatch.setattr(summarizers, "chat_text", lambda prompt, llm: None)

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news_timeline",
                                {"hours": 24, "source": ["zaobao"], "limit": 4,
                                 "cover": "crawl", "summary": True}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ai_summary"] is None   # 失败按 summary=False 语义
    assert c.sampling_calls == []


def test_switch_off_keeps_sampling(srv, fake_site, client_factory, ai_off):  # noqa: F811
    url = "https://www.zaobao.com/test/ai-off"
    fake_site[url] = make_article(url)

    async def run():
        async with client_factory() as c:
            return await c.call("generate_news",
                                {"url": url, "out_format": "card"}), c

    r, c = asyncio.run(run())
    assert r.structured_content["ok"]
    assert len(c.sampling_calls) == 1            # 开关关闭：保留 MRTR sampling
    assert srv.cache.get_article(url).summary_origin == "客户端AI"


def test_provider_cooldown_skips_dead_provider(monkeypatch):
    calls = []

    def fake_raw(url, key, model, proxy, prompt, **kw):
        calls.append(url)
        if "googleapis" in url:
            return None            # 模拟 gemini 不可达（_raw_chat 约定失败返回 None）
        return "ok"

    monkeypatch.setattr(summarizers, "_provider_down_until", {})
    monkeypatch.setattr(summarizers, "_raw_chat", fake_raw)
    assert summarizers.chat_text("x") == "ok"
    assert calls == [summarizers.GEMINI_URL, summarizers.KIMI_URL]  # 失败→兜 Kimi
    calls.clear()
    assert summarizers.chat_text("x") == "ok"
    assert calls == [summarizers.KIMI_URL]       # 冷却期内跳过 gemini


def test_resolve_marks_failed_provider_down(monkeypatch):
    tried = []
    monkeypatch.setattr(summarizers, "_provider_down_until", {})
    monkeypatch.setitem(summarizers._PROVIDERS, "gemini",
                        lambda a: (tried.append("gemini"), None)[1])
    monkeypatch.setitem(summarizers._PROVIDERS, "kimi",
                        lambda a: (tried.append("kimi"), ["要点"])[1])
    art = make_article("https://www.zaobao.com/test/cooldown")
    lines, label = summarizers.resolve(art, "ai", "gemini")
    assert (lines, label) == (["要点"], "Kimi")
    assert tried == ["gemini", "kimi"]
    tried.clear()
    summarizers.resolve(art, "ai", "gemini")
    assert tried == ["kimi"]                     # gemini 冷却中，不再尝试
