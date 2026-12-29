# -*- coding: utf-8 -*-
"""好感值同步到 MC 端：本地菜单要显示好感，只有 AstrBot 知道这个数。

    MC → AstrBot   karma_query{players:[…]}         （连上后把在线玩家问全；有人进服再问）
    AstrBot → MC   karma_update{player, karma}      （回答查询；好感一变就主动推）

⚠️ 本插件**不追踪在线玩家**（join / leave 只按模板广播），所以不能由这边决定
「推给谁」：变化一律推给**所有在线的服务器**，由 MC 端挑自己认识的玩家名。
没有服务器在线时什么都不发，也不记日志（QQ 里的日常对话都会动好感，记了就是刷屏）。

绑定变化（`mc:<名字>` ↔ `qq:<QQ号>`）也会让某个游戏名显示的好感变成另一个数，
所以绑定成功后要补推一次 —— 调用方是 `BindingService`。
"""

from __future__ import annotations

import asyncio

from astrbot.api import logger

# 推一帧最多等多久（秒）。这是「尽力而为」的同步，而它挂在好感写入的路径上（扣费、
# 死亡扣分、mc_karma 都走 `karma.add`）：MC 那头的连接卡住时不能把这些一起拖住。
# 超时就放弃这一帧 —— 下一次变化、或玩家进服时 MC 端来问，都会再同步。
KARMA_PUSH_TIMEOUT = 2.0


class KarmaSync:
    """`plugin.karma_sync`。无状态：每次都按当前记录现算。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    # 哪些游戏名会显示这个键的好感
    # ------------------------------------------------------------------
    def game_names(self, key: str) -> list:
        """`mc:<名字>` → 那个名字；`qq:<QQ号>` → 绑定到这个 QQ 的所有游戏名。"""
        key = str(key or "")
        if key.startswith("mc:"):
            return [key[3:]] if len(key) > 3 else []
        if not key.startswith("qq:"):
            return []
        qq = key[3:]
        table = self.plugin.bindings.table
        if not isinstance(table, dict):
            return []
        return sorted(str(name) for name, rec in table.items()
                      if isinstance(rec, dict) and str(rec.get("qq") or "") == qq)

    def value(self, player: str) -> int:
        karma = self.plugin.karma
        return int(karma.get(karma.identity_key("game", str(player), "")))

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    async def _send(self, player: str, server_id: str = "") -> None:
        payload = {"type": "karma_update", "player": str(player),
                   "karma": self.value(player)}
        try:
            if server_id:
                await asyncio.wait_for(
                    self.plugin.transport.send_to_mc(payload, server_id),
                    timeout=KARMA_PUSH_TIMEOUT)
            else:
                await asyncio.wait_for(
                    self.plugin.transport.broadcast_to_mc(payload),
                    timeout=KARMA_PUSH_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("NetherLink: 好感同步超时（忽略，下一次变化会再同步）")
        except Exception as e:
            logger.warning(f"NetherLink: 好感同步失败（忽略）: {e}")

    @staticmethod
    def _any_server_online(plugin) -> bool:
        try:
            return any(not getattr(c, "closed", False)
                       for c in plugin._mc_conns.values())
        except Exception:
            return False

    async def changed(self, key: str, new_value: int = None) -> None:
        """好感记录变了（`KarmaService.on_change` 调这里）。"""
        try:
            if not self._any_server_online(self.plugin):
                return
            for name in self.game_names(key):
                await self._send(name)
        except Exception as e:
            logger.warning(f"NetherLink: 好感同步失败（忽略）: {e}")

    async def push_player(self, player: str) -> None:
        """只推一个游戏名（绑定成功后调）。"""
        if not self._any_server_online(self.plugin) or not player:
            return
        await self._send(str(player))

    async def on_query(self, data: dict, server_id: str) -> None:
        """MC 端问：这些玩家现在好感是多少。逐个回一条 `karma_update`。"""
        players = data.get("players")
        if isinstance(players, str):
            players = [players]
        if not isinstance(players, list):
            return
        for name in players[:200]:
            name = str(name or "").strip()
            if name:
                await self._send(name, server_id)
