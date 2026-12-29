# -*- coding: utf-8 -*-
"""NetherLink 工具编排：注册工具 → 校验 → 定价 → 发确认卡 → 结算。

`plugin.actions`。与 `Transport(self)` / `Dispatcher(self)` 同模式：持有 plugin 引用做
跨域访问（transport / karma / commands / prompts / 配置），待确认队列与 token 计数器由
插件持有（`terminate()` 要直接清掉它们）。

定价工具（mc_trade / mc_effect / mc_teleport）：
    校验参数 → 认物品 / 量坐标 / 定位 → 定价 → 查余额 → 发卡（**什么都不执行**）
    → 玩家点确认 → MC 执行 steps → 回报 action_result → 扣好感、播报、审计、写回会话

送礼（mc_gift）没有确认卡：校验 → 认物品 → `action_run` 让 MC 立即执行 → 回报 →
    动好感（多少由 AI 定）、播报两行（结果 + AI 的留言）、审计。

免费工具（mc_inspect / mc_command / mc_karma）直接执行，当场返回。

AI 不出任何价格：它只填物品、数量、等级、组件，钱由 `pricing.py` 按价目表算。
它也不填槽位：收什么、改哪一件由 `item_ops.py` 按整包清单自己找。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime

from astrbot.api import logger

# 兄弟模块双路导入（与 main.py 同一个写法）：AstrBot 把插件当包时 `from . import x`
# 成立；某些加载路径把它当顶层模块，那时只有 `import x` 能用。
try:
    from . import item_ops
    from . import mc_tools
    from . import nl_snapshot as snapshot_mod
    from . import pricing
except ImportError:  # 插件以顶层模块方式加载时
    import item_ops
    import mc_tools
    import nl_snapshot as snapshot_mod
    import pricing

try:
    from .settings import MC_REPLY_MAX_LEN
except ImportError:  # 插件以顶层模块方式加载时
    from settings import MC_REPLY_MAX_LEN

try:
    from .defaults import DEFAULT_ITEM_PRICE_TABLE
except ImportError:  # 插件以顶层模块方式加载时
    from defaults import DEFAULT_ITEM_PRICE_TABLE


# 确认卡 token 的起点。单调递增、绝不复用：复用会让上一张过期卡的旧 token 撞上新卡。
TOKEN_BASE = 10000

# 送礼收下时等 MC 回报的秒数。旧版 MC 插件不认识 `action_run`（不回话），到点按失败处理
RUN_TIMEOUT = 8.0
RUN_GRACE = 2.0                     # MC 端自己到点前必须回话，这边再多等这么久


@dataclass
class PendingAction:
    """一条「等结算」的请求：等玩家点确认的卡，或者已交给 MC 立即执行的送礼。

    MC 端渲染卡片时把 `token` 捕获进点击回调，点击后回报 `action_result{token}`；
    这里按 token 找回整条请求（含要执行的 steps）。
    """
    token: int
    tool: str
    label: str
    values: dict
    player: str
    server_id: str
    cost: int
    steps: list
    deadline: float
    # 这次动作对好感的**带符号**变化：定价工具是 -cost，送礼是 AI 定的 delta。
    karma_delta: int = 0
    # 发起这次动作的会话。玩家点确认后要把结果写回这个会话，否则 AI 的历史里
    # 永远停在「已发卡，等你点」。
    origin_umo: str = ""
    # 不等玩家点的那种（送礼收下）：MC 回报后把 `(ok, detail)` 放进这个 future，
    # 工具调用那边正等着它
    done: object = None


def new_token(counter: int) -> int:
    return max(int(counter), TOKEN_BASE - 1) + 1


def prune_pending(pending: dict, now: float) -> dict:
    """丢掉已过期的待确认项。"""
    return {k: v for k, v in pending.items() if v.deadline > now}


def take_pending(pending: dict, player: str, token, now: float):
    """取走**属于该玩家**的待确认项（取走即删除，防重复点击）。

    必须校验玩家：卡是私聊发的，但 token 是个整数、可能被猜到或传抄。
    返回 `(PendingAction | None, 可读的原因)`。
    """
    try:
        tk = int(token)
    except (TypeError, ValueError):
        return None, "确认码无效"
    item = pending.get(tk)
    if item is None:
        return None, "确认已失效，请重新发起请求"
    if item.player != player:
        # 别人的确认不当自己的用；也**不删**它（那是他的，还没过期）
        return None, "这不是你的确认请求"
    if item.deadline <= now:
        pending.pop(tk, None)
        return None, "确认已过期，请重新发起请求"
    pending.pop(tk, None)
    return item, ""


def _signed(n: int) -> str:
    return ("+" + str(n)) if n > 0 else str(n)


class ActionFlow:
    """工具编排接缝。本对象除了一份价目表缓存外没有状态，重建它不会丢东西。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self._price_cache = (None, None)

    # ------------------------------------------------------------------
    # 价目表
    # ------------------------------------------------------------------
    def price_table(self) -> pricing.PriceTable:
        """消息模板页的价目表。手改坏了就用默认表，并记一条 error（不静默）。"""
        text = self.plugin.prompts.get("item_price_table")
        cached_text, cached = self._price_cache
        if cached is not None and cached_text == text:
            return cached
        try:
            table = pricing.parse_price_table(text)
        except pricing.PriceError as e:
            logger.error(f"NetherLink: 价目表不可用，暂用默认价目表: {e}")
            table = pricing.parse_price_table(DEFAULT_ITEM_PRICE_TABLE)
        self._price_cache = (text, table)
        return table

    # ------------------------------------------------------------------
    # 注册与摘除
    # ------------------------------------------------------------------
    def register_tools(self) -> None:
        """按声明表注册工具（先摘掉上一轮的）。

        ⚠️ 任何失败都不连累插件启动，但必须有日志并写进面板错误位 ——
        静默不注册的症状是「AI 说没有这个工具」，与「没配」长得一样。
        """
        if self.plugin.context is None:
            return  # 测试替身没有工具管理器，静默跳过
        self.unregister_tools()
        try:
            tools = mc_tools.build_tools(
                self.plugin, include_priced=self.plugin.enable_actions)
        except mc_tools.ToolParamError as e:
            msg = "工具参数表生成失败（组件注册表加载出错）：%s" % e
            logger.error(f"NetherLink: {msg}")
            self.plugin._tools_error = msg
            return
        self.plugin._action_tools = {t.name: t for t in tools}
        self.refresh_tool_texts()
        try:
            self.plugin.context.add_llm_tools(*tools)
        except Exception as e:
            msg = "注册工具失败：%s" % e
            logger.error(f"NetherLink: {msg}")
            self.plugin._tools_error = msg
            self.plugin._action_tools = {}
            return
        self.plugin._tools_error = ""
        logger.info(
            f"NetherLink: 已注册 {len(tools)} 个工具"
            f"（{', '.join(sorted(self.plugin._action_tools))}）"
        )

    def unregister_tools(self) -> None:
        """把本插件注册的工具从注册表里摘掉。

        ⚠️ AstrBot 的 `add_llm_tools` 原样保存我们传入的对象，所以按**对象**比对：
        同名工具若是别人的，留着不动。
        """
        tools = self.plugin._action_tools
        if tools and self.plugin.context is not None:
            try:
                mgr = self.plugin.context.get_llm_tool_manager()
                for name, tool in tools.items():
                    if mgr.get_func(name) is tool:
                        mgr.remove_func(name)
            except Exception as e:
                logger.warning(f"NetherLink: 摘除工具失败（忽略）: {e}")
        tools.clear()

    def refresh_tool_texts(self) -> None:
        """把消息模板页的说明装到已注册的工具上（保存文案后调用，下一轮对话即生效）。"""
        tools = self.plugin._action_tools
        if not tools:
            return
        get = self.plugin.prompts.get
        line = "价目表(表内以表为准):" + pricing.render_price_table(self.price_table())
        for name, tool in tools.items():
            desc, param_descs = mc_tools.tool_texts(mc_tools.spec_of(name), get)
            mc_tools.apply_tool_texts(tool, desc, param_descs, line)

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------
    async def run_tool(self, name: str, event, raw: dict) -> str:
        """工具的执行入口（AI 调它时走这里）。参数错的消息写给 AI，让它改参数重试。"""
        try:
            handler = getattr(self, "_run_" + name[3:])
            return await handler(event, raw)
        except mc_tools.ToolParamError as e:
            return f"参数有误：{e}"
        except Exception as e:
            logger.error(f"NetherLink: 工具 {name} 执行失败: {e}")
            return f"执行出错: {e}"

    # ------------------------------------------------------------------
    # 发往哪台服务器
    # ------------------------------------------------------------------
    def _target_server(self, event, want) -> tuple:
        """这次调用发往哪台 MC：`(server_id, 给 AI 的错误消息)`。

        游戏侧恒用来源服（由连接唯一确定，给 AI 选的余地只会制造困惑）。
        QQ 侧：填了 server 按它解析；多台在线又没填就报错（空串在多台在线时会被
        `send_to_mc` 的「目标不明」保护拒发，那只会让 AI 摸不着头脑）。
        """
        ident = self.plugin._game_identity_from(event) if event is not None else None
        if ident:
            return str(ident.get("server_id") or ""), ""
        online = self.plugin._online_servers()
        want = str(want or "").strip()
        if want:
            resolved = self.plugin._resolve_target_server(want)
            if not resolved:
                names = "、".join(f"{d}（{s}）" for s, d in online) or "（当前无在线服务器）"
                return "", f"没有名为「{want}」的服务器在线。在线的是：{names}"
            return resolved, ""
        if len(online) > 1:
            names = "、".join(f"{d}（上报名: {s}）" for s, d in online)
            return "", (
                f"当前有 {len(online)} 台 MC 服务器在线，必须用 server 参数指明发往哪一台"
                f"（填上报名或显示名都可）。在线的是：{names}")
        return (online[0][0] if online else ""), ""

    def _unreachable_message(self, online=None) -> str:
        """确认卡 / 快照请求没发出去时给 LLM 的话。多台在线时要把可选的列出来。"""
        if online is None:
            try:
                online = list(self.plugin._online_servers())
            except Exception as e:
                logger.warning(f"NetherLink: 取在线服务器清单失败（忽略）: {e}")
                online = []
        if len(online) > 1:
            listed = "、".join(f"{disp}（上报名: {sid}）" for sid, disp in online)
            return (
                f"当前有 {len(online)} 台 MC 服务器在线，你的调用没指明发给哪一台，"
                f"本次没有执行。\n在线：{listed}\n"
                f"请填 server 参数（上报名或显示名都认）后重试；若玩家没说发给哪台，先问他。")
        if not online:
            return "当前没有 MC 服务器在线，本次没有执行。"
        return "MC 服务器不可用，本次没有执行。"

    # ------------------------------------------------------------------
    # 免费工具
    # ------------------------------------------------------------------
    async def _run_inspect(self, event, raw: dict) -> str:
        values = mc_tools.validate_inspect(raw)
        server_id, err = self._target_server(event, values["server"])
        if err:
            return err
        return await self.plugin.commands.inspect_items(
            values["player"], values["slot"], values["match"], values["limit"], server_id)

    async def _run_command(self, event, raw: dict) -> str:
        values = mc_tools.validate_command(raw)
        ctx = self.plugin._game_identity_from(event)
        if ctx is not None:
            out = await self.plugin.commands.exec_command_for(
                initiator=ctx["player"], cmd=values["cmd"], source="game",
                cost=values["cost"], server_id=ctx["server_id"])
        else:
            qq = str(event.get_sender_id() or "")
            target, err = self._target_server(event, values["server"])
            if err:
                return err
            out = await self.plugin.commands.exec_command_for(
                initiator=str(event.get_sender_name() or qq), cmd=values["cmd"],
                source="qq", qq=qq, cost=values["cost"], server_id=target)
        return out[:MC_REPLY_MAX_LEN] if out else out

    async def _run_karma(self, event, raw: dict) -> str:
        delta = mc_tools.validate_karma(raw)["delta"]
        ctx = self.plugin._game_identity_from(event)
        if ctx is not None:
            key = self.plugin.karma.identity_key("game", ctx["player"], "")
            origin = "游戏内对话"
        else:
            qq = str(event.get_sender_id() or "")
            key = self.plugin.karma.identity_key(
                "qq", str(event.get_sender_name() or qq), qq)
            origin = "QQ 对话"
        if not delta:
            return (
                f"[{key}] 当前好感值：{self.plugin.karma.get(key)}"
                f"（范围 {self.plugin.karma_min}~{self.plugin.karma_max}）。"
            )
        old, new = await self.plugin.karma.add(key, delta, origin=origin)
        return f"[{key}] 好感值 {old} → {new}（本次 {int(delta):+d}）。"

    # ------------------------------------------------------------------
    # 定价工具
    # ------------------------------------------------------------------
    def _server_supports(self, server_id: str, feature: str) -> bool:
        """这台 MC 插件在握手时声明过这项能力吗。旧版插件的 hello 不带 features，一律当作不支持。"""
        conn = self.plugin._mc_conns.get(server_id)
        return feature in (getattr(conn, "features", None) or ())

    async def _run_trade(self, event, raw: dict) -> str:
        values = mc_tools.validate_trade(raw)
        server_id, err = self._target_server(event, values["server"])
        if err:
            return err
        if not server_id:
            return self._unreachable_message()
        # 加减附魔要 MC 端在真物品上合并：旧版插件会忽略这两个字段（钱扣了、附魔没动），
        # 所以在发任何帧之前就按握手能力位拦下
        if any(it.get("enchant_add") or it.get("enchant_remove") for it in values["modify"]) \
                and not self._server_supports(server_id, mc_tools.ENCHANT_FEATURE):
            return (f"服务器 {self.plugin.transport.server_display(server_id)} 的 MC 插件不支持加减附魔"
                    f"（要 {mc_tools.ENCHANT_FEATURE_SINCE} 及以上）；"
                    "只改名、写说明、给新东西不受影响。")
        # 认物品、挑槽位：收的、改的按整包清单找，给的要服务器造得出来。
        # 都在发卡之前 —— 那一格没有 / 东西造不出来，现在就让 AI 知道，玩家还没看到卡。
        # 要收的和要造的同时问 MC（不改东西时互不依赖），少等一次往返。
        try:
            ops = item_ops.ItemOps(self.plugin, server_id, values["player"])
            values["take"], values["modify"] = await ops.prepare(
                values["take"], values["modify"], values["give"])
            mc_tools.no_slot_overlap(values["take"], values["modify"])
        except snapshot_mod.SnapshotError as e:
            return str(e)
        cost = pricing.trade_cost(self.price_table(), values["give"],
                                  values["modify"], values["take"])
        poor = self._insufficient(values["player"], cost, "mc_trade")
        if poor:
            return poor
        steps = mc_tools.trade_steps(values["take"], values["modify"], values["give"])
        card = mc_tools.trade_card(values, cost)
        return await self._offer("mc_trade", values, steps, card, cost,
                                 event, server_id)

    async def _run_gift(self, event, raw: dict) -> str:
        """送礼：没有确认卡，AI 说收就收、说拒就拒，好感变化也是它定的。

        收下 = 把东西从玩家身上拿走（`action_run`，MC 端复核后执行）再动好感；
        婉拒 = 不碰游戏，直接动好感。两种都在公屏和群里播报两行：结果 + AI 的留言。
        MC 没回话或回报失败时**什么都不动**（东西、好感、播报都没有）。
        """
        values = mc_tools.validate_gift(raw)
        player = values["player"]
        server_id, err = self._target_server(event, values["server"])
        if err:
            return err
        accept = values["decision"] == "accept"
        if not server_id:
            return self._unreachable_message()
        try:
            ops = item_ops.ItemOps(self.plugin, server_id, player)
            if accept:
                # 没说是什么：就是他拿在主手的那一组
                values["items"] = await ops.take(values["items"] or [dict(item_ops.HAND_WANT)])
            elif not values["items"]:
                # 婉拒也要播报「送了什么」：看一眼他手上拿的（只读）
                values["items"] = await ops.hand()
                if not values["items"]:
                    return (f"{player} 手上没有拿东西，你也没填 items。"
                            f"请填 items（至少写 display_name），或者请他拿在手上再说一次。")
            else:
                values["items"] = [dict(slot="", id=e["id"], count=e["count"] or 1,
                                        name=e["name"], components="")
                                   for e in values["items"]]
        except snapshot_mod.SnapshotError as e:
            return str(e)
        if accept:
            state, ok, detail = await self._run_now(values, server_id, event)
            if state != "done":
                return detail
            if not ok:
                return (f"没收成：{detail or 'MC 端没有说明原因'}。"
                        f"东西没动，好感没变，也没有播报。\n"
                        f"用 mc_inspect 看一眼他现在拿的是什么再试，"
                        f"或者改成婉拒（decision 填 reject）。")
        else:
            await self._settle(self._new_item(values, [], server_id, event), True, "")
        segs = mc_tools.segments_text(mc_tools.gift_segments(values["items"]))
        return (f"已{'收下' if accept else '婉拒'} {player} 的 {segs}，"
                f"好感 {_signed(values['delta'])}。公屏和群里已播出你的留言。"
                f"回一句话就好，不要再调工具。")

    def _new_item(self, values: dict, steps: list, server_id: str, event) -> PendingAction:
        """造一条送礼的待结算项（token 单调递增，与确认卡共用一个序列）。"""
        now = time.monotonic()
        token = new_token(self.plugin._action_token_seq)
        self.plugin._action_token_seq = token
        self.plugin._pending_actions = prune_pending(self.plugin._pending_actions, now)
        return PendingAction(
            token=token, tool="mc_gift", label=mc_tools.spec_of("mc_gift").label,
            values=dict(values), player=values["player"], server_id=server_id,
            cost=0, steps=steps, deadline=now + RUN_TIMEOUT + 5,
            karma_delta=values["delta"],
            origin_umo=str(getattr(event, "unified_msg_origin", "") or ""))

    async def _run_now(self, values: dict, server_id: str, event) -> tuple:
        """不等玩家点：steps 交给 MC 立即执行，等它回报。`(状态, ok, 原因)`。

        状态 `done` = MC 回报了（结算已在 `handle_action_result` 里做完）；
        `unreachable` / `timeout` = 谁都没动，`原因` 是给 AI 的话。
        """
        item = self._new_item(values, mc_tools.take_steps(values["items"]), server_id, event)
        item.done = asyncio.get_running_loop().create_future()
        self.plugin._pending_actions[item.token] = item
        sent = await self.plugin.transport.send_to_mc(
            {"type": "action_run", "token": item.token, "player": item.player,
             "steps": item.steps, "ttl_seconds": RUN_TIMEOUT},
            server_id)
        if not sent:
            self.plugin._pending_actions.pop(item.token, None)
            return "unreachable", False, self._unreachable_message()
        try:
            ok, detail = await asyncio.wait_for(item.done, timeout=RUN_TIMEOUT + RUN_GRACE)
        except asyncio.TimeoutError:
            self.plugin._pending_actions.pop(item.token, None)
            return "timeout", False, (
                f"MC 端 {RUN_TIMEOUT:g} 秒没有回话（可能是旧版 MC 插件，不认识即时执行）。"
                f"东西没动，好感没变，也没有播报。")
        return "done", ok, detail

    async def _run_effect(self, event, raw: dict) -> str:
        values = mc_tools.validate_effect(raw)
        server_id, err = self._target_server(event, values["server"])
        if err:
            return err
        cost = pricing.effect_price(values["effect"], values["level"], values["seconds"])
        poor = self._insufficient(values["player"], cost, "mc_effect")
        if poor:
            return poor
        steps = [{"op": "command", "cmd": mc_tools.effect_command(values)}]
        return await self._offer("mc_effect", values, steps,
                                 mc_tools.effect_card(values, cost), cost,
                                 event, server_id)

    async def _run_teleport(self, event, raw: dict) -> str:
        values = mc_tools.validate_teleport(raw)
        server_id, err = self._target_server(event, values["server"])
        if err:
            return err
        # 最低也要 1 好感（跨维度 11）。连这个都付得起才去量距离、找结构 ——
        # 那是 1~2 次往返，最长要等 5 + 8 秒；付不起的现在就说，不让 AI 干等
        same = floor = pricing.teleport_price(0.0)
        if values.get("dimension"):
            floor = pricing.cross_dimension_price(floor)
        if values.get("dimension"):
            hint = ("同维度传送最低只要 %d 好感，跨维度最低 %d；可以改成同维度的地点、委婉拒绝，"
                    "或等他好感涨上来再说。" % (same, floor))
        else:
            hint = "这已是最低价，没有更便宜的方案：可以委婉拒绝，或等他好感涨上来再说。"
        poor = self._insufficient(values["player"], floor, "mc_teleport", at_least=True, hint=hint)
        if poor:
            return poor
        pos = await self._position(values["player"], server_id)
        located = None
        if "locate" in values:
            result = await self.plugin.commands.run_console_cmd(
                mc_tools.locate_command(values), timeout=8.0, server_id=server_id)
            located = (mc_tools.parse_locate(result.output)
                       if result is not None and result.ok else None)
        plan = mc_tools.teleport_plan(values, pos, located)
        poor = self._insufficient(values["player"], plan["cost"], "mc_teleport")
        if poor:
            return poor
        values["target"] = plan["target"]   # 播报与写回会话时说去了哪
        return await self._offer("mc_teleport", values,
                                 [{"op": "command", "cmd": plan["cmd"]}],
                                 plan["card"], plan["cost"], event, server_id)

    async def _position(self, player: str, server_id: str):
        """玩家的坐标（量距离、换算相对坐标用）。拿不到返回 None。"""
        if not self.plugin.transport.connected(server_id):
            return None
        result = await self.plugin.commands.run_console_cmd(
            mc_tools.position_command(player), timeout=5.0, server_id=server_id)
        pos = (mc_tools.parse_position(result.output)
               if result is not None and result.ok else None)
        if pos is None:
            logger.warning(f"NetherLink: 没拿到 {player} 的坐标，传送按距离 0 计价")
        return pos

    def _insufficient(self, player: str, cost: int, tool: str, at_least: bool = False,
                      hint: str = None):
        """发卡前查余额：买不起就不发卡。返回给 AI 的话，买得起返回 None。

        `at_least`：这时只知道下限（传送量距离之前），话里要说「至少需要」。
        `hint`：给 AI 的下一步建议；不传按工具给一句通用的。
        """
        if not cost:
            return None
        have = self.plugin.karma.get(self.plugin.karma.identity_key("game", player, ""))
        if cost <= have:
            return None
        if not hint:
            if tool == "mc_trade":
                hint = "可以委婉拒绝；也可以让他交材料来换（mc_trade 里填 take，材料按价目表折抵）。"
            else:
                hint = "可以委婉拒绝，或换个便宜些的方案（低等级、更短的时间、更近的地方）。"
        return (f"好感不足：{player} 现有 {have} 好感，这一单{'至少' if at_least else ''}需要 {cost}。"
                f"确认卡没有发出，什么都没执行。\n{hint}")

    async def _offer(self, tool: str, values: dict, steps: list, card: dict, cost: int,
                     event, server_id: str, karma_delta: int = None) -> str:
        """登记待确认项、把确认卡发给 MC。**本函数绝不执行指令、绝不动好感。**"""
        player = values["player"]
        label = mc_tools.spec_of(tool).label
        now = time.monotonic()
        # 这次动作对好感的**带符号**变化：定价工具是 -cost（送礼不走这里，它的 delta 是 AI 填的）。
        # 待确认项与回给 AI 的话术必须用同一个数——算两遍就会各说各话
        # （曾出过「卡片写扣 6、话术说不扣好感」的错）。
        delta = int(karma_delta) if karma_delta is not None else -int(cost)
        token = new_token(self.plugin._action_token_seq)
        self.plugin._action_token_seq = token
        self.plugin._pending_actions = prune_pending(self.plugin._pending_actions, now)
        self.plugin._pending_actions[token] = PendingAction(
            token=token, tool=tool, label=label, values=dict(values), player=player,
            server_id=server_id, cost=cost, steps=steps,
            deadline=now + self.plugin.action_confirm_ttl,
            karma_delta=delta,
            origin_umo=str(getattr(event, "unified_msg_origin", "") or ""))
        ok = await self.plugin.transport.send_to_mc(
            {"type": "action_offer", "token": token, "player": player,
             "action": tool, "card": card, "steps": steps,
             # MC 端据此给卡片设同样的过期时间；过期后点击一律拒绝，
             # 避免 AstrBot 已认不出 token（不扣好感）而 MC 照给东西。
             "ttl_seconds": self.plugin.action_confirm_ttl},
            server_id)
        if not ok:
            self.plugin._pending_actions.pop(token, None)
            return self._unreachable_message()
        logger.info(
            f"NetherLink: 已发确认卡 | 玩家={player} 工具={tool} 好感={cost} "
            f"token={token} 步骤={len(steps)} 有效期={self.plugin.action_confirm_ttl:g}s")
        if delta > 0:
            what = f"给 {player} 加 {delta} 好感"
        elif delta < 0:
            what = f"扣 {abs(delta)} 好感"
        else:
            what = "不扣好感"
        # 🔴 必须说死「还没扣费」，并给出该说的话术：2026-10-11 真机暴露，AI 看到
        #    「消耗 2 好感」就对玩家说「2 点好感跑不掉」，而实际上分文未扣。
        return (
            f"已向 {player} 私聊发送「{label}」确认卡。此刻什么都没发生，好感也没动。"
            f"等 {player} 点「确认」那一刻，插件才会{what}并执行。"
            f"\n你现在只该回一句话，语义类似："
            f"「已经记下你的需求了，看看私信里的卡片，确认无误就点执行吧」。"
            f"\n不许说的：已经给了 / 已经扣了 / 好感我收下了 —— 好感是玩家点确认时才动的。"
            f"\n也不要再调任何工具（包括 mc_karma）；就此停下，等他点。"
        )

    # ------------------------------------------------------------------
    # 玩家点确认之后
    # ------------------------------------------------------------------
    async def handle_action_result(self, player: str, token, ok: bool,
                                   detail: str = "") -> None:
        """MC 端执行完 steps 后回报（`action_result{player, token, ok, detail}`）。

        执行已经发生在 MC 端，这边做三件事：取走待确认项（防重复）、`ok` 才动好感、
        把结果写回发起会话。失败与取消都写回，但不动好感。
        ⚠️ 已知小口子：MC 执行完、回报到达之前 AstrBot 掉线 ⇒ 东西给了、好感没扣。接受。
        """
        now = time.monotonic()
        item, _why = take_pending(self.plugin._pending_actions, player, token, now)
        if item is None:
            # 过期 / 重复 / 不是他的。MC 那边已经执行了，这边无从补救，
            # 但也不该把别人的好感算到他头上。
            logger.warning(
                f"NetherLink: 收到无法匹配的 action_result | 玩家={player} "
                f"token={token} ok={ok}")
            return
        await self._settle(item, ok, detail)
        # 不等玩家点的那种（送礼收下）：工具调用那边正等着这个结果
        if item.done is not None and not item.done.done():
            item.done.set_result((ok, detail))

    async def _settle(self, item: PendingAction, ok: bool, detail: str) -> None:
        """结算的**唯一入口**：只有 ok 才动好感；播报、审计、写回会话都在这一处。"""
        player = item.player
        if not ok:
            logger.info(
                f"NetherLink: 动作未执行（MC 端回报失败）| 玩家={player} "
                f"token={item.token} 原因={detail or '未说明'}")
            self._write_audit(player, item.tool, item.server_id, False, detail,
                              item.token, 0)
            await self._append_notice(item, False, detail)
            return
        if item.karma_delta:
            key = self.plugin.karma.identity_key("game", player, "")
            await self.plugin.karma.add(key, item.karma_delta, origin="工具结算")
        await self._announce(item.tool, item.values, item.server_id, item.cost,
                             segments=self._segments(item))
        self._write_audit(player, item.tool, item.server_id, True, "",
                          item.token, item.karma_delta)
        await self._append_notice(item, True, "")

    # ------------------------------------------------------------------
    # 播报 / 审计 / 写回会话
    # ------------------------------------------------------------------
    def _segments(self, item: PendingAction) -> list:
        if item.tool == "mc_trade":
            v = item.values
            return mc_tools.trade_segments(v["take"], v["give"], v["modify"], item.cost)
        if item.tool == "mc_gift":
            return mc_tools.gift_segments(item.values["items"])
        return []

    async def _announce(self, tool: str, values: dict, server_id: str, cost: int,
                        segments: list = ()) -> None:
        """执行成功后在公屏（+ 绑定群）播报。播报失败不连累扣费 / 执行。

        一次可以播几行（送礼是「结果 + AI 的留言」两行），按顺序发。
        """
        try:
            templates = self.plugin.settings.templates
            player = values["player"]
            server = self.plugin.transport.server_display(server_id)
            lines = []            # [(模板 id, 占位符, 结构化部件)]
            if tool == "mc_trade":
                lines.append(("action_trade", {"summary": mc_tools.segments_text(segments)}, []))
            elif tool == "mc_gift":
                accept = values["decision"] == "accept"
                segs = mc_tools.gift_segments(values["items"])
                lines.append((
                    "action_gift_accept" if accept else "action_gift_reject",
                    {"items": mc_tools.segments_text(segs), "delta": _signed(values["delta"])},
                    # 带真实 ID 的条目才有悬停：收下后那一格空了，只能靠它
                    mc_tools.segments_parts(segs)))
                lines.append(("action_gift_say", {"say": values["message"]}, []))
            elif tool == "mc_effect":
                lines.append(("action_effect", {
                    "effect": mc_tools.effect_display_name(values["effect"]),
                    "duration": mc_tools.format_duration(values["seconds"])}, []))
            else:
                lines.append(("action_teleport", {"target": values.get("target", "")}, []))
            for key, kw, parts in lines:
                tpl = templates.get(key, "")
                if not tpl:
                    continue
                line = self.plugin.transport.fmt(
                    tpl, **dict(kw, player=player, cost=cost, server=server,
                                bot=self.plugin.settings.mc_bot_name))
                if not line:
                    continue
                payload = {"type": "bot_reply", "line": line}
                if parts:
                    payload["parts"] = parts
                    payload["player"] = player
                await self.plugin.transport.send_to_mc(payload, server_id)
                await self.plugin.transport.broadcast(line)
        except Exception as e:
            logger.warning(f"NetherLink: 工具完成播报失败（忽略）: {e}")

    def _write_audit(self, player: str, tool: str, server_id: str, ok: bool,
                     detail: str, token: int, delta: int) -> None:
        """工具结算落一条审计（与指令审计同一个开关、同一份 audit.jsonl）。

        `initiator` / `cmd` / `event` 三个字段要齐 —— 面板的过滤只认它们。
        工具没有指令原文，`cmd` 就放工具名，管理员搜得到。
        """
        if not self.plugin.settings.log_command_audit:
            return
        try:
            self.plugin.audit_log.append({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "event": "action",
                "initiator": player,
                "cmd": tool,
                "server": server_id or "auto",
                "action": tool,
                "token": int(token or 0),
                "ok": bool(ok),
                "delta": int(delta or 0),
                "note": detail or "",
            })
        except Exception as e:
            logger.warning(f"NetherLink: 工具审计失败（已忽略）: {e}")

    def _result_text(self, item: PendingAction) -> str:
        if item.tool == "mc_trade":
            return mc_tools.segments_text(self._segments(item))
        if item.tool == "mc_gift":
            return "送礼 " + mc_tools.segments_text(self._segments(item))
        if item.tool == "mc_effect":
            v = item.values
            return "%s,持续 %s" % (mc_tools.effect_display_name(v["effect"]),
                                   mc_tools.format_duration(v["seconds"]))
        return "到达 " + str(item.values.get("target", ""))

    async def _append_notice(self, item: PendingAction, ok: bool, detail: str) -> None:
        """把动作结果追加进发起会话的历史（role=user 的系统通知）。

        不写回的话，AI 的上下文里没有「玩家点了确认」这件事，下次聊天它会说
        没收到确认。纯旁路：拿不到会话或任何异常都只记 warning。
        """
        umo = str(getattr(item, "origin_umo", "") or "")
        if not umo:
            return
        try:
            mgr = getattr(self.plugin.context, "conversation_manager", None)
            if mgr is None:
                return
            cid = await mgr.get_curr_conversation_id(umo)
            if not cid:
                return
            head = f"[系统通知] 你为 {item.player} 发起的「{item.label}」"
            if ok:
                if item.karma_delta < 0:
                    how = f"消耗 {abs(item.karma_delta)} 好感"
                elif item.karma_delta > 0:
                    how = f"好感 +{item.karma_delta}"
                else:
                    how = "不涉及好感"
                text = (f"{head}已被点击确认并执行完成,无需再次执行。\n"
                        f"结果:{self._result_text(item)},{how}")
            elif "取消" in (detail or ""):
                text = f"{head}被玩家取消,未执行,好感未变。"
            else:
                text = f"{head}执行失败,未生效,好感未变。" + \
                    (f"\n原因:{detail}" if detail else "")
            # 用纯 dict（与 AstrBot 自己的 history_saver 同款），不依赖版本间可能漂移的类
            await mgr.add_message_pair(
                cid,
                {"role": "user", "content": text},
                {"role": "assistant", "content": "[已记录]"},
            )
            logger.info(
                f"NetherLink: 工具结果已写回会话 | umo={umo} 玩家={item.player} ok={ok}")
        except Exception as e:
            logger.warning(f"NetherLink: 工具结果写回会话失败（忽略）: {e}")
