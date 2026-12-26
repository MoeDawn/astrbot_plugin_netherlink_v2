# -*- coding: utf-8 -*-
"""传输层：QQ 群推送、MC 下行、连接可见性、模板渲染兜底。

性能要点：

* 同一份下行帧**只序列化一次**，再发给多个目标（旧实现每台服各 dump 一次）；
* 多群 / 多服扇出用 `asyncio.gather` 并行，不再逐个 await；
* 发送异常逐目标吞掉并留痕，一个群/一台服故障不拖累其余目标。
"""

from __future__ import annotations

import asyncio
import json

from astrbot.api import logger
from astrbot.api.event import MessageChain

# 没在 ws_ports 里给那台配显示名时的兜底显示名。
DEFAULT_SERVER_DISPLAY = "MC"


def _dumps(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class Transport:
    """传输接缝：两个方向的发送与「在线状态怎么答」。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    def connected(self, server_id: str = "") -> bool:
        """是否有可用的 MC 连接。不传 server_id = 至少一台在线。"""
        if server_id:
            conn = self.plugin._mc_conns.get(server_id)
            return conn is not None and not conn.closed
        return any(not c.closed for c in self.plugin._mc_conns.values())

    def fmt(self, tpl: str, **kw) -> str:
        try:
            return tpl.format(**kw)
        except (KeyError, IndexError):
            return tpl  # 模板占位符写错时兜底原样输出

    def server_display(self, server_id: str = "") -> str:
        if server_id:
            name = self.plugin._display_by_server.get(str(server_id))
            if name:
                return name
        return DEFAULT_SERVER_DISPLAY

    # ------------------------------------------------------------------
    async def broadcast(self, text: str):
        """向所有绑定群推送文本（并行扇出）。"""
        groups = self.plugin.settings.group_names
        if not groups:
            logger.warning("NetherLink: 没有配置绑定群，消息无处推送")
            return
        platform_id = self.plugin._resolve_qq_platform_id()
        if not platform_id:
            logger.warning(
                "NetherLink: 未找到 aiocqhttp 平台实例，消息无法推送到 QQ 群"
                "（请确认 OneBot/aiocqhttp 适配器已启用）"
            )
            return

        async def _one(group: str) -> None:
            umo = f"{platform_id}:GroupMessage:{group}"
            try:
                ok = await self.plugin.context.send_message(
                    umo, MessageChain().message(text)
                )
                if not ok:
                    logger.warning(
                        f"NetherLink: 推送到群 {group} 未被接受，消息已丢弃"
                    )
            except Exception as e:
                logger.error(f"NetherLink: 推送到群 {group} 失败: {e}")

        await asyncio.gather(
            *[_one(g) for g in groups], return_exceptions=True
        )

    async def send_to_mc(self, payload: dict, server_id: str = "") -> bool:
        """向指定 MC 服务器发送一条下行帧。"""
        target = server_id
        if not target:
            alive = [
                sid for sid, c in self.plugin._mc_conns.items()
                if not c.closed
            ]
            if not alive:
                logger.warning("NetherLink: MC 服务器未连接，消息丢弃")
                return False
            if len(alive) > 1:
                logger.error(
                    f"NetherLink: 有 {len(alive)} 台 MC 服务器在线"
                    f"（{'、'.join(sorted(alive))}），但本条消息未指定目标，已丢弃"
                )
                return False
            target = alive[0]
        conn = self.plugin._mc_conns.get(target)
        if conn is None or conn.closed:
            logger.warning(
                f"NetherLink: MC 服务器 [{target}] 未连接，消息丢弃"
            )
            return False
        try:
            await conn.ws.send_str(_dumps(payload))
            return True
        except Exception as e:
            logger.error(f"NetherLink: 发送到 MC [{target}] 失败: {e}")
            return False

    async def broadcast_to_mc(self, payload: dict) -> int:
        """把一条下行帧发给所有在线服务器（并行），返回成功台数。"""
        conns = [
            (sid, c) for sid, c in self.plugin._mc_conns.items()
            if not c.closed
        ]
        if not conns:
            logger.warning("NetherLink: MC 服务器未连接，消息丢弃")
            return 0
        data = _dumps(payload)

        async def _one(sid: str, conn) -> bool:
            try:
                await conn.ws.send_str(data)
                return True
            except Exception as e:
                logger.error(f"NetherLink: 广播到 MC [{sid}] 失败: {e}")
                return False

        results = await asyncio.gather(
            *[_one(sid, c) for sid, c in conns], return_exceptions=True
        )
        sent = sum(1 for r in results if r is True)
        if not sent:
            logger.warning("NetherLink: MC 服务器未连接，消息丢弃")
        return sent

    async def broadcast_to_game(self, text: str) -> None:
        """按模板渲染后广播给所有在线服务器。"""
        await self.broadcast_to_mc(
            {"type": "bot_reply", "line": self.plugin._render_bot_reply(text)}
        )
