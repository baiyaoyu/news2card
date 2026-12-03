"""pytest 公共夹具：把产物目录与缓存库隔离到临时目录，提供假站点与内存客户端工厂。

server 必须在路径补丁之后导入（server.py 导入期会读取 common.DEFAULT_OUTDIR 生成
FILE_ROOT/BASE_DIR），故本文件在导入期完成补丁并暴露 server 模块。
运行：.venv/bin/python -m pytest tests/ -v（无外网时真实站点用例自动跳过）
"""

import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="news2card-tests-"))

import os  # noqa: E402

os.environ.setdefault("SERVER_AI_SUMMARY", "0")   # 离线测试默认关开关，不受 .env 影响

import common  # noqa: E402
import news2card.store as store  # noqa: E402

common.DEFAULT_OUTDIR = _TMP / "out"
store.DB_PATH = _TMP / "cache.db"

import server  # noqa: E402,E402
from news2card import router  # noqa: E402
from news2card.extract_zaobao import ExtractError  # noqa: E402
from news2card.models import Article, BodyBlock  # noqa: E402


@pytest.fixture(scope="session")
def srv():
    return server


@pytest.fixture()
def fake_site(monkeypatch):
    """假站点：注册 URL→Article；头图下载按 URL 前缀模拟（good:// 成功，其余失败）。"""
    articles = {}

    def fake_extract(url):
        if url not in articles:
            raise ExtractError(f"假站点未注册: {url}")
        return articles[url]

    def fake_load_hero(article, use_images):
        if article.hero_url.startswith("good://"):
            return "data:image/png;base64,AAAAcover"
        return ""

    monkeypatch.setattr(router, "extract", fake_extract)
    monkeypatch.setattr(common, "load_hero", fake_load_hero)
    return articles


def make_article(url, summary=None, hero_url="", source_id="zaobao", origin=""):
    return Article(
        url=url, source="测试报", source_id=source_id,
        title="测试标题：某重大事件发生", author="张三", section="测试版",
        published_display="2026-11-24",
        summary=summary or [],
        summary_origin=origin or ("页面摘要" if summary else ""),
        lead="导语段落。",
        blocks=[BodyBlock(type="paragraph", text="正文段落一，包含足够的内容。"),
                BodyBlock(type="paragraph", text="正文段落二，补充细节。")],
        hero_url=hero_url, hero_caption="",
    )


@pytest.fixture()
def client_factory():
    """内存 FastMCP Client 工厂：可编程 sampling/elicitation 应答并记录调用次数。"""
    from mcp_types import CreateMessageResult, ElicitResult, TextContent
    from fastmcp import Client

    def factory(*, sampling_text="要点一：发生某事\n- 要点二：另一件事",
                cover_action="accept", cover_url="good://cover.jpg"):
        calls = {"sampling": [], "elicit": []}

        async def sampling_handler(messages, params, context):
            calls["sampling"].append(params)
            return CreateMessageResult(
                role="assistant",
                content=TextContent(type="text", text=sampling_text),
                model="test-model-x")

        async def elicitation_handler(message, response_type, params, context):
            calls["elicit"].append(params)
            if cover_action == "accept":
                return ElicitResult(action="accept",
                                    content={"cover_url": cover_url})
            return ElicitResult(action=cover_action)

        class Holder:
            async def __aenter__(self):
                self._client = Client(server.mcp,
                                      sampling_handler=sampling_handler,
                                      elicitation_handler=elicitation_handler)
                self._raw = await self._client.__aenter__()
                return self

            async def __aexit__(self, *exc):
                return await self._client.__aexit__(*exc)

            async def call(self, tool, args):
                return await self._raw.call_tool(tool, args)

            @property
            def sampling_calls(self):
                return calls["sampling"]

            @property
            def elicit_calls(self):
                return calls["elicit"]

        return Holder()

    return factory
