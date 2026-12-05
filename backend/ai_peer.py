"""GamesAI hub 客户端（peer）。

- 作为后端常驻连接运行，由 main.py 的 lifespan 启动 / 停止；
- 只连接内网 / WSS，不对公网暴露，浏览器永远不直连；
- 向上层提供 request / 流事件 / 取消，具体协议细节封装在本文件内。
"""
import asyncio
import json
import uuid
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from data import read_config

# config.json 中 gamesai 段的默认值；已有配置文件缺字段时逐项回退到这里。
DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "url": "ws://127.0.0.1:8080",
    "app": "whs_webpage",
    "server": "whs_webpage",
    "token": "",
    "version": "1.0.0",
    "connect_timeout": 10.0,
    "request_timeout": 20.0,
    "stream_idle_timeout": 180.0,
}

# AI 必需的能力；缺任意一个就不能提供完整功能。
REQUIRED_FEATURES = ("ai_stream", "session_api")

# 握手阶段连接失败后的重连间隔上限（秒）。
MAX_RECONNECT_DELAY = 30.0


class AiPeerError(Exception):
    """带业务错误码的 peer 异常。

    :param code: 对外错误码（例如 ``ai_busy``）。
    :param retryable: 是否适合让前端稍后重试。
    :param fatal: 是否为不可恢复的启动错误；True 时停止自动重连。
    """

    def __init__(self, code: str, message: str = "", retryable: bool = False, fatal: bool = False):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = retryable
        self.fatal = fatal


def _merge_config(raw: dict | None) -> dict:
    """把配置里的 gamesai 段与默认值合并；忽略值为 None 的项。"""
    merged = dict(DEFAULT_CONFIG)
    for key, value in (raw or {}).items():
        if value is not None:
            merged[key] = value
    return merged


def _close_error(
    code: int | None, app: str = "whs_webpage", server: str = "whs_webpage"
) -> AiPeerError:
    """把 hub 的永久性关闭码转成不再重连的提示。"""
    if code == 4005:
        return AiPeerError(
            "hub_app_rejected",
            f"hub 未放行 {app}：请检查 allow_app_id 是否包含 {app}",
            fatal=True,
        )
    if code == 4007:
        return AiPeerError(
            "hub_enroll_required",
            f"hub 要求节点授权：先在 hub 执行 !!gamesai node token {server}，"
            "再把 token 写入 config.json 并重启后端",
            fatal=True,
        )
    if code == 4001:
        return AiPeerError(
            "hub_token_invalid",
            f"hub 拒绝 token（未知或已撤销）：请在 hub 重新执行 !!gamesai node token {server}，"
            "更新 config.json 后重启后端",
            fatal=True,
        )
    if code == 4008:
        return AiPeerError(
            "hub_token_expired",
            f"hub 拒绝 token（已过期）：请在 hub 重新执行 !!gamesai node token {server}，"
            "更新 config.json 后重启后端",
            fatal=True,
        )
    return AiPeerError("ai_unavailable", "与 GamesAI 的连接已断开", retryable=True)


class GamesAIPeer:
    """GamesAI hub 的单连接客户端，进程内复用一个实例。"""

    def __init__(self):
        self._config: dict = dict(DEFAULT_CONFIG)
        self._task: asyncio.Task | None = None
        self._ws = None
        self._connected = False
        self._stopping = False
        self._hub_name = ""
        self._features: set[str] = set()
        self._last_error = ""
        self._pending: dict[str, asyncio.Future] = {}
        self._streams: dict[str, asyncio.Queue] = {}
        # (uid, 前端 chat_id) -> hub stream_id；按用户隔离，避免多用户 / 多标签页互相覆盖
        self._chat_streams: dict[tuple[int, str], str] = {}
        # 延迟到事件循环存在时创建，避免在模块导入阶段绑定到错误的 loop
        self._send_lock: asyncio.Lock | None = None

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self._config.get("enabled"))

    @property
    def available(self) -> bool:
        """已连接且握手里声明了 AI 必需能力。"""
        return self._connected and all(feature in self._features for feature in REQUIRED_FEATURES)

    @property
    def stream_idle_timeout(self) -> float:
        return float(self._config.get("stream_idle_timeout") or 180.0)

    def status(self) -> dict:
        """供 /api/ai/status 使用的只读状态，不含 token。"""
        return {
            "enabled": self.enabled,
            "connected": self._connected,
            "available": self.available,
            "hub": self._hub_name,
            "features": sorted(self._features),
            "error": self._last_error,
        }

    # ------------------------------------------------------------------
    # 生命周期（由 main.py 的 lifespan 调用）
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """读取配置并启动常驻连接任务；未启用时直接返回。"""
        raw = read_config() or {}
        raw_gamesai = raw.get("gamesai")
        self._config = _merge_config(raw_gamesai)
        if raw_gamesai is None:
            print(
                "[gamesai] config.json 缺少 gamesai 段，按未启用处理；"
                "需要时请参考 data/__init__.py 的默认结构补上",
                flush=True,
            )
            return
        if not self.enabled:
            print("[gamesai] 未启用（config.json 的 gamesai.enabled 为 false）", flush=True)
            return
        if not str(self._config.get("url") or "").strip():
            self._last_error = "hub 地址为空"
            print("[gamesai] 未配置 hub 地址，跳过连接", flush=True)
            return
        # token 为空时仍然启动：先以 enroll 模式向 hub 登记，等运维签发 token 后再重启
        self._stopping = False
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        self._task = asyncio.create_task(self._run(), name="gamesai-peer")
        print(f"[gamesai] 已启动，目标 {self._config.get('url')}", flush=True)

    async def stop(self) -> None:
        """停止连接任务并断开连接。"""
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        await self._close_ws()
        self._fail_pending("ai_unavailable", "服务已停止")
        print("[gamesai] 已停止", flush=True)

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        self._connected = False
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 连接与读取
    # ------------------------------------------------------------------
    async def _run(self) -> None:
        """连接失败后按指数退避重连；不可恢复的启动错误则停止重连。"""
        delay = 1.0
        while not self._stopping:
            try:
                await self._connect_and_read()
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except AiPeerError as exc:
                self._last_error = exc.message
                print(f"[gamesai] {exc.code}: {exc.message}", flush=True)
                if exc.fatal:
                    print("[gamesai] 已停止自动重连，请按提示处理后重启后端", flush=True)
                    break
            except Exception as exc:  # noqa: BLE001 - 网络异常按可恢复处理
                # 对外只给稳定的提示，避免把 hub 的内部地址等细节带到前端
                self._last_error = "无法连接 GamesAI hub（网络或地址错误）"
                print(f"[gamesai] 连接中断：{type(exc).__name__}: {exc}", flush=True)
            finally:
                self._connected = False
                self._fail_pending("ai_unavailable", "与 GamesAI 的连接已断开")
            if self._stopping:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _connect_and_read(self) -> None:
        """建立连接、完成握手，然后持续读取帧直到断开。

        token 为空时 hello 带 ``enroll: true``，让 hub 记录 pending，
        之后才能用 ``!!gamesai node token whs_webpage`` 签发。
        """
        url = str(self._config.get("url") or "").strip()
        token = str(self._config.get("token") or "").strip()
        app = str(self._config.get("app") or "whs_webpage")
        server = str(self._config.get("server") or app)
        async with websockets.connect(
            url,
            open_timeout=float(self._config.get("connect_timeout") or 10.0),
            ping_interval=20,
            ping_timeout=20,
            max_size=2 * 1024 * 1024,
        ) as ws:
            self._ws = ws
            hello = {
                "type": "hello",
                "app": str(self._config.get("app") or "whs_webpage"),
                "protocol": 1,
                "server": str(self._config.get("server") or "whs_webpage"),
                "version": str(self._config.get("version") or "1.0.0"),
                "features": list(REQUIRED_FEATURES),
                "token": token,
            }
            if not token:
                hello["enroll"] = True
            await ws.send(json.dumps(hello, ensure_ascii=False))
            try:
                raw = await asyncio.wait_for(
                    ws.recv(), timeout=float(self._config.get("connect_timeout") or 10.0)
                )
            except ConnectionClosed as exc:
                raise _close_error(getattr(exc, "code", None), app, server) from exc
            first = json.loads(raw)
            if not isinstance(first, dict):
                raise AiPeerError("ai_handshake_failed", "GamesAI hub 握手失败", fatal=True)
            if first.get("type") == "enroll_pending":
                raise AiPeerError(
                    "enroll_pending",
                    "节点待授权：请在 GamesAI hub 执行 !!gamesai node token whs_webpage，"
                    "把 token 写入 config.json 的 gamesai.token 后重启后端",
                    fatal=True,
                )
            if first.get("type") != "hello_ack":
                raise AiPeerError("ai_handshake_failed", "GamesAI hub 握手失败", fatal=True)
            self._features = {
                str(item) for item in (first.get("features") or []) if isinstance(item, str)
            }
            self._hub_name = str(first.get("hub") or "")
            self._connected = True
            self._last_error = ""
            print(
                f"[gamesai] 已连接 hub {self._hub_name or '?'}，features={sorted(self._features)}",
                flush=True,
            )
            if not self.available:
                print("[gamesai] hub 未声明 ai_stream / session_api，AI 功能不可用", flush=True)
            try:
                async for raw in ws:
                    self._dispatch(raw)
            except ConnectionClosed as exc:
                raise _close_error(getattr(exc, "code", None), app, server) from exc

    def _dispatch(self, raw) -> None:
        """分发一帧：reply 交给等待中的请求，ai_stream 事件交给对应队列。"""
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        frame_type = msg.get("type")
        if frame_type == "reply":
            request_id = str(msg.get("request_id") or "")
            future = self._pending.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result(msg)
            return
        if frame_type == "event" and msg.get("action") == "ai_stream":
            data = msg.get("data")
            if not isinstance(data, dict):
                return
            key = str(data.get("client_request_id") or "")
            queue = self._streams.get(key)
            if queue is not None:
                queue.put_nowait(data)

    def _fail_pending(self, code: str, message: str) -> None:
        """连接断开时唤醒所有等待中的请求，避免调用方一直等到超时。"""
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(AiPeerError(code, message, retryable=True))
        self._pending.clear()
        for queue in list(self._streams.values()):
            queue.put_nowait({"kind": "end", "ok": False, "error": message})

    # ------------------------------------------------------------------
    # 请求 / 流
    # ------------------------------------------------------------------
    async def request(self, action: str, data: dict, timeout: float | None = None) -> dict:
        """发送一条 action 请求并等待 reply，返回 reply.data。

        :raises AiPeerError: 未连接、超时或 hub 返回 ok=false。
        """
        if not self._connected or self._ws is None:
            raise AiPeerError("ai_unavailable", "尚未连接 GamesAI", retryable=True)
        request_id = f"whs#{uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[request_id] = future
        frame = {
            "type": "message",
            "request_id": request_id,
            "action": action,
            "data": data,
        }
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(frame, ensure_ascii=False))
            reply = await asyncio.wait_for(
                future, timeout=timeout or float(self._config.get("request_timeout") or 20.0)
            )
        except asyncio.TimeoutError as exc:
            raise AiPeerError("ai_timeout", "GamesAI 未在预期时间内响应", retryable=True) from exc
        finally:
            self._pending.pop(request_id, None)

        if not reply.get("ok"):
            error = str(reply.get("error") or "ai_failed")
            retryable = error == "busy"
            raise AiPeerError(error, error, retryable=retryable)
        result = reply.get("data")
        return result if isinstance(result, dict) else {}

    def open_stream(self, client_request_id: str) -> asyncio.Queue:
        """为一次提问注册事件队列；同一 client_request_id 会被覆盖。"""
        queue: asyncio.Queue = asyncio.Queue()
        self._streams[client_request_id] = queue
        return queue

    def close_stream(self, client_request_id: str) -> None:
        self._streams.pop(client_request_id, None)

    def bind_chat(self, uid: int, chat_id: str, stream_id: str) -> None:
        """记录 (uid, chat_id) -> hub stream_id，供取消接口使用。"""
        self._chat_streams[(uid, chat_id)] = stream_id

    def finish_chat(self, uid: int, chat_id: str) -> None:
        self._chat_streams.pop((uid, chat_id), None)

    async def cancel(self, uid: int, chat_id: str) -> bool:
        """取消自己发起的流；没有对应流时返回 False。"""
        stream_id = self._chat_streams.get((uid, chat_id))
        if not stream_id:
            return False
        return await self.cancel_stream(stream_id)

    async def cancel_stream(self, stream_id: str) -> bool:
        """按 hub stream_id 取消，不做归属校验（调用方负责校验）。"""
        if not stream_id:
            return False
        try:
            await self.request("ai_cancel", {"stream_id": stream_id}, timeout=8.0)
        except AiPeerError:
            return False
        return True
