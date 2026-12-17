"""pydantic-ai 智能体入口：FastMCP Client 挂接 MCP 工具，并支持 MRTR。

MRTR 由客户端硬编码驱动，对智能体完全透明：server 的工具返回
InputRequiredResult（内嵌 sampling/createMessage 或 elicitation/create 请求）时，
在工具调用内部就地履行并续传，直到拿到最终结果：

- sampling：先推送到前端征得用户同意（允许/拒绝按钮），允许后调用客户端 LLM
  生成摘要，并把摘要内容回显前端；拒绝/超时按无摘要渲染。
- elicitation：推送表单到前端，用户提交后唤醒挂起的调用；留空/超时按无封面渲染。

模型只发起一次普通的工具调用，中间过程既不感知也不参与；
sampling 同意 / 表单答复经 POST /api/mrtr-respond 直接回到挂起的工具调用。

运行前请确保 MCP Server 已启动（news2card/server.py 监听 8083 端口），
必要时用环境变量 MCP_SERVER_URL 覆盖默认地址。
"""

import asyncio
import contextvars
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import hashlib
import mimetypes
import uvicorn
import mcp_types
import model_consutruct
from dotenv import load_dotenv
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport
from pydantic_ai import Agent, CustomEvent, ModelRetry
from pydantic_ai.capabilities import WebSearch
from pydantic_ai.mcp import MCPToolset, _map_mcp_call_tool_result
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.moonshotai import MoonshotAIProvider
from starlette.responses import JSONResponse
from starlette.routing import Route
from ddgs import DDGS  # 注意：新版库名为 ddgs，老版本为 duckduckgo_search
from pydantic_ai import Agent
from pydantic_ai.common_tools.duckduckgo import duckduckgo_search_tool

# import logging
load_dotenv(Path(__file__).parent / '.env')

proxy_client = DDGS(
    proxy=os.getenv("HTTPS_PROXY"),  # 也支持 "socks5://127.0.0.1:1080"
    timeout=20,                     # 适当调大超时时间，避免网络波动报错
)

model = model_consutruct.consutruct_model()

# model = OpenAIChatModel(
#     MODEL_NAME,
#     provider=OpenAIProvider(
#         api_key='aT4fQwDH8-YAdufO9QJbXHxFbR010Wv3uxqLxBWQNFI',
#         base_url='http://10.220.49.200:18000/maas-aa06f522/v1',
#         http_client=llm_http_client,
#     ),
# )
# model = OpenAIChatModel(
#     "ai-coding",
#         provider=OpenAIProvider(
#         api_key='sk-UmFoEGN13j5w-LJrRNCtrA',
#         base_url='http://10.230.10.242:8000/v1',
#         http_client=llm_http_client,
#     ),
# )

# 代答 sampling 请求的无工具 Agent（如：为 server 生成新闻要点）
summary_agent = Agent(model)


# ---------------------------------------------------------------- MCP 回调

def _content_text(content) -> str:
    """SamplingMessage.content 可能是单块或块列表，统一抽取文本。"""
    if isinstance(content, list):
        return ''.join(_content_text(c) for c in content)
    if isinstance(content, mcp_types.ImageContent):
        return '[图片]'
    return getattr(content, 'text', '') or ''


async def sampling_handler(messages, params, context) -> mcp_types.CreateMessageResult:
    """MRTR sampling/createMessage：server 请求客户端 LLM 生成内容。

    params 自带 systemPrompt、maxTokens 与消息列表（role 为 user/assistant）。
    """
    history: list[ModelMessage] = []
    for msg in messages:
        text = _content_text(msg.content)
        if msg.role == 'assistant':
            history.append(ModelResponse(parts=[TextPart(text)]))
        else:
            history.append(ModelRequest(parts=[UserPromptPart(text)]))

    user_prompt = ''
    if history and isinstance(history[-1], ModelRequest):
        user_prompt = history.pop().parts[0].content

    settings = (
        OpenAIChatModelSettings(max_tokens=params.max_tokens)
        if params.max_tokens
        else None
    )
    reply = await summary_agent.run(
        user_prompt,
        message_history=history,
        instructions=params.system_prompt or None,
        model_settings=settings,
    )
    return mcp_types.CreateMessageResult(
        role='assistant',
        content=mcp_types.TextContent(type='text', text=reply.output),
        model=os.getenv('MODEL_ID') or 'unknown-model',
    )


# 可选：接入自定义用户交互（如自建前端弹窗）时优先走该回调；返回填写好的表单 dict，None 表示取消。
user_elicitation_hook: Callable[[str, 'mcp_types.ElicitRequestParams'], Awaitable[dict[str, Any] | None]] | None = None

# 从 process_tool_call（持有 RunContext）向 MRTR 交互函数传递 ctx.emit 的桥：
# consent/表单/摘要事件由此推送到前端（data-* part）。
_mrtr_emit: contextvars.ContextVar = contextvars.ContextVar('mrtr_emit', default=None)


@dataclass(kw_only=True)
class ElicitationFormEvent(CustomEvent, name='elicitation'):
    """推送 elicitation 表单到前端渲染（Vercel AI SDK data-elicitation part）。"""
    request_id: str
    message: str
    schema: dict[str, Any] | None = None


@dataclass(kw_only=True)
class SamplingConsentEvent(CustomEvent, name='sampling-consent'):
    """推送 sampling 同意请求到前端：用户允许后才调用客户端 LLM 生成摘要。"""
    request_id: str
    text: str
    system_prompt: str | None = None
    max_tokens: int | None = None


@dataclass(kw_only=True)
class SamplingResultEvent(CustomEvent, name='sampling-result'):
    """客户端 LLM 生成的摘要内容，推送到前端展示。"""
    summary: str


def _build_elicit_content(answer: str, params) -> dict[str, Any] | None:
    """把用户答复装配成 elicitation 表单内容。单字段表单填该字段，其余退化为 {'value': answer}。"""
    schema = getattr(params, 'requested_schema', None)
    if not isinstance(schema, dict):
        return None
    properties = schema.get('properties') or {}
    if len(properties) == 1:
        return {next(iter(properties)): answer}
    if 'value' in properties:
        return {'value': answer}
    return None


async def elicitation_handler(message, response_type, params, context) -> ElicitResult:
    """MRTR elicitation/create：server 向用户索要信息（如补充封面 URL）。

    fastmcp 回调入口（legacy server-initiated 链路）；现代协议的 elicitation
    内嵌在 InputRequiredResult 中，由 _fulfill_input_requests → _fulfill_elicitation 履行。
    """
    return await _fulfill_elicitation(params)


async def log_handler(params) -> None:
    """server 侧日志推流（ctx.info / report_progress）。"""
    print(f'[MCP:{params.level}] {params.data}')


# ---------------------------------------------------------------- MinIO 产物上传

MINIO_BUCKET = os.environ.get('MINIO_BUCKET', 'news-cards')


def _build_minio_client():
    """按 .env 的 MINIO_HOST/MINIO_AK/MINIO_SK 构建客户端；未配置则返回 None（上传降级为原样返回）。"""
    host = os.environ.get('MINIO_HOST')
    if not host:
        return None
    from minio import Minio

    secure = host.startswith('https://')
    endpoint = host.split('://', 1)[1]
    return Minio(
        endpoint,
        access_key=os.environ.get('MINIO_AK'),
        secret_key=os.environ.get('MINIO_SK'),
        secure=secure,
    )


_minio_client = _build_minio_client()
_minio_public_host = os.environ.get('MINIO_HOST', '').rstrip('/')
# 预签名有效期（小时）：默认 7 天；设为 0 则返回直链（需 bucket 可匿名下载）
MINIO_PRESIGN_EXPIRES_HOURS = float(os.environ.get('MINIO_PRESIGN_EXPIRES_HOURS', '168'))


def _object_url(object_name: str) -> str:
    from datetime import timedelta

    if MINIO_PRESIGN_EXPIRES_HOURS > 0:
        return _minio_client.presigned_get_object(
            MINIO_BUCKET, object_name, expires=timedelta(hours=MINIO_PRESIGN_EXPIRES_HOURS)
        )
    return f'{_minio_public_host}/{MINIO_BUCKET}/{quote(object_name)}'


def _upload_bytes(data: bytes, object_name: str, content_type: str | None) -> str | None:
    """同步上传，返回对象 URL；失败返回 None（调用方保留原始内容）。"""
    try:
        if not _minio_client.bucket_exists(MINIO_BUCKET):
            _minio_client.make_bucket(MINIO_BUCKET)
        from io import BytesIO

        _minio_client.put_object(
            MINIO_BUCKET, object_name, BytesIO(data), length=len(data),
            content_type=content_type or 'application/octet-stream',
        )
        return _object_url(object_name)
    except Exception as e:
        print(f'[MinIO] 上传失败（保留原始内容）: {e}')
        return None


async def _upload_binary_block(block: Any, tool_name: str) -> Any:
    """把工具结果里的二进制块（BinaryImage/BinaryContent）上传 MinIO 并替换为 URL 文本。"""
    data = getattr(block, 'data', None)
    media_type = getattr(block, 'media_type', None)
    if (
        _minio_client is None
        or not isinstance(data, bytes | bytearray)
        or not media_type
        or not media_type.startswith(('image/', 'application/pdf'))
    ):
        return block
    ext = mimetypes.guess_extension(media_type) or ''
    object_name = f'{tool_name}-{hashlib.sha1(bytes(data)).hexdigest()[:8]}{ext}'
    url = await asyncio.to_thread(_upload_bytes, bytes(data), object_name, media_type)
    if url is None:
        return block
    return f'[{media_type} 已上传 MinIO] {url}'


async def process_tool_call(ctx, call_tool, name, args):
    """包装 MCP 工具调用：MRTR 硬编码内部驱动 + 结果二进制上传 MinIO。

    模型只发起这一次工具调用；server 返回 InputRequiredResult 时的 sampling 同意 /
    elicitation 表单 / 内部续传全部在本函数内完成，模型不可见也不参与。
    """
    args = dict(args or {})
    args.pop('mrtr_resume', None)  # 防御：模型偶尔仍可能带上历史遗留的续传 key
    print(f'[MRTR] process_tool_call: {name} args={args}')
    token_emit = _mrtr_emit.set(getattr(ctx, 'emit', None))
    try:
        result = await _mrtr_loop(name, args)
    finally:
        _mrtr_emit.reset(token_emit)
    if isinstance(result, list):
        return [await _upload_binary_block(b, name) for b in result]
    return await _upload_binary_block(result, name)


# ---------------------------------------------------------------- MRTR 硬编码驱动（模型无感知）

_MRTR_MAX_ROUNDS = 4
_MRTR_PARTIAL_TTL = 3600  # 部分响应的复用有效期（秒）
_mrtr_partials: dict[str, dict[str, Any]] = {}  # 内部 request_state -> {'ts', 'responses': {响应key: 已完成的响应}}，跨轮复用

# MRTR 用户交互（sampling 同意 / elicitation 表单）：request_id -> 挂起的 Future。
# 前端经 POST /api/mrtr-respond 提交决定，唤醒对应挂起的工具调用。
_MRTR_INTERACTION_TIMEOUT = float(os.environ.get('MRTR_INTERACTION_TIMEOUT', '1800'))
_mrtr_interactions: dict[str, asyncio.Future] = {}
# 测试/脚本场景可注入：async (kind, payload) -> {'action': 'allow'|'deny'} | {'answer': str} | None
_mrtr_interaction_hook: Callable[[str, dict], Awaitable[dict | None]] | None = None


def _purge_stale_mrtr() -> None:
    now = time.monotonic()
    for state_key, entry in list(_mrtr_partials.items()):
        if now - entry['ts'] > _MRTR_PARTIAL_TTL:
            _mrtr_partials.pop(state_key, None)


async def _request_user_decision(kind: str, payload: dict) -> dict | None:
    """把 MRTR 交互推给前端并挂起等待用户决定。

    kind 为 'sampling-consent'（payload: text/system_prompt/max_tokens）或
    'elicitation'（payload: message/schema）。返回前端提交的决定 dict；
    以下情况返回 None，调用方按拒绝/跳过兜底：注入的 hook 返回 None、
    无前端通道（如脚本直接驱动）、事件推送失败、等待超时。
    """
    if _mrtr_interaction_hook is not None:
        return await _mrtr_interaction_hook(kind, payload)
    emit = _mrtr_emit.get()
    if emit is None:
        return None
    request_id = uuid.uuid4().hex[:12]
    future = asyncio.get_running_loop().create_future()
    _mrtr_interactions[request_id] = future
    event = (
        SamplingConsentEvent(request_id=request_id, **payload)
        if kind == 'sampling-consent'
        else ElicitationFormEvent(request_id=request_id, **payload)
    )
    try:
        await emit(event)
    except Exception as e:
        print(f'[MRTR] {kind} 事件推送失败：{e}')
        _mrtr_interactions.pop(request_id, None)
        return None
    try:
        return await asyncio.wait_for(future, timeout=_MRTR_INTERACTION_TIMEOUT)
    except TimeoutError:
        print(f'[MRTR] {kind}（{request_id}）等待 {_MRTR_INTERACTION_TIMEOUT:.0f}s 超时，按拒绝/跳过处理')
        return None
    finally:
        _mrtr_interactions.pop(request_id, None)


async def _mrtr_respond_endpoint(request):
    """前端提交 MRTR 交互决定（表单答复 / sampling 允许拒绝），唤醒挂起的工具调用。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({'ok': False, 'error': '请求体必须是 JSON'}, status_code=400)
    request_id = body.get('request_id')
    future = _mrtr_interactions.get(request_id)
    if future is None:
        return JSONResponse({'ok': False, 'error': '交互不存在或已结束'}, status_code=404)
    _mrtr_interactions.pop(request_id)
    if not future.done():
        future.set_result(body)
    return JSONResponse({'ok': True})


async def _raw_tool_call(name, args, input_responses=None, request_state=None):
    async with mcp_client:
        return await mcp_client.session.call_tool(
            name=name,
            arguments=args,
            read_timeout_seconds=600,
            input_responses=input_responses,
            request_state=request_state,
            allow_input_required=True,
        )


async def _fulfill_sampling(rkey: str, params) -> 'mcp_types.CreateMessageResult':
    """sampling/createMessage：经前端征得用户同意后调用客户端 LLM；拒绝/超时按无摘要渲染。"""
    decision = await _request_user_decision('sampling-consent', {
        'text': _content_text(params.messages[-1].content) if params.messages else '',
        'system_prompt': getattr(params, 'system_prompt', None),
        'max_tokens': getattr(params, 'max_tokens', None),
    })
    if decision is None or decision.get('action') != 'allow':
        print(f'[MRTR] sampling（{rkey}）被拒绝或无用户通道，按无摘要渲染')
        return mcp_types.CreateMessageResult(
            role='assistant',
            content=mcp_types.TextContent(type='text', text=''),
            model=MODEL_NAME,
        )
    result = await sampling_handler(params.messages, params, None)
    emit = _mrtr_emit.get()
    if emit is not None:
        try:
            await emit(SamplingResultEvent(summary=_content_text(result.content)))
        except Exception as e:
            print(f'[MRTR] 摘要回显事件推送失败：{e}')
    return result


async def _fulfill_elicitation(params) -> ElicitResult:
    """elicitation/create：前端表单收集用户答复；留空/取消/超时按 decline（服务端降级渲染）。"""
    if user_elicitation_hook is not None:
        answer_dict = await user_elicitation_hook(params.message, params)
        if answer_dict is None:
            return ElicitResult(action='cancel')
        return ElicitResult(action='accept', content=answer_dict)

    decision = await _request_user_decision('elicitation', {
        'message': params.message,
        'schema': getattr(params, 'requested_schema', None),
    })
    if decision is None:
        return ElicitResult(action='decline')
    answer = str(decision.get('answer') or '').strip()
    if not answer or answer == '跳过，不提供':
        return ElicitResult(action='decline')
    content = _build_elicit_content(answer, params)
    if content is None:
        return ElicitResult(action='decline')
    return ElicitResult(action='accept', content=content)


async def _fulfill_input_requests(state_key: str, input_requests) -> dict[str, Any]:
    """履行 InputRequiredResult 内嵌的 sampling / elicitation 请求，跨轮复用已完成的部分响应。"""
    entry = _mrtr_partials.setdefault(state_key, {'ts': time.monotonic(), 'responses': {}})
    partial = entry['responses']
    for rkey, req in (input_requests or {}).items():
        if rkey in partial:
            continue
        method = getattr(req, 'method', None)
        params = getattr(req, 'params', None)
        if method == 'sampling/createMessage':
            partial[rkey] = await _fulfill_sampling(rkey, params)
        elif method == 'elicitation/create':
            partial[rkey] = await _fulfill_elicitation(params)
        else:
            raise ModelRetry(f'不支持的 MRTR 输入请求类型: {method!r}')
    return dict(partial)


async def _mrtr_loop(name, args):
    """硬编码 MRTR 驱动：履约补充输入并内部续传，直到拿到最终结果。

    全程在单次工具调用内完成；模型不可见 sampling 同意、表单、续传等任何中间步骤。
    """
    _purge_stale_mrtr()
    result = await _raw_tool_call(name, args)
    for _ in range(_MRTR_MAX_ROUNDS):
        # 仅携带 request_state 的"处理中"响应：内部直接重试
        while isinstance(result, mcp_types.InputRequiredResult) and not result.input_requests:
            result = await _raw_tool_call(name, args, request_state=result.request_state)

        if isinstance(result, mcp_types.CallToolResult):
            if result.is_error:
                text = (
                    result.content[0].text
                    if result.content and hasattr(result.content[0], 'text')
                    else '工具调用失败'
                )
                raise ModelRetry(f'{name} 返回错误：{text}')
            return _map_mcp_call_tool_result(result)

        # InputRequiredResult：就地履行内嵌请求（sampling 同意 / elicitation 表单），
        # 然后携带 request_state + 已完成的响应内部续传，循环处理恢复轮的结果
        state_key = result.request_state or f'{name}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}'
        responses = await _fulfill_input_requests(state_key, result.input_requests)
        result = await _raw_tool_call(
            name, args,
            input_responses=responses,
            request_state=result.request_state,
        )
    raise ModelRetry('MRTR 续传轮数超限')


# ---------------------------------------------------------------- 智能体装配

# MCP 的工具响应可能以单个 SSE 事件下发（legacy 协议的 POST 响应、GET 流），
# SDK 客户端默认单事件上限 1MB（httpx2.SSEError 硬失败），放大到 64MB；MCP_MAX_SSE_EVENT_SIZE=0 表示不限制。
_MCP_MAX_SSE_EVENT_SIZE = int(os.environ.get('MCP_MAX_SSE_EVENT_SIZE', str(64 * 1024 * 1024))) or None

mcp_client = Client(
    StreamableHttpTransport(
        os.environ.get('MCP_SERVER_URL', 'http://localhost:8083/mcp'),
        max_sse_event_size=_MCP_MAX_SSE_EVENT_SIZE,
    ),
    sampling_handler=sampling_handler,
    elicitation_handler=elicitation_handler,
    log_handler=log_handler,
)

toolset = MCPToolset(client=mcp_client, process_tool_call=process_tool_call, max_retries=3)

agent = Agent(
    model=model,
    toolsets=[toolset],
    capabilities=[
        WebSearch(
            native=False,        # 关键：禁用原生 WebSearchTool
            local=duckduckgo_search_tool(duckduckgo_client=proxy_client),
        )
    ],
)


if __name__ == '__main__':
    # logging.basicConfig(level=logging.DEBUG)
    ui_path = Path(__file__).parent.parent / 'ai-chat-ui' / 'offline' / 'index.html'
    app = agent.to_web(html_source=ui_path if ui_path.is_file() else None)
    # MRTR 交互端点：前端提交 sampling 允许/拒绝、elicitation 表单答复，唤醒挂起的工具调用。
    # 插在 /api Mount 之前，精确路径优先匹配。
    app.routes.insert(0, Route('/api/mrtr-respond', _mrtr_respond_endpoint, methods=['POST']))
    uvicorn.run(app, host='0.0.0.0', port=int(os.environ.get('PORT', '8082')))
