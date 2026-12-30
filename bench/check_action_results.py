"""回归检查，使用 AstrBot 的 TextPart 和插件钩子，不启动插件或连接游戏服。

在装有 AstrBot 的 Python 环境运行 python bench/check_action_results.py 。
"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class ActionResultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = SimpleNamespace(
            _pending_actions={},
            _action_token_seq=9999,
            action_confirm_ttl=60,
            settings=SimpleNamespace(log_command_audit=True),
            audit_log=Mock(),
            karma=SimpleNamespace(identity_key=Mock(return_value="player"), add=AsyncMock()),
            transport=SimpleNamespace(send_to_mc=AsyncMock(return_value=True), server_display=str),
            _is_game_event=lambda event: True,
            _game_identity_from=lambda event: {"server_id": "s"},
            _note_game_initiator=lambda event: ("Alex", "s"),
            _game_is_admin=lambda player: False,
            _build_context=AsyncMock(return_value="<netherlink_context>test</netherlink_context>"),
        )
        self.plugin.context = SimpleNamespace(conversation_manager=AsyncMock())
        self.flow = self.plugin.actions = action_flow.ActionFlow(self.plugin)
        self.flow._announce = AsyncMock()
        self.item = dict(id="minecraft:apple", slot="hotbar.0", count=1, name="apple")

    def tearDown(self):
        # 结算绝不能在运行中的 Agent 之外再追加一对历史消息。
        self.plugin.context.conversation_manager.add_message_pair.assert_not_called()

    async def request(self, cid):
        extras = {}
        event = SimpleNamespace(
            get_extra=extras.get,
            set_extra=extras.__setitem__,
            unified_msg_origin="netherlink_mc:GroupMessage:s",
        )
        req = SimpleNamespace(conversation=SimpleNamespace(cid=cid), extra_user_content_parts=[])
        await NetherLinkPlugin.inject_qq_identity(self.plugin, event, req)
        (part,) = req.extra_user_content_parts
        self.assertTrue(part._no_save)
        return event, part.text

    async def offer(self, event, tool="mc_trade"):
        values = dict(
            player="Alex",
            give=[self.item],
            modify=[],
            take=[],
            target="spawn",
            effect="minecraft:speed",
            seconds=10,
        )
        await self.flow._offer(tool, values, [], {}, 1, event, "s")
        return self.plugin._action_token_seq

    async def gift(self, decision="accept", **extra):
        event, _ = await self.request("A")
        with patch.object(
            action_flow.item_ops.ItemOps, "take", AsyncMock(return_value=[self.item])
        ):
            return await self.flow._run_gift(
                event,
                dict(
                    player="Alex",
                    decision=decision,
                    items=[{"id": "apple"}],
                    delta=1,
                    **extra,
                ),
            )

    def test_gift_schema_does_not_request_a_second_reply(self):
        params = action_flow.mc_tools.spec_of("mc_gift").params
        self.assertNotIn("message", params["properties"])
        self.assertNotIn("message", params["required"])

    async def check_gift_announcement(self, decision, expected):
        # 走真实播报逻辑，模拟旧提示词仍让模型填 message、旧模板也仍在的情况。
        del self.flow._announce
        settings = self.plugin.settings
        settings.mc_bot_name = "Bot"
        settings.templates = {s["tkey"]: s["default"] for s in defaults.TEMPLATE_SPECS}
        settings.templates["action_gift_say"] = '"{say}"'
        transport = self.plugin.transport
        transport.broadcast = AsyncMock()
        transport.fmt = str.format
        replies = []

        async def send(frame, server):
            if frame["type"] == "action_run":
                await self.flow.handle_action_result("Alex", frame["token"], True)
            elif frame["type"] == "bot_reply":
                replies.append(frame)
            return True

        transport.send_to_mc.side_effect = send
        result = await self.gift(decision, message="旧版留言")
        self.assertNotIn("留言", result)
        self.assertEqual(len(replies), 1)
        frame = replies[0]
        self.assertIn(expected, frame["line"])
        self.assertNotIn("旧版留言", frame["line"])
        self.assertEqual(frame["parts"][0]["items"][0]["id"], self.item["id"])
        transport.broadcast.assert_awaited_once_with(frame["line"])
        self.plugin.karma.add.assert_awaited_once()
        self.plugin.audit_log.append.assert_called_once()

    async def test_gift_accept_announces_only_result(self):
        await self.check_gift_announcement("accept", "被接受")

    async def test_gift_reject_announces_only_result(self):
        await self.check_gift_announcement("reject", "被拒绝")

    async def test_gift_does_not_wait_for_broadcast(self):
        release = asyncio.Event()
        tasks = []

        async def slow_announce(*args, **kwargs):
            await release.wait()

        async def send(frame, server):
            tasks.append(
                asyncio.create_task(self.flow.handle_action_result("Alex", frame["token"], True))
            )
            return True

        self.flow._announce.side_effect = slow_announce
        self.plugin.transport.send_to_mc.side_effect = send
        try:
            result = await asyncio.wait_for(self.gift(), timeout=1)
            self.assertIn("已收下", result)
            self.assertFalse(tasks[0].done())
            self.plugin.karma.add.assert_awaited_once()
            self.plugin.audit_log.append.assert_called_once()
            self.assertFalse(self.flow.pending_notices("A"))
        finally:
            release.set()
            await asyncio.gather(*tasks)

    async def test_gift_rejected(self):
        self.assertIn("已婉拒", await self.gift("reject"))
        self.plugin.transport.send_to_mc.assert_not_awaited()
        self.plugin.karma.add.assert_awaited_once()
        self.flow._announce.assert_awaited_once()
        self.assertFalse(self.flow.pending_notices("A"))

    async def test_gift_failed(self):
        async def fail(frame, server):
            await self.flow.handle_action_result("Alex", frame["token"], False, "物品已变化")
            return True

        self.plugin.transport.send_to_mc.side_effect = fail
        self.assertIn("物品已变化", await self.gift())
        self.plugin.karma.add.assert_not_awaited()
        self.flow._announce.assert_not_awaited()
        self.assertFalse(self.flow.pending_notices("A"))

    async def test_gift_missing_receipt(self):
        with patch.multiple(action_flow, RUN_TIMEOUT=0.01, RUN_GRACE=0):
            self.assertIn("待核实", await self.gift())
        self.plugin.karma.add.assert_not_awaited()
        self.assertFalse(self.plugin._pending_actions)

    async def test_confirmation_only_reaches_original_conversation_once(self):
        event, _ = await self.request("A")
        token = await self.offer(event)
        await self.request("B")
        await self.flow.handle_action_result("Alex", token, True)
        await self.flow.handle_action_result("Alex", token, True)
        self.plugin.karma.add.assert_awaited_once()
        self.plugin.audit_log.append.assert_called_once()
        self.assertNotIn("确认卡结果", (await self.request("B"))[1])
        event, text = await self.request("A")
        self.assertEqual(text.count("已确认"), 1)
        await NetherLinkPlugin.acknowledge_action_notices(
            self.plugin, event, SimpleNamespace(role="assistant")
        )
        self.assertNotIn("确认卡结果", (await self.request("A"))[1])

    async def test_skipped_request_and_concurrent_receipt(self):
        event, _ = await self.request("A")
        first = await self.offer(event, "mc_effect")
        second = await self.offer(event, "mc_teleport")
        await self.flow.handle_action_result("Alex", first, False, "玩家取消")
        # 其他插件截停请求，未进入响应钩子。下一轮仍应收到通知。
        self.assertIn("已取消", (await self.request("A"))[1])
        event, text = await self.request("A")
        self.assertIn("已取消", text)
        await self.flow.handle_action_result("Alex", second, False, "地点无效")
        await NetherLinkPlugin.acknowledge_action_notices(
            self.plugin, event, SimpleNamespace(role="assistant")
        )
        _, text = await self.request("A")
        self.assertIn("地点无效", text)
        self.assertNotIn("已取消", text)
        self.plugin.karma.add.assert_not_awaited()
        self.flow._announce.assert_not_awaited()

    async def test_successful_effect_and_teleport_in_separate_batches(self):
        event, _ = await self.request("A")
        for tool in ("mc_effect", "mc_teleport"):
            token = await self.offer(event, tool)
            await self.flow.handle_action_result("Alex", token, True)
        with patch.object(action_flow, "NOTICE_BATCH", 1):
            event, text = await self.request("A")
            self.assertIn("持续", text)
            self.assertNotIn("spawn", text)
            await NetherLinkPlugin.acknowledge_action_notices(
                self.plugin, event, SimpleNamespace(role="assistant")
            )
            _, text = await self.request("A")
            self.assertIn("spawn", text)
            self.assertNotIn("持续", text)

    async def test_expiry_and_missing_conversation(self):
        for cid in (None, "A"):
            event, _ = await self.request(cid)
            token = await self.offer(event)
            await self.flow.handle_action_result("Alex", token, True)
        self.assertEqual(len(self.flow.pending_notices("A")), 1)
        self.assertFalse(self.flow.pending_notices(""))
        clock = SimpleNamespace(monotonic=lambda: float("inf"))
        with patch.object(action_flow, "time", clock):
            self.assertFalse(self.flow.pending_notices("A"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        os.environ["ASTRBOT_ROOT"] = root
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import action_flow
        import defaults
        from main import NetherLinkPlugin

        unittest.main()
