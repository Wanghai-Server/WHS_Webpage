"""官网 AI 路由：把前端的 HTTP(S) 流式请求转成 GamesAI hub 的 ai_stream。

- 浏览器不直连 GamesAI，只与本后端通信；
- 后端按登录用户选择的游戏账号过滤会话，`sessions: all` 不会暴露给前端；
- 工具执行结果不返回前端，只返回工具名称与参数。
"""
import asyncio
import json
import re
import uuid

from fastapi import APIRouter, Body, Depends
from fastapi.responses import StreamingResponse

from ai_peer import AiPeerError
from api.project import user_player_names
from main import ERROR_STATUS, _error_response, ai_peer, get_current_user

router = APIRouter()

# 调用 AI 的最低网站权限（0=guest 1=user 2=player 3=admin 4=owner）
AI_MEMBER_PERMISSION = 2
# 单次提问上限，与 hub 的 32 KiB 保持一致
MAX_CONTENT_BYTES = 32 * 1024

# chat_id 由前端生成，用于把 SSE 流与取消请求绑定
CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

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
}


def _map_error(error: str) -> tuple[str, bool]:
    """把 hub 的字符串错误映射成官网错误码。"""
    return _ERROR_MAP.get(error, ("ai_failed", False))


def _sse(event: str, data: dict) -> str:
    """拼一条 SSE 帧。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/api/ai/status")
def ai_status():
    """AI 服务状态：是否启用、是否已连接、hub 能力。不含 token。"""
    return ai_peer.status()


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
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _stream_chat(*, uid: int, account: str, content: str, chat_id: str, permission: int):
    """把一次 ai_request 的事件转成 SSE。

    ``chat_id`` 只是前端的取消句柄；发给 hub 的 ``client_request_id`` 由后端生成，
    避免不同用户 / 标签页用相同 chat_id 时互相覆盖事件队列。
    """
    client_request_id = f"whs#{uid}#{uuid.uuid4().hex}"
    queue = ai_peer.open_stream(client_request_id)
    stream_id = ""
    ended = False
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
            item = await asyncio.wait_for(queue.get(), timeout=idle)
            kind = str(item.get("kind") or "")
            if kind == "content_delta":
                yield _sse("delta", {"text": item.get("text") or ""})
            elif kind == "reasoning_delta":
                yield _sse("thinking", {"text": item.get("text") or ""})
            elif kind == "tool_call":
                # 只返回工具名称与参数，不返回执行结果
                yield _sse(
                    "tool",
                    {
                        "id": item.get("tool_call_id") or "",
                        "name": item.get("tool_name") or "",
                        "arguments": item.get("arguments") or "",
                    },
                )
            elif kind == "notice":
                yield _sse("notice", {"text": item.get("text") or ""})
            elif kind == "end":
                ended = True
                if not item.get("ok") and item.get("error"):
                    code, retryable = _map_error(str(item.get("error")))
                    yield _sse(
                        "error",
                        {"code": code, "message": str(item.get("error")), "retryable": retryable},
                    )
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
    except asyncio.TimeoutError:
        yield _sse("error", {"code": "ai_timeout", "message": "AI 响应超时", "retryable": True})
        yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    except AiPeerError as exc:
        code, retryable = _map_error(exc.code)
        yield _sse("error", {"code": code, "message": exc.message, "retryable": retryable})
        yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    except Exception as exc:  # noqa: BLE001 - 兜底，避免流中断没有任何提示
        print(f"[ai] stream error: {type(exc).__name__}: {exc}", flush=True)
        yield _sse(
            "error",
            {"code": "ai_internal", "message": "AI 服务内部错误", "retryable": False},
        )
        yield _sse("done", {"ok": False, "stopped": False, "rounds": 0, "usage": None})
    finally:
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
