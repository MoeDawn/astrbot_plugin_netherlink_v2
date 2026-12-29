# -*- coding: utf-8 -*-
"""QQ 端指令：/查询好感、/查询服务器。

只读、不扣好感、不触发 AI、不进游戏聊天。处理器本身在 `main.py`（AstrBot 只认插件类上的
方法），这里放逻辑与文案。

🔴 `/查询服务器` 的在线人数是**现场问**每台在线服务器（`list`）——本插件不追踪在线玩家。
   任何群、任何人都能触发它，所以 3 秒内重复问直接给上一次的结果，不能让它变成刷服务器的口子。
🔴 人数解析不出来就是不知道：不猜、不给半个合计（与面板同一条规矩，见 `panel.players_view`）。
"""

from __future__ import annotations

import asyncio
import re
import time

# 两条指令的名字。`main.on_group_message` 据此把指令挡在「QQ → 游戏聊天」的转发之外
KARMA_COMMAND = "查询好感"
SERVERS_COMMAND = "查询服务器"
COMMANDS = (KARMA_COMMAND, SERVERS_COMMAND)

SERVERS_CACHE_SECONDS = 3.0        # 两次 /查询服务器 至少隔这么久才再问 MC

_now = time.monotonic              # 测试里拨这个时钟，不用真等 3 秒

GAME_HINT = "游戏内请发「菜单」查看好感和在线玩家。"
QQ_ONLY = "好感只在 QQ 里记录，这条指令请在 QQ 里用。"
NO_SERVERS = "当前没有 MC 服务器在线。"
NO_QQ = "拿不到你的 QQ 号，查不了好感。"
NO_REPLY = "没有回应"
QUERY_FAILED = "查询失败"
NOBODY = "没有人"
ERROR = "查询出错，请稍后再试。"


def is_command(text: str, woken: bool) -> bool:
    """这句话是不是本插件的指令。

    AstrBot 在唤醒检查阶段（`WakingCheckStage`）就把唤醒前缀从 `message_str` 里去掉了，
    并置 `event.is_at_or_wake_command`；所以这里比对的是**不带前缀**的正文，并且只认被唤醒的消息
    —— 群里一句没 @、没前缀的「查询好感」是普通聊天，照常转进游戏，AstrBot 也不会把它当指令。
    空白折叠成单个空格，与 AstrBot 指令过滤器的做法一致。
    """
    if not woken:
        return False
    body = re.sub(r"\s+", " ", str(text or "")).strip()
    return any(body == name or body.startswith(name + " ") for name in COMMANDS)


class QqCommands:
    """两条指令的逻辑。文本给 `main.py` 的处理器去发。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self._servers = None          # (记下的时刻, 文本)
        self._lock = asyncio.Lock()

    # ---- /查询好感 ----
    async def karma_text(self, event) -> str:
        """发起者自己的好感。键按 QQ 号算：绑了游戏 ID 的人，游戏里和群里是同一份。"""
        if not self.plugin._is_qq_event(event):
            return QQ_ONLY          # 别的平台没有记好感，别拿那边的用户号去套一个初始值
        qq = str(event.get_sender_id() or "")
        if not qq:
            return NO_QQ
        name = str(event.get_sender_name() or "").strip() or qq
        value = self.plugin.karma.get(self.plugin.karma.identity_key("qq", name, qq))
        return f"{name}，你的好感值是 {value}。"

    # ---- /查询服务器 ----
    async def servers_text(self) -> str:
        """每台在线服务器各问一次 list（并发），拼成一段话。同时来的几个请求只问一次。"""
        async with self._lock:
            now = _now()
            if self._servers and now - self._servers[0] < SERVERS_CACHE_SECONDS:
                return self._servers[1]
            text = await self._ask_servers()
            self._servers = (now, text)
            return text

    async def _ask_servers(self) -> str:
        online = self.plugin._online_servers()
        if not online:
            return NO_SERVERS
        rows = await asyncio.gather(
            *(self._one_server(sid) for sid, _ in online), return_exceptions=True)
        # 有一台不知道人数就不给合计：宁可不说，也不给一个只加了一半的数
        counts = [row.get("count") for row in rows if isinstance(row, dict)]
        everyone_known = (len(counts) == len(rows)
                          and all(isinstance(c, int) for c in counts))
        head = "在线服务器 %d 台" % len(online)
        if everyone_known:
            head += "，共 %d 人" % sum(counts)
        lines = [self._line(display, row) for (_, display), row in zip(online, rows)]
        return head + "：\n" + "\n".join(lines)

    async def _one_server(self, server_id: str):
        """一台服务器的结果；问不回来（异常）记成 None，由 `_line` 说成一句话。"""
        try:
            return await self.plugin.panel.query_players_one(server_id)
        except Exception:
            return None

    @staticmethod
    def _line(display: str, row) -> str:
        if not isinstance(row, dict):
            return f"{display} —— {QUERY_FAILED}"
        count, limit, players = row.get("count"), row.get("max"), row.get("players")
        if not isinstance(count, int):
            return f"{display} —— {NO_REPLY if row.get('ok') is None else QUERY_FAILED}"
        text = f"{display} {count}/{limit if isinstance(limit, int) else '?'}"
        if isinstance(players, list) and players:
            return f"{text} —— {'、'.join(str(p) for p in players)}"
        if count == 0 and players == []:
            return f"{text} —— {NOBODY}"
        return text
