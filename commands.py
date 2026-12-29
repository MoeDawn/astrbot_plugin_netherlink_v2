# -*- coding: utf-8 -*-
"""指令执行：报价裁剪 → 原子扣费 → 下发等回执 → 失败退费。

与旧版口径一致，改动只在审计：`audit_log.append` 只入内存缓冲，
不再在事件循环上同步追加/裁剪文件。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime

from astrbot.api import logger

try:
    from .karma import clamp_cost
    from .protocol import CmdResult
except ImportError:  # 插件以顶层模块方式加载时
    from karma import clamp_cost
    from protocol import CmdResult


class CommandRunner:
    """指令执行接缝。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    def _audit(self, event: str, **fields) -> None:
        if not self.plugin.settings.log_command_audit:
            return
        rec = {"ts": datetime.now().isoformat(timespec="seconds"),
               "event": event}
        rec.update(fields)
        self.plugin.audit_log.append(rec)

    async def run_console_cmd(self, cmd: str, timeout: float = 8.0,
                              server_id: str = "") -> "CmdResult | None":
        """以控制台身份执行一条指令；None = 没有回执。"""
        if not self.plugin.transport.connected(server_id):
            return None
        cmd_id = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.plugin._pending_cmds[cmd_id] = fut
        if not await self.plugin.transport.send_to_mc(
            {"type": "command", "id": cmd_id, "cmd": cmd.lstrip("/")},
            server_id,
        ):
            self.plugin._pending_cmds.pop(cmd_id, None)
            return None
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self.plugin._pending_cmds.pop(cmd_id, None)
            return None

    async def inspect_items(self, player: str, slot: str, match: str,
                            limit: int, server_id: str) -> str:
        """让 MC 端查玩家背包，返回给 AI 看的文本。"""
        if not self.plugin.transport.connected(server_id):
            return "MC 服务器当前不在线，查不到背包。"
        req_id = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.plugin._pending_inspects[req_id] = fut
        if not await self.plugin.transport.send_to_mc(
            {"type": "inspect", "id": req_id, "player": player,
             # 整个背包 42 格：默认一次列完，不让 AI 拿到半截清单去猜
             "slot": slot, "match": match, "limit": int(limit or 50)},
            server_id,
        ):
            self.plugin._pending_inspects.pop(req_id, None)
            return "发给 MC 服务器的请求没送出去（连接刚断？），查不到背包。"
        try:
            return await asyncio.wait_for(fut, timeout=8.0)
        except asyncio.TimeoutError:
            self.plugin._pending_inspects.pop(req_id, None)
            return "MC 服务器 8 秒没回应，查不到背包。"

    # ------------------------------------------------------------------
    async def rollback_karma(self, key: str, spend: int, baseline: int,
                             reason: str, cmd: str) -> bool:
        """回滚一次好感扣减，返回是否真正复原。异常绝不外抛。"""
        try:
            await self.plugin.karma.add(key, spend)
            if self.plugin.karma.get(key) != baseline:
                logger.error(
                    f"NetherLink: 好感回滚失败！[{key}] 被白扣 {spend} 点未退回"
                    f"（{reason}，内存水位未回到 {baseline}）: {cmd}"
                )
                return False
            await self.plugin.karma.flush()
            return True
        except Exception as e:
            logger.error(
                f"NetherLink: 好感回滚失败！[{key}] 被白扣 {spend} 点未退回"
                f"（{reason}）: {cmd} — {e}"
            )
            return False

    async def refund_on_cancel(self, key: str, spend: int, cur: int,
                               cmd: str) -> None:
        """取消路径的退费；异常绝不外抛。"""
        if not spend:
            return
        try:
            if self.plugin.karma.get(key) != cur - spend:
                logger.info(
                    f"NetherLink: 指令被取消，但好感水位不在扣减后"
                    f"（应为 {cur - spend}），判定已退费或未扣成，"
                    f"跳过重复退费: {cmd}"
                )
                return
            if await self.rollback_karma(key, spend, cur, "任务被取消", cmd):
                logger.warning(
                    f"NetherLink: 指令被取消（未执行），已退回好感 {spend} "
                    f"[{key}]: {cmd}"
                )
        except asyncio.CancelledError:
            logger.error(
                f"NetherLink: 指令被取消时好感退费过程被中断（是否退回未知）！"
                f"[{key}] 涉及 {spend} 点: {cmd}"
            )
            raise
        except Exception as e:
            logger.error(
                f"NetherLink: 指令取消后退费失败 [{key}] 涉及 {spend} 点: "
                f"{cmd} — {e}"
            )

    # ------------------------------------------------------------------
    async def exec_command_for(self, initiator: str, cmd: str, source: str,
                               qq: str = "", cost: int = 0,
                               server_id: str = "") -> str:
        """执行指令并返回给 LLM 的结果文本。

        本方法不含任何权限判断、不持有指令名单——是否该执行由 AI 依提示词
        自行决定，插件只负责执行与原子化的好感扣费。
        """
        try:
            if not cmd:
                return "错误：指令为空。"
            spend = clamp_cost(cost, self.plugin.settings.max_command_cost)
            cur = 0
            key = self.plugin.karma.identity_key(source, initiator, qq)
            # 这条指令的审计 id：发出与结局两条记录共用，面板据此合成一行（panel.merge_audit）
            aid = uuid.uuid4().hex[:12]

            self._audit(
                "request", id=aid, source=source, initiator=initiator, qq=qq or "",
                server=server_id or "auto", cmd=cmd, quoted=spend, spent=0,
                note="",
            )
            if spend:
                cur = self.plugin.karma.get(key)
                if cur < spend:
                    logger.info(
                        f"NetherLink: 好感不足拒绝执行 [{key}] 需要 {spend} "
                        f"现有 {cur}: {cmd}"
                    )
                    self._audit(
                        "rejected", id=aid, source=source, initiator=initiator,
                        qq=qq or "", server=server_id or "auto", cmd=cmd,
                        quoted=spend, spent=0,
                        note=f"好感不足（需要 {spend} 现有 {cur}）",
                    )
                    return (
                        f"好感不足：本次需要 {spend}，发起者当前好感为 {cur}，"
                        f"不足以支付，指令未执行。"
                    )
                await self.plugin.karma.add(key, -spend)

            try:
                if not self.plugin.transport.connected():
                    self._audit(
                        "failed", id=aid, source=source, initiator=initiator,
                        qq=qq or "", server=server_id or "auto", cmd=cmd,
                        quoted=spend, spent=0, note="MC 未连接",
                    )
                    if spend and not await self.rollback_karma(
                        key, spend, cur, "MC 未连接", cmd
                    ):
                        return (
                            f"MC 服务器当前不在线，指令未执行；"
                            f"好感回滚亦失败，已扣的 {spend} 点未退回。"
                        )
                    return "MC 服务器当前不在线，无法执行指令。"

                result = await self.run_console_cmd(cmd, server_id=server_id)
                failure = None
                if result is None:
                    failure = (
                        "指令已发送，但 8 秒内未收到服务器回执"
                        "（可能仍在执行）"
                    )
                    reason = "指令超时无回执"
                elif not result.ok:
                    failure = f"指令执行失败。服务器输出：\n{result.output}"
                    reason = "服务器回报执行失败"
                if failure is not None:
                    self._audit(
                        "failed", id=aid, source=source, initiator=initiator,
                        qq=qq or "", server=server_id or "auto", cmd=cmd,
                        quoted=spend, spent=0, note=reason,
                    )
                    if not spend:
                        return failure
                    if not await self.rollback_karma(
                        key, spend, cur, reason, cmd
                    ):
                        return (
                            f"{failure}；好感回滚亦失败，"
                            f"已扣的 {spend} 点未退回。"
                        )
                    logger.error(
                        f"NetherLink: 指令执行失败（{reason}）已回滚好感 "
                        f"{spend} [{key}]: {cmd}"
                    )
                    return f"{failure}\n（好感未扣除）"

                logger.info(
                    f"NetherLink: [指令审计] 成功 来源={source} "
                    f"发起者={initiator} qq={qq or '-'} "
                    f"目标={server_id or '自动'} 报价={spend} 消耗={spend} "
                    f"指令={cmd}"
                )
                self._audit(
                    "success", id=aid, source=source, initiator=initiator,
                    qq=qq or "", server=server_id or "auto", cmd=cmd,
                    quoted=spend, spent=spend, note="",
                )
                output = result.output
                if spend:
                    if output:
                        return (
                            f"指令已执行（消耗好感 {spend}）。服务器输出：\n{output}"
                        )
                    return f"指令已执行（消耗好感 {spend}，无返回输出）。"
                if output:
                    return f"指令已执行。服务器输出：\n{output}"
                return "指令已执行（无返回输出）。"
            except asyncio.CancelledError:
                await self.refund_on_cancel(key, spend, cur, cmd)
                raise
        except Exception as e:
            logger.error(f"NetherLink: 执行指令失败: {e}")
            return f"执行出错: {e}"
