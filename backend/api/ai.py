"""官网 AI 路由：把前端的 HTTP(S) 流式请求转成 GamesAI hub 的 ai_stream。

- 浏览器不直连 GamesAI，只与本后端通信；
- 后端按登录用户选择的游戏账号过滤会话，`sessions: all` 不会暴露给前端；
- 工具执行结果不返回前端，只返回工具名称与参数。
"""
# P-1（安全审计）：站点沿用当前用户的网站等级（min(4, permission)）原样发送，
# 不在站点侧加权限上限；实际可用工具等级依赖 hub 的
# websocket.peer_access.whs_webpage.permission（README「接入 GamesAI」示例为 2）。
# 缺少该条目时 hub 不会封顶，部署时必须显式配置并随 hub 版本复核。
import asyncio
import json
import re
import threading
import time
import uuid

from fastapi import APIRouter, Body, Depends
from fastapi.responses import StreamingResponse

from ai_peer import AiPeerError
from api.project import user_player_names
from main import ERROR_MESSAGES, ERROR_STATUS, _error_response, ai_peer, get_current_user
from security import SlidingWindowLimiter

router = APIRouter()

# 调用 AI 的最低网站权限（0=guest 1=user 2=player 3=admin 4=owner）
AI_MEMBER_PERMISSION = 2
# 单次提问上限，与 hub 的 32 KiB 保持一致
MAX_CONTENT_BYTES = 32 * 1024
# 同一 uid 每分钟最多 3 次提问；permission=4（owner）不限（P-4）
AI_RATE_LIMIT = 3
AI_RATE_WINDOW_SECONDS = 60
AI_CHAT_LIMITER = SlidingWindowLimiter(AI_RATE_LIMIT, AI_RATE_WINDOW_SECONDS)

# 同一 uid 同时只允许 1 条 SSE 活跃流：限“次数”之外再限并发占用（L-4）
MAX_ACTIVE_STREAMS_PER_UID = 1
_ACTIVE_STREAMS: dict[int, int] = {}
_ACTIVE_STREAMS_LOCK = threading.Lock()


def _acquire_ai_stream(uid: int) -> bool:
    with _ACTIVE_STREAMS_LOCK:
        current = int(_ACTIVE_STREAMS.get(int(uid)) or 0)
        if current >= MAX_ACTIVE_STREAMS_PER_UID:
            return False
        _ACTIVE_STREAMS[int(uid)] = current + 1
        return True


def _release_ai_stream(uid: int) -> None:
    with _ACTIVE_STREAMS_LOCK:
        current = int(_ACTIVE_STREAMS.get(int(uid)) or 0)
        if current <= 1:
            _ACTIVE_STREAMS.pop(int(uid), None)
        else:
            _ACTIVE_STREAMS[int(uid)] = current - 1

# 站点侧单轮总上限：最长 10 分钟、累计文本 4 MiB（P-5）
MAX_STREAM_SECONDS = 10 * 60
MAX_STREAM_TEXT_BYTES = 4 * 1024 * 1024

# chat_id 由前端生成，用于把 SSE 流与取消请求绑定
CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

# 读取会话记录：inline 上限 2 MiB（超过时只返回空历史，不阻塞聊天）
MAX_SESSION_BYTES = 2 * 1024 * 1024
SESSION_REQUEST_TIMEOUT = 20.0

# hub 的错误文本 -> 官网错误码 / 是否可重试
_ERROR_MAP: dict[str, tuple[str, bool]] = {
    "busy": ("ai_busy", True),
    "ai is not enabled for this app": ("ai_disabled", False),
    "content is too long": ("ai_content_too_long", False),
    "stream_required": ("ai_internal", False),
    "peer does not support ai_stream": ("ai_unsupported", False),
    "peer does not support session_api": ("ai_unsupported", False),
    "session_api_unavailable": ("ai_unavailable", True),
    "permission_denied": ("ai_forbidden", False),
    "unknown stream": ("ai_cancelled", False),
    "stream_too_large": ("ai_stream_too_large", False),
    "history:false is not supported": ("ai_internal", False),
    "user and content are required": ("ai_request_invalid", False),
    # ai_peer 自身产生的稳定错误码
    "ai_unavailable": ("ai_unavailable", True),
    "ai_timeout": ("ai_timeout", True),
}


def _map_error(error: str) -> tuple[str, bool]:
    """把 hub / peer 的字符串错误映射成官网错误码；未知错误归为 ai_failed。"""
    return _ERROR_MAP.get(error, ("ai_failed", False))


def _sse(event: str, data: dict) -> str:
    """拼一条 SSE 帧。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _fixed_error_message(code: str) -> dict:
    """SSE 错误使用固定的双语文案（P-7），不回显 hub 的原始错误。"""
    return ERROR_MESSAGES.get(code, ERROR_MESSAGES["ai_internal"])


def _sse_error(code: str, retryable: bool) -> str:
    """拼一条不泄露内部细节的 SSE error 帧。"""
    return _sse(
        "error",
        {"code": code, "message": _fixed_error_message(code), "retryable": retryable},
    )


def _chat_rate_limit_ok(user: dict) -> bool:
    """按 uid 做每分钟限流；permission=4（owner）不限制（P-4）。"""
    if int(user.get("permission") or 0) == 4:
        return True
    uid = int(user.get("uid") or 0)
    return AI_CHAT_LIMITER.allow(f"uid:{uid}")


@router.get("/api/ai/status")
def ai_status(user: dict | None = Depends(get_current_user)):
    """AI 服务状态：不含 token。

    匿名只返回 ``{enabled, available}``，避免暴露 hub 名称 / 能力 / 错误细节；
    已登录返回完整状态（P-8）。被封禁的账号由 get_current_user 统一抛 403。
    """
    full = ai_peer.status()
    if user is None:
        return {"enabled": bool(full.get("enabled")), "available": bool(full.get("available"))}
    return full


def _clean_session_text(value) -> str:
    """会话记录中的文本字段统一成字符串。"""
    if value is None:
        return ""
    return str(value)


def _build_session_rounds(messages) -> list[dict]:
    """把 hub 的 transcript 消息重建成「轮次」（user 提问 + 后续 assistant 回复）。

    - system / tool 消息不展示（工具执行结果不下发前端）；
    - 同一轮里可能有多个 assistant 消息（工具调用链），按顺序保留；
    - 每轮附带截断后的 ``preview`` 供左侧抽屉展示。
    """
    rounds: list[dict] = []
    current: dict | None = None
    for raw in messages or []:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "").strip()
        if role == "user":
            content = _clean_session_text(raw.get("content"))
            current = {"index": len(rounds) + 1, "user": content, "messages": []}
            rounds.append(current)
            current["messages"].append({"role": "user", "content": content})
            continue
        if role != "assistant":
            continue
        content = _clean_session_text(raw.get("content"))
        thinking = _clean_session_text(raw.get("reasoning_content"))
        tools: list[dict] = []
        for call in raw.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            if not isinstance(function, dict):
                function = {}
            tools.append({
                "id": _clean_session_text(call.get("id")),
                "name": _clean_session_text(function.get("name")),
                "arguments": _clean_session_text(function.get("arguments")),
            })
        if not content and not thinking and not tools:
            continue
        if current is None:
            current = {"index": len(rounds) + 1, "user": "", "messages": []}
            rounds.append(current)
        current["messages"].append({
            "role": "assistant",
            "content": content,
            "thinking": thinking,
            "tools": tools,
        })

    for item in rounds:
        preview = re.sub(r"\s+", " ", item.get("user") or "").strip()
        if not preview:
            for message in item.get("messages") or []:
                if message.get("role") == "assistant" and message.get("content"):
                    preview = re.sub(r"\s+", " ", message["content"]).strip()
                    if preview:
                        break
        item["preview"] = preview[:64] + ("…" if len(preview) > 64 else "")
    return rounds


@router.get("/api/ai/sessions")
async def ai_sessions(account: str = "", user: dict | None = Depends(get_current_user)):
    """读取当前用户某个游戏账号的 AI 会话（hub 每账号一条，内部包含多轮对话）。

    返回 ``{account, available, summary, rounds, total_rounds}``；没有历史时
    ``available=false`` 且 ``rounds=[]``（不视为错误）。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if int(user.get("permission") or 0) < AI_MEMBER_PERMISSION:
        return _error_response("ai_forbidden", 403)

    account = str(account or "").strip()
    names = user_player_names(user["uid"])
    if not names:
        return _error_response("ai_no_account", 400)
    if not account:
        return _error_response("ai_no_account", 400)
    if account not in names:
        return _error_response("ai_account_invalid", 400)

    empty = {"account": account, "available": False, "summary": None, "rounds": [], "total_rounds": 0}
    if not ai_peer.status()["available"]:
        return _error_response("ai_unavailable", 503)

    try:
        result = await ai_peer.request(
            "session_get",
            {
                "user": account,
                "view": "transcript",
                "inline": True,
                "max_bytes": MAX_SESSION_BYTES,
            },
            timeout=SESSION_REQUEST_TIMEOUT,
        )
    except AiPeerError as exc:
        if exc.code == "not_found":
            return empty
        if exc.code == "too_large":
            print(f"[ai] 会话 {account!r} 超过 {MAX_SESSION_BYTES} 字节，跳过历史加载", flush=True)
            return empty
        code, _ = _map_error(exc.code)
        return _error_response(code, ERROR_STATUS.get(code, 503))

    if not isinstance(result, dict) or result.get("ok") is False:
        error = str((result or {}).get("error") or "")
        if error in ("not_found", "too_large"):
            return empty
        code, _ = _map_error(error)
        return _error_response(code, ERROR_STATUS.get(code, 503))

    summary_raw = result.get("summary")
    summary = None
    if isinstance(summary_raw, dict):
        summary = {
            key: summary_raw.get(key)
            for key in ("saved_at", "model_id", "messages", "live", "restorable", "effective_model_id")
            if key in summary_raw
        }
    session_raw = result.get("session")
    messages = []
    if isinstance(session_raw, dict) and isinstance(session_raw.get("messages"), list):
        messages = session_raw["messages"]
    rounds = _build_session_rounds(messages)
    return {
        "account": account,
        "available": True,
        "summary": summary,
        "rounds": rounds,
        "total_rounds": len(rounds),
    }


@router.post("/api/ai/chat")
async def ai_chat(payload: dict = Body(...), user: dict | None = Depends(get_current_user)):
    """发起一次流式提问。

    校验全部在返回 StreamingResponse 之前完成，失败时返回普通的 JSON 错误；
    通过后再以 SSE 推送 start / thinking / delta / tool / notice / done / error。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if int(user.get("permission") or 0) < AI_MEMBER_PERMISSION:
        return _error_response("ai_forbidden", 403)

    content = str(payload.get("content") or "").strip()
    account = str(payload.get("account") or "").strip()
    chat_id = str(payload.get("chat_id") or "").strip()

    if not CHAT_ID_RE.match(chat_id):
        return _error_response("ai_request_invalid", 400)
    if not content:
        return _error_response("ai_content_empty", 400)
    if len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
        return _error_response("ai_content_too_long", 413)

    names = user_player_names(user["uid"])
    if not names:
        return _error_response("ai_no_account", 400)
    if account not in names:
        return _error_response("ai_account_invalid", 400)

    if not ai_peer.status()["available"]:
        return _error_response("ai_unavailable", 503)

    # P-4：鉴权与参数校验之后、任何 hub 请求之前按 uid 限流；owner 不限制
    if not _chat_rate_limit_ok(user):
        return _error_response("ai_rate_limited", 429)

    # 官网只校验“是否曾经有过会话”；没有历史就不放行
    try:
        listing = await ai_peer.request(
            "session_list",
            {"user": account, "include_live": False, "limit": 1},
        )
    except AiPeerError as exc:
        code, _ = _map_error(exc.code)
        return _error_response(code, ERROR_STATUS.get(code, 503))

    # hub 的嵌套失败：data.ok=false 时 error 才是真实原因，不能当成“没有历史”
    if listing.get("ok") is False:
        code, _ = _map_error(str(listing.get("error") or ""))
        return _error_response(code, ERROR_STATUS.get(code, 403))
    if not listing.get("sessions"):
        return _error_response("ai_no_session", 403)

    # 同一用户只允许一条活跃流，避免多标签页长期占住并发槽位
    if not _acquire_ai_stream(int(user["uid"])):
        return _error_response("ai_busy", 429)

    permission = min(4, max(0, int(user.get("permission") or 0)))
    generator = _stream_chat(
        uid=user["uid"],
        account=account,
        content=content,
        chat_id=chat_id,
        permission=permission,
    )
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "private, no-store",
            "Vary": "Authorization",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _stream_chat(*, uid: int, account: str, content: str, chat_id: str, permission: int):
    """把一次 ai_request 的事件转成 SSE。

    ``chat_id`` 只是前端的取消句柄；发给 hub 的 ``client_request_id`` 由后端生成，
    避免不同用户 / 标签页用相同 chat_id 时互相覆盖事件队列。

    P-5：站点侧还有单轮总时长（10 分钟）与累计文本（4 MiB）上限，超限时
    发送 error + done，并在 finally 中通知 hub 取消，避免继续消耗 LLM 额度。
    """
    client_request_id = f"whs#{uid}#{uuid.uuid4().hex}"
    queue = ai_peer.open_stream(client_request_id)
    stream_id = ""
    ended = False
    total_text_bytes = 0
    limit_code = ""
    deadline = time.monotonic() + MAX_STREAM_SECONDS

    def charge_text(text: str) -> bool:
        """累计本轮已发送的文本字节数；超过上限时返回 False。"""
        nonlocal total_text_bytes
        size = len(text.encode("utf-8"))
        if total_text_bytes + size > MAX_STREAM_TEXT_BYTES:
            return False
        total_text_bytes += size
        return True

    try:
        ack = await ai_peer.request(
            "ai_request",
            {
                "user": account,
                "player": account,
                "content": content,
                "stream": True,
                "permission": permission,
                "client_request_id": client_request_id,
                "use_public_data": False,
                "console": False,
            },
        )
        stream_id = str(ack.get("stream_id") or "")
        if stream_id:
            ai_peer.bind_chat(uid, chat_id, stream_id)
        yield _sse("start", {"chat_id": chat_id, "model": ack.get("model") or ""})

        idle = ai_peer.stream_idle_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"[ai] 本轮超过 {MAX_STREAM_SECONDS}s 上限，已停止", flush=True)
                raise asyncio.TimeoutError
            item = await asyncio.wait_for(queue.get(), timeout=min(idle, remaining))
            kind = str(item.get("kind") or "")
            if kind == "content_delta":
                text = str(item.get("text") or "")
                if not charge_text(text):
                    limit_code = "ai_stream_too_large"
                    break
                yield _sse("delta", {"text": text})
            elif kind == "reasoning_delta":
                text = str(item.get("text") or "")
                if not charge_text(text):
                    limit_code = "ai_stream_too_large"
                    break
                yield _sse("thinking", {"text": text})
            elif kind == "tool_call":
                # 只返回工具名称与参数，不返回执行结果
                arguments = str(item.get("arguments") or "")
                if not charge_text(arguments):
                    limit_code = "ai_stream_too_large"
                    break
                yield _sse(
                    "tool",
                    {
                        "id": item.get("tool_call_id") or "",
                        "name": item.get("tool_name") or "",
                        "arguments": arguments,
                    },
                )
            elif kind == "notice":
                text = str(item.get("text") or "")
                if not charge_text(text):
                    limit_code = "ai_stream_too_large"
                    break
                yield _sse("notice", {"text": text})
            elif kind == "end":
                # 站点侧队列溢出时注入的终止事件：hub 仍在推送，交由 finally 取消
                if not item.get("cancel_upstream"):
                    ended = True
                raw_error = str(item.get("error") or "")
                if not item.get("ok") and raw_error:
                    # 原始 hub 错误只写服务端日志（P-7），浏览器只收到固定文案
                    print(f"[ai] hub 流错误：{raw_error}", flush=True)
                    code, retryable = _map_error(raw_error)
                    if code == "ai_failed":
                        code, retryable = "ai_internal", False
                    yield _sse_error(code, retryable)
                yield _sse(
                    "done",
                    {
                        "ok": bool(item.get("ok")),
                        "stopped": bool(item.get("stopped")),
                        "rounds": int(item.get("rounds") or 0),
                        "usage": item.get("usage"),
                    },
                )
                break
        if limit_code:
            print(f"[ai] 本轮累计文本超过 {MAX_STREAM_TEXT_BYTES} 字节，已停止", flush=True)
            yield _sse_error(limit_code, False)
            yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    except asyncio.TimeoutError:
        yield _sse_error("ai_timeout", True)
        yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    except AiPeerError as exc:
        code, retryable = _map_error(exc.code)
        if code == "ai_failed":
            print(f"[ai] peer 错误：{exc.code}: {exc.message}", flush=True)
            code, retryable = "ai_internal", False
        yield _sse_error(code, retryable)
        yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    except Exception as exc:  # noqa: BLE001 - 兜底，避免流中断没有任何提示
        print(f"[ai] stream error: {type(exc).__name__}: {exc}", flush=True)
        yield _sse_error("ai_internal", False)
        yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    finally:
        _release_ai_stream(uid)
        ai_peer.close_stream(client_request_id)
        if stream_id and not ended:
            # 浏览器断开或提前结束时，尽量通知 hub 停止本轮
            try:
                task = asyncio.create_task(ai_peer.cancel_stream(stream_id))
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            except RuntimeError:
                pass
        ai_peer.finish_chat(uid, chat_id)


@router.post("/api/ai/cancel")
async def ai_cancel(payload: dict = Body(...), user: dict | None = Depends(get_current_user)):
    """取消当前用户自己发起的一轮 AI。"""
    if user is None:
        return _error_response("unauthorized", 401)
    chat_id = str(payload.get("chat_id") or "").strip()
    if not CHAT_ID_RE.match(chat_id):
        return _error_response("ai_request_invalid", 400)
    ok = await ai_peer.cancel(user["uid"], chat_id)
    if not ok:
        return _error_response("ai_cancel_failed", 400)
    return {"ok": True}
