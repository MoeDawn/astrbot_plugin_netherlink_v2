# -*- coding: utf-8 -*-
"""绑定域：QQ ↔ 游戏 ID 绑定表、验证码、进服门禁。

与旧版行为一致，差别只在落盘：绑定表改动先进内存，写盘交给
`Persistence` 合并调度；群消息先判「码的形状」再抢锁，普通聊天
不再与进服门禁互相阻塞。
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from datetime import datetime

from astrbot.api import logger

try:
    from . import binding_flow, bindings
    from .nl_prompt import (
        _bind_hint_is_json,
        _bind_hint_plain_text,
        _fill_placeholders,
        _strip_section_codes,
        _tellraw_json_escape,
    )
except ImportError:  # 插件以顶层模块方式加载时
    import binding_flow
    import bindings
    from nl_prompt import (
        _bind_hint_is_json,
        _bind_hint_plain_text,
        _fill_placeholders,
        _strip_section_codes,
        _tellraw_json_escape,
    )


class BindingService:
    """绑定域运行时状态。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self.settings = plugin.settings
        self.persist = plugin.persist
        self.path = self.settings.bindings_path
        self.codes: dict = {}
        self.lock = asyncio.Lock()
        try:
            self.table: dict = bindings.load(self.path)
        except Exception as e:
            logger.error(f"NetherLink: 绑定表加载失败（按空表继续）: {e}")
            self.table = {}

    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        return dict(self.table)

    def _schedule_save(self) -> None:
        """写盘合并：连续绑定/解绑只落最后一次。"""
        self.persist.write_json(
            "bindings", self.path, dict(self.table), delay=0.2
        )

    def commit_table(self, new_table: dict, old_table: dict) -> bool:
        """整体替换运行期表并安排落盘；写盘失败时回滚内存。"""
        self.table = new_table
        try:
            # 面板操作要「确定写完」：先安排一次，再由调用方 flush。
            self.persist.write_json(
                "bindings", self.path, dict(self.table), delay=0.0
            )
            self._push_karma(old_table)
            return True
        except Exception as e:
            self.table = old_table
            logger.error(
                f"NetherLink: 绑定表落盘失败（已回滚内存，两边保持一致）: {e}"
            )
            return False

    def _push_karma(self, old_table: dict) -> None:
        """绑定一变，游戏名对应的好感就换了身份（`mc:` ↔ `qq:`）：把受影响的玩家重推给 MC 端。"""
        sync = getattr(self.plugin, "karma_sync", None)
        if sync is None:
            return
        old = old_table if isinstance(old_table, dict) else {}
        try:
            for name in set(old) | set(self.table):
                if bindings.lookup(old, name) != bindings.lookup(self.table, name):
                    asyncio.create_task(sync.push_player(name))
        except Exception as e:
            logger.warning(f"NetherLink: 绑定变化后的好感同步没排上（忽略）: {e}")

    # ------------------------------------------------------------------
    def gate_applies_to(self, server_id: str) -> bool:
        """这台服务器在不在「踢出未绑定玩家的服务器」名单里（名单认端口：上报名 → 端口 → 查集合）。"""
        return self.settings.binding_gate_applies(self.plugin.port_of_server(server_id))

    async def gate_unbound_player(self, player: str, server_id: str) -> bool:
        """未绑定玩家进服：发码 + 私聊提示；这台在「踢出未绑定玩家的服务器」名单里才踢。"""
        groups = self.groups()
        usable = [
            g for g in groups
            if str(g).strip() and g in self.settings.group_names
        ]
        if not usable:
            return False
        code = binding_flow.new_code(
            random.randrange, self.settings.binding_code_length
        )
        now = time.monotonic()
        async with self.lock:
            self.codes = binding_flow.issue(
                binding_flow.prune(
                    self.codes, now, self.settings.binding_code_ttl
                ),
                player, code, now,
            )
        group_label = self.group_names(usable)
        values = {
            "server": self.plugin.transport.server_display(server_id),
            "player": player,
            "code": code,
            "group": group_label,
            "ttl": binding_flow.describe_ttl(self.settings.binding_code_ttl),
        }
        safe_values = {
            k: _tellraw_json_escape(str(v)) for k, v in values.items()
        }
        hint_tpl = self.settings.templates["bind_hint"]
        if _bind_hint_is_json(hint_tpl):
            rendered = _fill_placeholders(hint_tpl, safe_values)
            plain = _strip_section_codes(_bind_hint_plain_text(rendered))
            hint_cmd = f"tellraw {player} {rendered}"
        else:
            plain = _strip_section_codes(
                self.plugin.transport.fmt(hint_tpl, **values)
            )
            hint_cmd = f"tell {player} {plain}"
        await self.plugin.transport.send_to_mc(
            {"type": "command", "id": uuid.uuid4().hex, "cmd": hint_cmd},
            server_id,
        )
        logger.info(
            f"NetherLink: 绑定验证码已下发 | "
            f"服务器={values['server']} 玩家={player} "
            f"验证码={code} 有效期={values['ttl']}"
        )
        if not self.gate_applies_to(server_id):
            return False
        await self.plugin.transport.send_to_mc(
            {"type": "command", "id": uuid.uuid4().hex,
             "cmd": f"kick {player} {plain}"},
            server_id,
        )
        return True

    def groups(self) -> list:
        if self.settings.binding_group:
            return [self.settings.binding_group]
        return list(self.settings.group_names.keys())

    def group_names(self, groups: list) -> str:
        return "、".join(
            self.settings.group_names.get(g, g) for g in groups
        )

    # ------------------------------------------------------------------
    async def try_bind_with_code(self, event, group_id: str, text: str) -> bool:
        """群消息是验证码则完成绑定；不是则返回 False（照常转发）。"""
        # 快速路径：先判形状，普通聊天不进锁、不查码簿。
        if not binding_flow.is_code_shaped(
            text, self.settings.binding_code_length
        ):
            return False
        now = time.monotonic()
        async with self.lock:
            player, already = binding_flow.match(
                self.codes, self.table, text, now,
                self.settings.binding_code_length,
                self.settings.binding_code_ttl,
            )
            if not player:
                return False
            if already:
                already_bound = True
            else:
                self.codes.pop(player, None)
                already_bound = False

        if already_bound:
            await self.plugin._reply_to_group(
                group_id, "你已经绑定过游戏账号了；如需换绑请在管理面板操作"
            )
            return True

        qq = str(event.get_sender_id() or "")
        qq_name = str(event.get_sender_name() or "")
        self.table = bindings.upsert(
            self.table, player, qq, qq_name, "", "code",
            datetime.now().isoformat(timespec="seconds"),
        )
        self._schedule_save()
        # 绑定后这个游戏名的好感换成 QQ 那一份：让 MC 端菜单马上显示新的数
        sync = getattr(self.plugin, "karma_sync", None)
        if sync is not None:
            await sync.push_player(player)

        await self.plugin.transport.broadcast_to_game(
            self.plugin.transport.fmt(
                self.settings.templates["bind_success_game"],
                player=player, qq=qq, qq_name=qq_name,
            )
        )
        await self.plugin._reply_to_group(
            group_id,
            self.plugin.transport.fmt(
                self.settings.templates["bind_success_qq"],
                player=player, qq=qq, qq_name=qq_name,
            ),
        )
        return True

    def note_server(self, player: str, server_id: str) -> None:
        """已绑定玩家在某台服出现过时补记 servers；只在变化时安排落盘。"""
        table, changed = bindings.note_server(self.table, player, server_id)
        if not changed:
            return
        self.table = table
        self._schedule_save()

    async def flush(self) -> None:
        await self.persist.flush()
