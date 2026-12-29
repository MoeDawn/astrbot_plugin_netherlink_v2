# -*- coding: utf-8 -*-
"""WS 服务端：多端口监听、握手鉴权、心跳看门狗、帧路由与断开清理。

与旧版相比的稳定性改动：

* **端口绑定失败会重试**（1→30 秒退避）。AstrBot 重启/热重载时旧 socket
  可能还在 TIME_WAIT，旧实现只打一条 ERROR 就永久放弃监听，MC 端于是
  永远连不上；现在会一直重试到绑定成功或插件卸载。
* **握手超时**：连上却不发 hello 的连接 15 秒后关闭，不再占着 handler。
* **应用层心跳看门狗**：MC 端每 15 秒发 heartbeat；90 秒收不到任何帧
  就主动关闭半开连接，释放资源。
* **固定节拍的 WS Ping**（2026-12-28）：每 10 秒给 MC 端发一个 Ping，与收没收到
  消息无关。aiohttp 自己的 heartbeat 是「30 秒没收到消息」才发，MC 端每 15 秒
  一帧心跳，正常时它从不发 —— AstrBot → MC 这个方向于是可能几分钟没有一个包，
  被线路上的网关当成空闲连接掐掉（面板服上「连上约 60 秒就断」）。
* **并行关闭**：卸载时对所有活连接 `gather` 关闭，不再逐条等满超时。
* 握手成功后回一帧 `hello_ack`（旧端忽略未知帧，不破坏兼容）。
"""

from __future__ import annotations

import asyncio
import json

import aiohttp
from aiohttp import web

from astrbot.api import logger

try:
    from .protocol import CmdResult, McConn
except ImportError:  # 插件以顶层模块方式加载时
    from protocol import CmdResult, McConn

WS_SHUTDOWN_TIMEOUT = 3.0
WS_CLOSE_TIMEOUT = 2.0
HANDSHAKE_TIMEOUT = 15.0
HEARTBEAT_TIMEOUT = 90.0
# 每隔这么久给 MC 端发一个 WS Ping（固定节拍，与收没收到消息无关；MC 端收到 Ping 会自动回 Pong）
PING_INTERVAL = 10.0
MAX_MSG_SIZE = 4 * 1024 * 1024

CLOSE_AUTH_FAILED = 4001
CLOSE_REPLACED = 4002
CLOSE_PORT_IN_USE = 4003
CLOSE_DUPLICATE_NAME = 4004
CLOSE_HANDSHAKE_TIMEOUT = 4008
CLOSE_HEARTBEAT_TIMEOUT = 4009


def _dumps(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _log_loop_end(server_id: str, ws, msg) -> None:
    """帧循环为什么停了，打一行原因。

    aiohttp 的看门狗（发出 Ping 后 15 秒没等到 Pong）是包成 ERROR 消息送上来的。以前这里直接 break，
    日志里只剩一句「连接断开」，看不出是那边没了回音、对端正常关闭，还是网络断了。"""
    if msg.type == aiohttp.WSMsgType.ERROR:
        logger.warning(f"NetherLink: [{server_id}] 连接出错: {msg.data!r}")
    elif msg.type == aiohttp.WSMsgType.CLOSE:
        logger.info(f"NetherLink: [{server_id}] MC 端发来关闭帧（关闭码 {ws.close_code}）")
    else:
        logger.info(f"NetherLink: [{server_id}] 连接已关闭（关闭码 {ws.close_code}）")


class WsServer:
    """WS 接缝：MC 端连入的监听、鉴权与帧路由。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self._bind_tasks: list = []
        self._stopping = False
        self._bg_tasks: set = set()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """启动 WS 服务端；端口绑定失败会持续重试。"""
        if not self.plugin.settings.ws_bindings:
            logger.error(
                "NetherLink: 未配置任何监听端口，WS 服务端没有启动——"
                "请在 ws_ports 里填写，格式「显示名:端口」或只写「端口」，"
                "单台服务器也只需填一个。"
            )
            return
        app = web.Application()
        app.router.add_get("/ws", self.handle)
        runner = web.AppRunner(app, shutdown_timeout=WS_SHUTDOWN_TIMEOUT)
        await runner.setup()
        self.plugin._runner = runner
        host = self.plugin.settings.ws_host
        tasks = []
        for label, port in self.plugin.settings.ws_bindings:
            task = asyncio.create_task(self._bind_site(runner, host, label, port))
            tasks.append(task)
        self._bind_tasks = tasks
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _bind_site(self, runner, host: str, label: str, port: int) -> None:
        """绑定一个端口；失败按 1→30 秒退避重试。"""
        tag = f"[{label}] " if label else ""
        delay = 1.0
        attempt = 0
        while not self._stopping:
            attempt += 1
            site = web.TCPSite(runner, host, port)
            try:
                await site.start()
                logger.info(
                    f"NetherLink WS 服务端已启动 {tag}ws://{host}:{port}/ws"
                )
                return
            except OSError as e:
                logger.warning(
                    f"NetherLink WS 端口 {port} 绑定失败（第 {attempt} 次，"
                    f"{delay:.0f}s 后重试）: {e}"
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"NetherLink WS 端口 {port} 启动异常: {e}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def stop(self) -> None:
        """卸载：停止重试、关闭连接、清理 runner。"""
        self._stopping = True
        for task in self._bind_tasks:
            task.cancel()
        self._bind_tasks.clear()
        await self.close_all()
        runner = self.plugin._runner
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception as e:
                logger.warning(f"NetherLink: 关闭 WS 服务端失败（忽略）: {e}")
            self.plugin._runner = None

    async def close_all(self) -> None:
        """并行关闭所有活连接（含未握手的）。"""
        live = list(self.plugin._live_ws)
        if not live:
            return

        async def _one(ws) -> None:
            try:
                await asyncio.wait_for(ws.close(), timeout=WS_CLOSE_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning(
                    f"NetherLink: 关闭 MC 连接超时（{WS_CLOSE_TIMEOUT}s，忽略）"
                )
            except Exception as e:
                logger.warning(f"NetherLink: 关闭 MC 连接失败（忽略）: {e}")

        await asyncio.gather(*[_one(ws) for ws in live], return_exceptions=True)
        self.plugin._live_ws.clear()

    # ------------------------------------------------------------------
    # 连接入口与主循环
    # ------------------------------------------------------------------
    async def handle(self, request):
        ws = web.WebSocketResponse(
            heartbeat=30, max_msg_size=MAX_MSG_SIZE
        )
        await ws.prepare(request)
        self.plugin._live_ws.add(ws)
        try:
            return await self.session(ws, request)
        finally:
            self.plugin._live_ws.discard(ws)
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def session(self, ws, request):
        """一条 WS 连接的完整生命周期。"""
        try:
            port = int(request.transport.get_extra_info("sockname")[1])
        except Exception:
            port = 0
        logger.debug(f"NetherLink: MC 端已连入（本地端口 {port}），等待握手")

        server_id = ""
        # ---- 握手（带超时）----
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=HANDSHAKE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(
                f"NetherLink: 端口 {port} 的连接 {HANDSHAKE_TIMEOUT:.0f}s 内未握手，已关闭"
            )
            await ws.close(code=CLOSE_HANDSHAKE_TIMEOUT, message=b"handshake timeout")
            return ws
        except Exception:
            return ws

        if msg.type != aiohttp.WSMsgType.TEXT:
            return ws
        try:
            data = json.loads(msg.data)
        except json.JSONDecodeError:
            await ws.close(code=CLOSE_AUTH_FAILED, message=b"bad handshake")
            return ws
        if not isinstance(data, dict) or data.get("type") != "hello":
            await ws.close(code=CLOSE_AUTH_FAILED, message=b"hello required")
            return ws

        ok = await self._handshake(ws, data, port)
        if not ok:
            return ws
        server_id = str(data.get("server_name") or "mc")

        # ---- 帧循环（带应用层心跳看门狗 + 固定节拍的 WS Ping）----
        # Ping 到点就发，不看有没有收到消息。aiohttp 自己的 heartbeat 是「多久没收到消息」才发，而 MC 端每 15 秒
        # 就有一帧心跳过来，正常时它从不发 Ping —— 「AstrBot → MC」这个方向于是可能几分钟没有一个包。2026-12-28
        # 面板服的出口设备就在 60 秒收不到服务端数据时掐过连接（MC 端报 1006，这边要再等 15 秒 Pong 超时才发现）。
        # MC 端收到 Ping 会回 Pong，两个方向就都有流量了。receive() 挂在独立任务上，到点发 Ping 时不打断它。
        loop = asyncio.get_running_loop()
        last_rx = loop.time()
        next_ping = last_rx + PING_INTERVAL
        rx = asyncio.ensure_future(ws.receive())
        try:
            while True:
                left = min(next_ping, last_rx + HEARTBEAT_TIMEOUT) - loop.time()
                done, _pending = await asyncio.wait({rx}, timeout=max(left, 0.0))
                if not done:
                    if loop.time() - last_rx >= HEARTBEAT_TIMEOUT:
                        logger.warning(
                            f"NetherLink: [{server_id}] {HEARTBEAT_TIMEOUT:.0f}s 无心跳，"
                            f"关闭半开连接"
                        )
                        try:
                            await ws.close(
                                code=CLOSE_HEARTBEAT_TIMEOUT,
                                message=b"heartbeat timeout",
                            )
                        except Exception:
                            pass
                        break
                    next_ping = loop.time() + PING_INTERVAL
                    try:
                        await ws.ping()
                    except Exception as e:
                        logger.warning(f"NetherLink: [{server_id}] 发心跳 Ping 失败: {e}")
                        break
                    continue
                try:
                    msg = rx.result()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"NetherLink: [{server_id}] 连接异常: {e}")
                    break
                last_rx = loop.time()
                rx = asyncio.ensure_future(ws.receive())

                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        frame = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    await self._route(ws, server_id, port, frame)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    _log_loop_end(server_id, ws, msg)
                    break
        finally:
            rx.cancel()

        await self._cleanup(server_id, port, ws)
        return ws

    # ------------------------------------------------------------------
    # 握手与帧路由
    # ------------------------------------------------------------------
    async def _handshake(self, ws, data: dict, port: int) -> bool:
        if data.get("token") != self.plugin.settings.auth_token:
            logger.warning("NetherLink: MC 端 token 校验失败，断开连接")
            await ws.close(code=CLOSE_AUTH_FAILED, message=b"auth failed")
            return False

        reported = str(data.get("server_name") or "mc")
        server_id = reported
        label = self.plugin.settings.port_display_names.get(port)
        if label and not self.plugin._display_by_server.get(server_id):
            self.plugin._display_by_server[server_id] = label

        # 同端口不同服务器：报错拒绝，不静默踢掉旧连接。
        owner = self.plugin._port_owner.get(port)
        if owner and owner != server_id and not self.plugin.dispatcher.conn_closed(owner):
            logger.error(
                f"NetherLink: 端口 {port} 已被服务器 [{owner}] 占用，"
                f"拒绝新连接 [{server_id}]。若这是另一台服务器，"
                f"请在 ws_ports 里为它单独指定一个端口。"
            )
            await ws.close(
                code=CLOSE_PORT_IN_USE,
                message=b"port in use by another server",
            )
            return False

        old = self.plugin._mc_conns.get(server_id)
        if (old is not None and old.ws is not ws and not old.closed
                and getattr(old, "port", None) not in (None, port)):
            logger.error(
                f"NetherLink: 服务器上报名冲突——[{server_id}] 已由端口 "
                f"{old.port} 的连接占用，端口 {port} 又来了一个同名连接。"
                f"两台服务器必须填不同的 server-name，已拒绝新连接。"
            )
            await ws.close(
                code=CLOSE_DUPLICATE_NAME,
                message=b"duplicate server_name",
            )
            return False
        if old is not None and old.ws is not ws and not old.closed:
            logger.warning(
                f"NetherLink: 服务器 [{server_id}] 重复连入，关闭其旧连接"
            )
            try:
                await old.ws.close(
                    code=CLOSE_REPLACED, message=b"replaced by new connection"
                )
            except Exception:
                pass

        declared = data.get("features")
        self.plugin._mc_conns[server_id] = McConn(
            ws=ws, port=port, reported_name=reported,
            # MC 插件在 hello 里声明的可选能力；旧版插件不带这个字段
            features=tuple(str(f) for f in declared if str(f).strip())
            if isinstance(declared, (list, tuple)) else (),
        )
        self.plugin._port_owner[port] = server_id
        logger.info(
            f"NetherLink: MC 服务器 [{server_id}] 握手成功"
            f"（端口 {port}，上报名 {reported}）"
        )
        # 握手确认：新端据此重置退避；旧端忽略未知帧，不受影响。
        try:
            await ws.send_str(_dumps({
                "type": "hello_ack", "ok": True,
                "server": self.plugin.transport.server_display(server_id),
            }))
        except Exception:
            pass
        await self.plugin.dispatcher.broadcast_server_status(server_id, online=True)
        return True

    async def _route(self, ws, server_id: str, port: int, data: dict) -> None:
        mtype = data.get("type")
        if mtype == "hello":
            return  # 重复握手忽略；连接已登记
        if mtype == "heartbeat":
            return
        if not self._is_current_conn(server_id, ws):
            return  # 未握手或已被重连替换的连接不发事件

        if mtype == "command_result":
            fut = self.plugin._pending_cmds.pop(data.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(CmdResult(
                    ok=bool(data.get("ok", False)),
                    output=str(data.get("output", "")),
                ))
        elif mtype == "inspect_result":
            fut = self.plugin._pending_inspects.pop(data.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(str(data.get("text") or ""))
        elif mtype == "item_snapshot_result":
            fut = self.plugin._pending_snapshots.pop(data.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(data)
        elif mtype == "inventory_result":
            fut = self.plugin._pending_inventories.pop(data.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(data)
        elif mtype == "karma_query":
            # MC 端（本地菜单）问好感：连上后问全、有人进服再问一个
            self._spawn(self.plugin.karma_sync.on_query(data, server_id))
        elif mtype == "bot_chat":
            player = data.get("player")
            if self.plugin._is_ignored_player(player):
                return
            self._spawn(self.plugin._handle_bot_chat(data, server_id))
        elif mtype == "action_result":
            self._spawn(self.plugin.actions.handle_action_result(
                str(data.get("player") or ""),
                data.get("token"),
                bool(data.get("ok", False)),
                str(data.get("detail") or ""),
            ))
        else:
            await self.plugin.dispatcher.dispatch_mc_event(mtype, data, server_id)

    def _is_current_conn(self, server_id: str, ws) -> bool:
        conn = self.plugin._mc_conns.get(server_id)
        return conn is not None and conn.ws is ws

    async def _cleanup(self, server_id: str, port: int, ws) -> None:
        """只摘掉属于这条连接的登记，绝不清空整张表。"""
        if server_id and self._is_current_conn(server_id, ws):
            self.plugin._mc_conns.pop(server_id, None)
            if self.plugin._port_owner.get(port) == server_id:
                self.plugin._port_owner.pop(port, None)
            logger.warning(f"NetherLink: MC 服务器 [{server_id}] 连接断开")
            self.plugin.dispatcher.schedule_offline_broadcast(server_id)

    # ------------------------------------------------------------------
    def is_current(self, server_id: str, ws) -> bool:
        return self._is_current_conn(server_id, ws)
