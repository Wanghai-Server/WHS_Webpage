"""后端 WS 命令服务：与 MCDR 插件（mcdr2web）双向通信。

安全设计（H-6）：
- 仅监听环回地址 127.0.0.1:<ws_port>（端口与共享 token 来自 data/config.json）；
- 连接建立后必须先发送 ``{"type": "hello", "token": "<ws_token>"}`` 完成鉴权，
  鉴权失败立即关闭；未配置 ``ws_token`` 时整个服务不启动（fail-closed）；
- 通过 ``origins=[]`` 拒绝任何带 Origin 头的浏览器连接（MCDR 客户端不带 Origin）；
- 后端主动请求只发给单个客户端，且响应必须来自同一个连接（防止其它连接冒充）；
- 统一消息格式（JSON）：
    请求:  ``{"request_id": <str>, "command": <str>, "data": <可选>}``
    响应:  ``{"request_id": <str>, "success": <bool>, "data": <可选>}``
"""
import asyncio
import hmac
import json
import uuid
from typing import Any

import websockets

# 鉴权失败 / 非 GamesAI 客户端使用的自定义关闭码
CLOSE_UNAUTHORIZED = 4401
CLOSE_BAD_FRAME = 4400
HANDSHAKE_TIMEOUT = 10.0


class WsCommandServer:
    """独立 WS 命令服务（在 FastAPI lifespan 中启动/停止）。"""

    def __init__(self, host: str, port: int, token: str = ""):
        self.host = host
        self.port = port
        self._token = str(token or "")
        self._router: dict[str, callable] = {}
        self._connections: set = set()
        # request_id -> (future, 期望回复的连接)
        self._pending: dict[str, tuple[asyncio.Future, Any]] = {}
        self._server = None
        # 内置测试指令
        self.register("ping")(self._handle_ping)

    @property
    def has_clients(self) -> bool:
        """当前是否至少有一个已连接的 MCDR 客户端（供依赖 MCDR 的接口做离线判断）。"""
        return bool(self._connections)

    # ------------------------------------------------------------------
    # 指令注册
    # ------------------------------------------------------------------
    def register(self, command: str):
        """注册服务端指令处理器（处理客户端发来的请求）。"""
        def decorator(func):
            self._router[command] = func
            return func
        return decorator

    async def _handle_ping(self, data):
        return "pong"

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """启动监听（调用后开始接受连接）；未配置 token 时不监听。"""
        if not self._token:
            print(
                "[ws-server] 未配置 ws_token，已禁用 WS 命令服务"
                "（请在 data/config.json 写入 ws_token 并与 mcdr2web.json 保持一致）",
                flush=True,
            )
            return
        # origins=[None]：只接受「不带 Origin 头」的客户端（MCDR 插件），
        # 浏览器页面一定会带 Origin，因此无法连入；token 鉴权是第二道防线。
        self._server = await websockets.serve(
            self._handle_connection, self.host, self.port, origins=[None]
        )
        print(f"[ws-server] 监听 ws://{self.host}:{self.port}（需要 token 鉴权）", flush=True)

    async def stop(self) -> None:
        """关闭服务并等待监听结束。"""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            print("[ws-server] 已停止", flush=True)

    async def wait_until_closed(self) -> None:
        """阻塞直到服务关闭（供 lifespan 中的常驻任务持有）。"""
        if self._server is not None:
            await self._server.wait_closed()

    # ------------------------------------------------------------------
    # 连接处理
    # ------------------------------------------------------------------
    def _authorized(self, hello: Any) -> bool:
        """校验 hello 帧里的共享 token（常量时间比较）。"""
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            return False
        given = str(hello.get("token") or "")
        try:
            return hmac.compare_digest(given.encode("utf-8"), self._token.encode("utf-8"))
        except Exception:
            return False

    async def _handle_connection(self, ws):
        # 先完成鉴权握手：第一条消息必须是带正确 token 的 hello
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=HANDSHAKE_TIMEOUT)
        except Exception:
            await _safe_close(ws, CLOSE_UNAUTHORIZED, "auth required")
            return
        try:
            hello = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            await _safe_close(ws, CLOSE_BAD_FRAME, "hello must be JSON")
            return
        if not self._authorized(hello):
            print("[ws-server] 拒绝未通过鉴权的连接", flush=True)
            await _safe_close(ws, CLOSE_UNAUTHORIZED, "unauthorized")
            return
        await ws.send(json.dumps({"type": "hello_ack", "ok": True}))

        self._connections.add(ws)
        print(f"[ws-server] 客户端已连接（当前 {len(self._connections)}）", flush=True)
        try:
            async for raw in ws:
                await self._handle_message(ws, raw)
        except websockets.exceptions.ConnectionClosed:
            pass
        except Exception as exc:
            print(f"[ws-server] 连接异常: {type(exc).__name__}: {exc}", flush=True)
        finally:
            self._connections.discard(ws)
            # 该连接上等待中的请求立即失败，避免调用方一直等到超时
            for request_id, (future, expected) in list(self._pending.items()):
                if expected is ws and not future.done():
                    future.set_exception(ConnectionError("客户端已断开"))
                    self._pending.pop(request_id, None)
            print(f"[ws-server] 客户端断开（剩余 {len(self._connections)}）", flush=True)

    async def _handle_message(self, ws, raw: str) -> None:
        """处理一条客户端消息：要么是客户端请求，要么是对服务端请求的响应。"""
        try:
            payload: dict[str, Any] = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            print(f"[ws-server] 收到非法消息: {str(raw)[:200]!r}", flush=True)
            return
        request_id = payload.get("request_id")
        if "success" in payload:
            # 对服务端主动请求的响应：只接受发起该请求的那个连接
            entry = self._pending.pop(request_id, None)
            if entry is not None:
                future, expected = entry
                if expected is ws and not future.done():
                    future.set_result(payload)
                elif not future.done():
                    # 来源不符：丢弃并保持等待（由超时兜底）
                    self._pending[request_id] = entry
            return
        command = payload.get("command")
        if not request_id or not command:
            return
        handler = self._router.get(command)
        try:
            if handler is None:
                raise ValueError(f"未知指令: {command}")
            result = await handler(payload.get("data"))
            await ws.send(json.dumps({
                "request_id": request_id,
                "success": True,
                "data": result,
            }, ensure_ascii=False))
        except Exception as exc:
            print(
                f"[ws-server] 指令 {command} 执行失败: {type(exc).__name__}: {exc}",
                flush=True,
            )
            try:
                await ws.send(json.dumps({
                    "request_id": request_id,
                    "success": False,
                    "data": str(exc),
                }, ensure_ascii=False))
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 服务端主动请求（等待客户端返回返回体）
    # ------------------------------------------------------------------
    async def request(self, command: str, data=None, timeout: float = 10.0) -> dict:
        """向已连接的客户端发送请求，等待其响应，返回完整响应 dict。"""
        if not self._connections:
            raise ConnectionError("无已连接的 MCDR 客户端")
        request_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        # 只发给一个客户端（正常部署只有一个 MCDR 实例），并绑定响应来源
        target = next(iter(self._connections))
        self._pending[request_id] = (future, target)
        message = json.dumps({
            "request_id": request_id,
            "command": command,
            "data": data,
        }, ensure_ascii=False)
        try:
            await target.send(message)
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(request_id, None)


async def _safe_close(ws, code: int, reason: str) -> None:
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass
