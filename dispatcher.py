# -*- coding: utf-8 -*-
"""事件分发 / 跨服 / 服务器上下线播报。"""

from __future__ import annotations

import asyncio
import time

from astrbot.api import logger

try:
    from . import binding_flow
    from .settings import HANDOFF_GRACE, SERVER_OFFLINE_CONFIRM_DELAY
except ImportError:  # 插件以顶层模块方式加载时
    import binding_flow
    from settings import HANDOFF_GRACE, SERVER_OFFLINE_CONFIRM_DELAY


class Dispatcher:
    """MC 事件 → 绑定群 / 其余在线服务器。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    def conn_closed(self, server_id: str) -> bool:
        conn = self.plugin._mc_conns.get(server_id)
        return conn is None or conn.closed

    async def dispatch_mc_event(self, mtype: str, data: dict,
                                server_id: str = "") -> None:
        """把 MC 事件按模板渲染后推送到所有绑定群。"""
        settings = self.plugin.settings
        if self.plugin._is_ignored_player(data.get("player")):
            return
        try:
            srv = self.plugin.transport.server_display(server_id)
            if mtype == "chat" and settings.flag("enable_chat", True):
                text = self.plugin.transport.fmt(
                    settings.templates["chat"], server=srv,
                    bot=settings.mc_bot_name,
                    player=data.get("player", "?"),
                    text=data.get("text", ""),
                )
            elif mtype == "join" and settings.flag("enable_join_leave", True):
                player = str(data.get("player") or "")
                if binding_flow.is_unbound(
                    self.plugin.bindings.table, player,
                    ignored=settings.mc_ignored_players,
                    enabled=settings.enable_binding,
                    exempt=settings.binding_exempt_players,
                    ignored_low=settings.ignored_lower,
                    exempt_low=settings.exempt_lower,
                ):
                    try:
                        gated = await self.plugin.bindings.gate_unbound_player(
                            player, server_id
                        )
                    except Exception as e:
                        logger.error(
                            f"NetherLink: 进服门禁执行失败，按未拦截处理: {e}"
                        )
                        gated = False
                    if gated:
                        return
                self.plugin.bindings.note_server(player, server_id)
                text = self.plugin.transport.fmt(
                    settings.templates["join"], server=srv,
                    bot=settings.mc_bot_name,
                    player=data.get("player", "?"),
                )
            elif mtype == "leave" and settings.flag("enable_join_leave", True):
                text = self.plugin.transport.fmt(
                    settings.templates["leave"], server=srv,
                    bot=settings.mc_bot_name,
                    player=data.get("player", "?"),
                )
            elif mtype == "death" and settings.flag("enable_death", True):
                player = str(data.get("player") or "?")
                if settings.karma_death_penalty and player != "?":
                    await self.plugin.karma.add(
                        self.plugin.karma.identity_key("game", player, ""),
                        -settings.karma_death_penalty,
                    )
                text = self.plugin.transport.fmt(
                    settings.templates["death"], server=srv,
                    bot=settings.mc_bot_name, player=player,
                    message=data.get("message", ""),
                )
            elif mtype == "advancement":
                if settings.flag("enable_advancement", True):
                    asyncio.create_task(
                        self.plugin._handle_advancement(data, server_id)
                    )
                return
            else:
                return
            await self.plugin.transport.broadcast(text)
            await self.cross_forward(mtype, data, server_id)
        except Exception as e:
            logger.error(f"NetherLink: 处理 MC 事件 {mtype} 失败: {e}")

    # ------------------------------------------------------------------
    async def broadcast_server_status(self, server_id: str, online: bool) -> None:
        if not self.plugin.settings.enable_server_status:
            return
        if online and self._reconnected_before_offline_broadcast(server_id):
            return
        if online and self._came_back_after_unload(server_id):
            return
        key = "server_online" if online else "server_offline"
        try:
            text = self.plugin.transport.fmt(
                self.plugin.settings.templates[key],
                server=self.plugin.transport.server_display(server_id),
            )
        except Exception as e:
            logger.warning(f"NetherLink: 服务器状态播报渲染失败（忽略）: {e}")
            return
        if not online:
            # 群友这就知道它断开了；之后再连上是有意义的消息，交接条对它不再管用
            self.plugin._handoff.pop(server_id, None)
        await self.plugin.transport.broadcast(text)

    def _reconnected_before_offline_broadcast(self, server_id: str) -> bool:
        """断线防抖：下线还没播出去就连回来了——这一次上下线都不播。

        判断依据是那条「到点确认下线」的任务还在等（见 schedule_offline_broadcast）。
        它还在，说明群友没见过这台服断开，这时再来一句「已连接」只会让人莫名其妙。
        下线消息一旦开始发，那条任务就先把自己从表里摘掉了（见 confirm_offline），
        所以这里撞上的只可能是「还在等」的，不会掐到发了一半的播报。
        """
        task = self.plugin._server_offline_tasks.get(server_id)
        if task is None or task.done():
            return False
        self.plugin._server_offline_tasks.pop(server_id, None)
        task.cancel()
        logger.info(
            f"NetherLink: MC 服务器 [{server_id}] 在下线播报前重新连上，不播报上下线"
        )
        return True

    def _came_back_after_unload(self, server_id: str) -> bool:
        """重载 / 重启后头一次连回来——群友没见过它断开，不播「已连接」。

        判断依据是交接条（见 handoff.py）：上一个实例卸载时这台服连着，且距卸载不超过
        HANDOFF_GRACE。只要播过一次「已断开」，broadcast_server_status 就把它从条上划掉了，
        所以这里撞上的只可能是「群友确实没被告知断开」的。过了宽限期的条目顺手清掉。
        """
        t = self.plugin._handoff.get(server_id)
        if t is None:
            return False
        if time.time() - t > HANDOFF_GRACE:
            self.plugin._handoff.pop(server_id, None)
            return False
        logger.info(
            f"NetherLink: MC 服务器 [{server_id}] 是上一个实例卸载 / 重启后重新连上的，"
            f"不播报「已连接」"
        )
        return True

    def schedule_offline_broadcast(self, server_id: str) -> None:
        if self.plugin._terminating:
            return
        if not self.plugin.settings.enable_server_status:
            return
        self.cancel_offline_broadcast(server_id)
        task = asyncio.create_task(self.confirm_offline(server_id))
        self.plugin._server_offline_tasks[server_id] = task

    def cancel_offline_broadcast(self, server_id: str) -> None:
        task = self.plugin._server_offline_tasks.pop(server_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def confirm_offline(self, server_id: str) -> None:
        task = asyncio.current_task()
        try:
            await asyncio.sleep(SERVER_OFFLINE_CONFIRM_DELAY)
            if self.conn_closed(server_id):
                # 先出表、再播报。表里留着的含义是「还没播、连回来就不播」；
                # 播到一半时连回来不该掐掉这次下线，上线也要照常播。
                self._forget_offline_task(server_id, task)
                await self.broadcast_server_status(server_id, online=False)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"NetherLink: 下线播报失败（忽略）: {e}")
        finally:
            self._forget_offline_task(server_id, task)

    def _forget_offline_task(self, server_id: str, task) -> None:
        """只摘自己这一条。表里已经换成别的任务时不动它。"""
        if self.plugin._server_offline_tasks.get(server_id) is task:
            self.plugin._server_offline_tasks.pop(server_id, None)

    # ------------------------------------------------------------------
    async def cross_forward(self, mtype: str, data: dict, server_id: str) -> None:
        """把一条 MC 事件转发到其余在线服务器（并行）。"""
        if not self.plugin.settings.enable_cross_server:
            return
        key = {
            "chat": "cross_chat", "join": "cross_join",
            "leave": "cross_leave", "death": "cross_death",
        }.get(mtype)
        if key is None:
            return
        try:
            line = self.plugin.transport.fmt(
                self.plugin.settings.templates[key],
                server=self.plugin.transport.server_display(server_id),
                player=data.get("player", "?"),
                text=data.get("text", ""),
                message=data.get("message", ""),
            )
        except Exception as e:
            logger.warning(f"NetherLink: 跨服转发渲染失败（忽略）: {e}")
            return
        payload = {"type": "chat", "line": line}
        targets = [
            sid for sid, conn in list(self.plugin._mc_conns.items())
            if sid != server_id and not conn.closed
        ]
        if not targets:
            return

        async def _one(sid: str) -> None:
            try:
                await self.plugin.transport.send_to_mc(payload, sid)
            except Exception as e:
                logger.warning(f"NetherLink: 跨服转发到 [{sid}] 失败（忽略）: {e}")

        await asyncio.gather(*[_one(sid) for sid in targets])
