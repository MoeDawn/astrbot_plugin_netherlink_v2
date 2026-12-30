# -*- coding: utf-8 -*-
"""NetherLink — Minecraft 服务器 × QQ 群双向消息互通（v2）。

架构：
    QQ群 <-> NapCat/Lagrange <-> AstrBot(本插件) <-WebSocket/JSON行-> MC 端

本插件职责：
    1. 启动 WebSocket 服务端，接收 MC 端连入（token 鉴权；重连由 MC 端负责）
    2. 绑定群 QQ 消息 -> 渲染后下发 MC 广播
    3. MC 事件 -> 按模板推群；bot_chat 走 AstrBot 原生平台管线
    4. 注册内置 LLM 工具：给物品、药水效果、传送由插件定价并发确认卡；送礼没有确认卡，
       由 AI 判断收不收、定好感变化，插件让 MC 立即执行；
       mc_inspect / mc_command / mc_karma 直接执行（不做权限判断）
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

# ⚠️ 平台适配器必须在**模块导入期**注册：AstrBot 是「先加载插件、后初始化平台」，
# 惰性导入会让注册赶不上框架的平台初始化。
try:
    from . import mc_platform  # noqa: F401
except ImportError:  # 插件以顶层模块方式加载时
    import mc_platform  # noqa: F401

# 面板三件套：旧版 AstrBot 没有这个模块，必须守卫式导入，
# 否则 import 阶段就抛 ImportError、整个插件加载失败。
try:
    from astrbot.api.web import error_response, json_response, request
except ImportError:
    error_response = None
    json_response = None
    request = None

PANEL_AVAILABLE = (
    json_response is not None and error_response is not None and request is not None
)

try:
    from . import action_flow
    from . import audit
    from . import binding_flow
    from . import bindings
    from . import data_dir
    from . import defaults
    from . import handoff
    from . import item_components  # noqa: F401
    from . import mc_platform as _mc_platform
    from . import panel
    from .settings import (
        DEFAULT_SERVER_DISPLAY,
        GAME_PLATFORM_ID,
        PLUGIN_NAME,
        Settings,
    )
    from .transport import Transport
    from .dispatcher import Dispatcher
    from .karma_service import KarmaService
    from .binding_service import BindingService
    from .commands import CommandRunner
    from .action_flow import ActionFlow
    from .karma_sync import KarmaSync
    from .qq_commands import QqCommands
    from . import qq_commands
    from .ws_server import WsServer
    from .persistence import AuditLog, Persistence
    from .prompt_store import PromptStore
    from .panel_api import PanelApi
    from .nl_platform_svc import GamePlatform
    from .nl_prompt import (
        _append_ephemeral_user_context,
        _component_placeholder,
        _fill_placeholders,
        _has_injected_context,
        _mc_chain_to_plain,
        _render_template,
        _strip_section_codes,
        _tellraw_json_escape,
        render_karma_rules,
    )
except ImportError:  # 插件以顶层模块方式加载时
    import action_flow
    import audit
    import binding_flow
    import bindings
    import data_dir
    import defaults
    import handoff
    import item_components  # noqa: F401
    import mc_platform as _mc_platform
    import panel
    from settings import (
        DEFAULT_SERVER_DISPLAY,
        GAME_PLATFORM_ID,
        PLUGIN_NAME,
        Settings,
    )
    from transport import Transport
    from dispatcher import Dispatcher
    from karma_service import KarmaService
    from binding_service import BindingService
    from commands import CommandRunner
    from action_flow import ActionFlow
    from karma_sync import KarmaSync
    from qq_commands import QqCommands
    import qq_commands
    from ws_server import WsServer
    from persistence import AuditLog, Persistence
    from prompt_store import PromptStore
    from panel_api import PanelApi
    from nl_platform_svc import GamePlatform
    from nl_prompt import (
        _append_ephemeral_user_context,
        _component_placeholder,
        _fill_placeholders,
        _has_injected_context,
        _mc_chain_to_plain,
        _render_template,
        _strip_section_codes,
        _tellraw_json_escape,
        render_karma_rules,
    )


def _read_own_version() -> str:
    """读插件自身版本（metadata.yaml 的 version），读不到返回空串。"""
    try:
        p = Path(__file__).resolve().parent / "metadata.yaml"
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip("'" + '"')
    except Exception:
        pass
    return ""


class NetherLinkPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.settings = Settings(config)
        self.netherlink_version: str = _read_own_version()
        # 数据目录换成 data/plugin_data/<插件名>/（v0.0.3）：旧目录的数据先迁过来。
        # 🔴 必须在下面任何东西读写数据文件之前（交接条 / 文案 / 审计 / 绑定表构造时就读）
        self._migrate_legacy_data()

        # ---- 其它模块经 plugin.* 读的那几项 ----
        self.ws_bindings = self.settings.ws_bindings
        self.admin_qq = self.settings.admin_qq
        self.admin_mc = self.settings.admin_mc
        self.group_names = self.settings.group_names
        self.enable_actions = self.settings.enable_actions
        self.karma_min = self.settings.karma_min
        self.karma_max = self.settings.karma_max
        self.karma_initial = self.settings.karma_initial
        self.action_confirm_ttl = self.settings.action_confirm_ttl
        self._karma_dir = self.settings.karma_dir
        self._audit_path = self.settings.audit_path

        # ---- 运行时状态 ----
        self._runner = None
        self._ws_task: asyncio.Task | None = None
        self._live_ws: set = set()
        self._mc_conns: dict = {}
        self._display_by_server: dict = {}
        self._port_owner: dict = {}
        self._server_offline_tasks: dict = {}
        self._terminating: bool = False
        # 上一个实例卸载时在线的服务器 {服务器: 卸载时刻}（见 handoff.py）
        self._handoff: dict = handoff.read_handoff(self.settings.handoff_path)
        self._pending_cmds: dict = {}
        self._pending_inspects: dict = {}
        self._pending_snapshots: dict = {}
        self._pending_inventories: dict = {}    # 整包清单请求 {id: future}
        self._pending_actions: dict = {}
        # 确认卡 token 单调递增、从 TOKEN_BASE 起（与快捷指令的审计 id 不混）
        self._action_token_seq: int = action_flow.TOKEN_BASE - 1
        self._action_tools: dict = {}       # 已注册的工具对象 {名字: 工具}
        self._tools_error: str = ""         # 工具注册失败的原因（面板显示）
        self._qq_umo_seen: str = ""

        # ---- 服务 ----
        self.persist = Persistence()
        self.prompts = PromptStore(self.settings.prompt_path, self.persist)
        self.prompts.on_change(self._refresh_prompt_outputs)
        self.settings.templates.update(self.prompts.templates())
        self.audit_log = AuditLog(
            self.settings.audit_path, audit.AUDIT_MAX_ENTRIES, self.persist
        )
        self.transport = Transport(self)
        self.bindings = BindingService(self)
        self.karma = KarmaService(self.settings, config, self.persist)
        self.karma.bind_table(lambda: self.bindings.table)
        self.qq_commands = QqCommands(self)
        self.dispatcher = Dispatcher(self)
        self.commands = CommandRunner(self)
        self.actions = ActionFlow(self)
        # 好感一变就推给 MC 端（本地菜单显示用）。放在 actions 之后：绑定变化也走它
        self.karma_sync = KarmaSync(self)
        self.karma.on_change = self.karma_sync.changed
        self.ws = WsServer(self)

        # ---- 启动 ----
        self._warn_startup_config()
        self._warn_legacy_action_dir()
        self._ws_task = asyncio.create_task(self.ws.start())
        self.actions.register_tools()
        self.platform = GamePlatform(self)
        self.platform.init()
        self.panel = PanelApi(self)
        self._register_panel_routes()
        logger.info("NetherLink 已加载")

    # ------------------------------------------------------------------
    # 启动诊断
    # ------------------------------------------------------------------
    def _warn_startup_config(self) -> None:
        s = self.settings
        if s.binding_group and s.binding_group not in s.group_names:
            logger.warning(
                f"NetherLink: binding_group={s.binding_group} "
                f"不在绑定群名单里（当前绑定群={sorted(s.group_names) or '空'}）——"
                f"这个群的消息插件不会处理，玩家拿到的验证码无法兑换。"
                f"进服门禁因此**不生效**（不会踢人也不会发码）。"
            )
        if (s.enable_binding and s.binding_gate_ports
                and not s.flag("enable_qq_to_mc", True)):
            logger.warning(
                "NetherLink: enable_binding 开着、binding_gate_servers 里有要踢人的服务器、"
                "但 enable_qq_to_mc 关着——"
                "强制绑定会把未绑定玩家踢出、让他去群里发验证码，"
                "而群里的码**永远不会被处理**。"
            )
        try:
            pending = binding_flow.plan_migration(
                self.bindings.table, self.karma.snapshot(),
                s.karma_min, s.karma_max,
            )
            if pending:
                logger.info(
                    f"NetherLink: 检测到 {len(pending)} 条可迁移的好感记录"
                    f"（已绑定玩家的 mc: 键）— 迁移需在管理面板手动触发"
                )
        except Exception as e:
            logger.warning(f"NetherLink: 迁移探测失败（忽略）: {e}")

    def _migrate_legacy_data(self) -> None:
        """旧目录 data/plugin_data/netherlink/ → 新目录 data/plugin_data/<插件名>/，只做一次（见 data_dir.py）。

        复制不是移动：旧目录原样留着。失败只记一行，不影响启动。
        """
        try:
            moved = data_dir.migrate_legacy_data(self.settings.karma_dir, self.settings.legacy_data_dir)
        except Exception as e:
            logger.warning(f"NetherLink: 迁移旧数据目录失败（忽略）: {e}")
            return
        if moved:
            logger.info(
                f"NetherLink: 数据目录改为 {self.settings.karma_dir}，已从旧目录 "
                f"{self.settings.legacy_data_dir} 复制：{', '.join(moved)}"
                f"（旧目录原样保留，确认无误后可以手动删掉）"
            )

    def _warn_legacy_action_dir(self) -> None:
        """旧版的动作目录（YAML）已不再读取：文件在就提示一次，不删用户的文件。

        它只可能出现在旧目录——不在迁移的五个文件之列，新目录里不会有。
        """
        try:
            legacy = self.settings.legacy_data_dir / "actions.yaml"
            if legacy.is_file():
                logger.info(
                    f"NetherLink: 动作已改为内置工具，{legacy} 不再生效，可以手动删除"
                )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 文案变动后的刷新
    # ------------------------------------------------------------------
    def _refresh_prompt_outputs(self) -> None:
        """文案变动后刷新派生处：模板表原地更新（引用不变），工具说明重装。"""
        self.settings.templates.clear()
        self.settings.templates.update(self.prompts.templates())
        try:
            self.actions.refresh_tool_texts()
        except Exception as e:
            logger.warning(f"NetherLink: 文案变更后刷新工具说明失败: {e}")

    # ------------------------------------------------------------------
    # 服务器清单 / 目标解析
    # ------------------------------------------------------------------
    def _online_servers(self) -> list:
        return [
            (sid, self.transport.server_display(sid))
            for sid, conn in sorted(self._mc_conns.items())
            if not conn.closed
        ]

    def _build_online_servers_hint(self) -> str:
        online = self._online_servers()
        if not online:
            return "当前没有 MC 服务器在线，无法执行任何服务器指令。"
        if len(online) == 1:
            sid, disp = online[0]
            return f"当前只有一台 MC 服务器在线：{disp}（上报名: {sid}）。指令将发往它。"
        listed = "、".join(f"{disp}（上报名: {sid}）" for sid, disp in online)
        return (
            f"当前有 {len(online)} 台 MC 服务器在线：{listed}。"
            "请用 server 参数指明指令发往哪一台（填上报名或显示名都可）；"
            "不填会被拒绝发送。"
        )

    def _resolve_target_server(self, name: str) -> str:
        want = str(name or "").strip()
        if not want:
            return ""
        for sid, disp in self._online_servers():
            if want == sid or want == disp:
                return sid
        return ""

    def _is_ignored_player(self, name) -> bool:
        if not name:
            return False
        return str(name) in self.settings.mc_ignored_players

    def _game_is_admin(self, mc_id: str) -> bool:
        return str(mc_id).strip().lower() in self.settings.admin_mc_lower

    # ------------------------------------------------------------------
    # 提示词拼装
    # ------------------------------------------------------------------
    def _admin_context_values(self, identity: str, is_admin: bool,
                              source: str, server_id: str = "",
                              qq_id: str = "") -> dict:
        return {
            "identity": identity,
            "is_admin": "是管理员." if is_admin else "不是管理员.",
            "server": self.transport.server_display(server_id),
            "binding": self._binding_fragment(identity, source, qq_id),
            "karma": self._karma_of(identity, source, qq_id),
        }

    def _karma_of(self, identity: str, source: str, qq_id: str = "") -> str:
        """发起者当前的好感，给身份块用（本地查表，没有往返）。

        键与扣费、`mc_karma` 用的是同一个：游戏侧发起者绑了 QQ 就落到那个 QQ 名下。
        """
        if source == "qq" and not str(qq_id or ""):
            return ""                # 连 QQ 号都没有就不知道是谁的：不编一个数
        return str(self.karma.get(self.karma.identity_key(source, identity, qq_id)))

    def _binding_fragment(self, identity: str, source: str,
                          qq_id: str = "") -> str:
        if source == "qq":
            target = str(qq_id or identity)
            if not target:
                return ""
            players = [
                str(player) for player, rec in self.bindings.table.items()
                if isinstance(rec, dict) and str(rec.get("qq") or "") == target
            ]
            if not players:
                return ""
            return "，已绑定游戏账号：%s" % "、".join(players)
        rec = self.bindings.table.get(identity)
        if isinstance(rec, dict) and str(rec.get("qq") or ""):
            qq = str(rec["qq"])
            name = str(rec.get("qq_name") or "")
            if name:
                return "，已绑定 QQ：%s（%s）" % (name, qq)
            return "，已绑定 QQ：%s" % qq
        return ""

    def _admin_context(self, identity: str, is_admin: bool, source: str,
                       server_id: str = "", qq_id: str = "") -> str:
        if source != "qq":
            pid, label = "template_netherlink_context_game", "游戏侧身份上下文"
        else:
            pid, label = "template_netherlink_context_qq", "QQ 侧身份上下文"
        return _render_template(
            self.prompts.get(pid), defaults.PROMPT_SPEC_BY_ID[pid]["default"],
            self._admin_context_values(identity, is_admin, source, server_id, qq_id),
            ("{identity}", "{is_admin}"), label,
        )

    def _build_dynamic_context(self, identity: str, is_admin: bool,
                               source: str = "qq", server_id: str = "",
                               qq_id: str = "") -> str:
        blocks = [
            self._build_online_servers_hint(),
            self._admin_context(identity, is_admin, source, server_id, qq_id),
        ]
        return "\n\n".join(b for b in blocks if b.strip())

    def _karma_rules_text(self) -> str:
        """好感度规则按当前配置渲染（每次请求现算，面板改完即生效）。"""
        return render_karma_rules(
            self.prompts.get("karma_rules"),
            self.settings.karma_min, self.settings.karma_max, self.settings.karma_initial,
        )

    async def _build_context(self, identity: str, is_admin: bool,
                             server_id: str = "", source: str = "qq",
                             qq_id: str = "") -> str:
        """整份注入文本：好感度规则 + 在线服务器 + 身份上下文。"""
        return "\n\n".join(b for b in (
            self._karma_rules_text(),
            self._build_dynamic_context(
                identity, is_admin, source, server_id, qq_id
            ),
        ) if b.strip())


    # ------------------------------------------------------------------
    # 平台标识 / 推送目标
    # ------------------------------------------------------------------
    def _inject_platform_ids(self) -> set:
        ids: set = set()
        try:
            for platform in self.context.platform_manager.platform_insts:
                meta = platform.meta()
                if getattr(meta, "name", "") == "aiocqhttp" and meta.id:
                    ids.add(str(meta.id))
        except Exception as e:
            logger.error(f"NetherLink: 解析注入平台标识失败: {e}")
        return ids

    def _is_game_event(self, event) -> bool:
        try:
            return str(event.get_platform_id() or "") == GAME_PLATFORM_ID
        except Exception:
            return False

    def _is_aiocqhttp_event(self, event) -> bool:
        try:
            from astrbot.core.platform.message_type import MessageType

            if event.get_message_type() != MessageType.GROUP_MESSAGE:
                return False
            return str(event.get_platform_id() or "") in self._inject_platform_ids()
        except Exception:
            return False

    def port_of_server(self, server_id):
        """上报名 → 它连着的端口（ws_server 握手时记在 `_port_owner`）；没连着 → None。

        进服门禁靠它把上报名换成端口：「踢出未绑定玩家的服务器」名单认的是端口 / 显示名。
        同一个上报名占着几个端口时任取一个（那是 MC 端配重了，握手那边已经报过端口占用）。
        """
        server_id = str(server_id or "")
        for port, owner in (self._port_owner or {}).items():
            if owner == server_id:
                return port
        return None

    def _list_qq_platform_ids(self) -> list:
        ids = []
        try:
            for platform in self.context.platform_manager.platform_insts:
                meta = platform.meta()
                if getattr(meta, "name", "") == "aiocqhttp" and meta.id:
                    ids.append(str(meta.id))
        except Exception as e:
            logger.error(f"NetherLink: 枚举 aiocqhttp 实例失败: {e}")
        return ids

    def _platform_name_of(self, platform_id: str) -> str:
        try:
            for platform in self.context.platform_manager.platform_insts:
                meta = platform.meta()
                if str(getattr(meta, "id", "")) == platform_id:
                    return str(getattr(meta, "name", ""))
        except Exception as e:
            logger.error(f"NetherLink: 查询平台类型失败: {e}")
        return ""

    def _qq_platform_inst_is_alive(self, platform_id: str) -> bool:
        return self._platform_name_of(platform_id) == "aiocqhttp"

    def _resolve_qq_platform_id(self) -> str:
        if self.settings.qq_platform_id:
            if self._qq_platform_inst_is_alive(self.settings.qq_platform_id):
                return self.settings.qq_platform_id
            available = self._list_qq_platform_ids()
            actual = self._platform_name_of(self.settings.qq_platform_id)
            if actual:
                logger.error(
                    f"NetherLink: qq_platform_id 填的 [{self.settings.qq_platform_id}] 是 "
                    f"[{actual}] 平台的适配器，**不是 aiocqhttp（OneBot）**。\n"
                    f"    本插件只通过 aiocqhttp 推送群消息，其他平台推不了。\n"
                    f"    可用的 aiocqhttp 机器人有：{' / '.join(available) or '（一个都没有）'}"
                )
            else:
                logger.error(
                    f"NetherLink: qq_platform_id 配置的 [{self.settings.qq_platform_id}] 不存在，"
                    f"当前可用的 aiocqhttp 机器人有：{' / '.join(available) or '（一个都没有）'}。\n"
                    f"    → 消息未推送。请到配置里改成上面之一，或留空让插件自动选择。"
                )
            return ""
        learned = self._qq_umo_seen.split(":", 1)[0] if self._qq_umo_seen else ""
        if learned:
            if self._qq_platform_inst_is_alive(learned):
                return learned
            self._qq_umo_seen = ""
        try:
            for platform in self.context.platform_manager.platform_insts:
                meta = platform.meta()
                if meta.name == "aiocqhttp" and meta.id:
                    return str(meta.id)
        except Exception as e:
            logger.error(f"NetherLink: 解析 aiocqhttp 平台标识失败: {e}")
        return ""

    async def _reply_to_group(self, group_id: str, text: str) -> None:
        platform_id = self._resolve_qq_platform_id()
        if not platform_id:
            logger.warning(
                "NetherLink: 未找到 aiocqhttp 平台实例，消息无法推送到 QQ 群"
                "（请确认 OneBot/aiocqhttp 适配器已启用）"
            )
            return
        umo = f"{platform_id}:GroupMessage:{group_id}"
        try:
            ok = await self.context.send_message(umo, MessageChain().message(text))
            if not ok:
                logger.warning(f"NetherLink: 推送到群 {group_id} 未被接受，消息已丢弃")
        except Exception as e:
            logger.error(f"NetherLink: 推送到群 {group_id} 失败: {e}")

    # ------------------------------------------------------------------
    # 游戏内回复渲染 / 发送
    # ------------------------------------------------------------------
    def _render_bot_reply(self, text: str) -> str:
        return self.settings.templates["bot_reply_game"].replace(
            "{bot}", self.settings.mc_bot_name
        ).replace("{text}", str(text).replace("§", "&"))

    async def send_game_line(self, text: str, server_id: str = "") -> None:
        await self.transport.send_to_mc(
            {"type": "bot_reply", "line": self._render_bot_reply(text)},
            server_id,
        )

    async def sync_bot_reply_to_qq(self, text: str, server_id: str = "") -> None:
        await self.transport.broadcast(
            f"[{self.transport.server_display(server_id)}] "
            f"{self.settings.mc_bot_name}: {text}"
        )
        logger.info(
            f"NetherLink: Ai 回复已同步到 {len(self.settings.group_names)} 个绑定群"
        )

    # ------------------------------------------------------------------
    # 事件处理
    # ------------------------------------------------------------------
    async def _handle_advancement(self, data: dict, server_id: str = "") -> None:
        player = str(data.get("player") or "")
        advancement = str(data.get("advancement") or "")
        if not player or not advancement:
            return
        try:
            adapter = self.platform.resolve_adapter()
            if adapter is None or adapter._plugin is None:
                logger.warning(
                    "NetherLink: 平台适配器不可用，本次成就通知跳过"
                    "（首次启用请重启一次 AstrBot）"
                )
                return
            text = (
                self.prompts.get("advancement_prompt")
                .replace("{player}", player)
                .replace("{server}", self.transport.server_display(server_id))
                .replace("{advancement}", advancement)
            )
            adapter.handle_advancement(
                player, server_id, text,
                display_name=self.transport.server_display(server_id),
            )
        except Exception as e:
            logger.error(f"NetherLink: 处理成就事件失败: {e}")

    async def _handle_bot_chat(self, data: dict, server_id: str = "") -> None:
        player = str(data.get("player", "?"))
        text = str(data.get("text", "")).strip()
        if not text:
            return
        if self.settings.flag("enable_chat", True):
            try:
                await self.transport.broadcast(
                    self.transport.fmt(
                        self.settings.templates["chat"],
                        server=self.transport.server_display(server_id),
                        bot=self.settings.mc_bot_name,
                        player=player, text=text,
                    )
                )
            except Exception as e:
                logger.error(f"NetherLink: 推送游戏内唤醒消息到群失败: {e}")
        adapter = self.platform.resolve_adapter()
        if adapter is None or adapter._plugin is None:
            logger.error(
                "NetherLink: 平台适配器不可用，游戏内对话无法进行"
                "（首次启用请重启一次 AstrBot 让框架加载平台）"
            )
            await self.transport.send_to_mc(
                {"type": "bot_reply",
                 "line": self._render_bot_reply(
                     "（我暂时没法回答，请检查机器人配置）")},
                server_id,
            )
            return
        adapter.handle_bot_chat(
            player, server_id, text,
            display_name=self.transport.server_display(server_id),
        )

    # ------------------------------------------------------------------
    # 平台适配器绑定
    # ------------------------------------------------------------------
    @filter.on_astrbot_loaded()
    async def _bind_game_platform(self) -> None:
        if self.settings.qq_platform_id:
            if self._qq_platform_inst_is_alive(self.settings.qq_platform_id):
                logger.info(
                    f"NetherLink: QQ 推送机器人 = {self.settings.qq_platform_id}"
                    f"（来自 qq_platform_id 配置）"
                )
            else:
                logger.error(
                    f"NetherLink: QQ 推送机器人配置的 "
                    f"[{self.settings.qq_platform_id}] 不存在，"
                    f"当前可用的有："
                    f"{' / '.join(self._list_qq_platform_ids()) or '（一个都没有）'}"
                    f" —— 群消息将无法推送，请到配置里改。"
                )
        else:
            logger.info(
                "NetherLink: QQ 推送机器人 = 自动"
                "（未配 qq_platform_id，用最后发言的那个机器人）"
            )
        try:
            self.platform.drop_module_for_reload()
            adapter = self.platform.resolve_adapter()
            if adapter is None:
                entry = self.platform.entry()
                if entry is not None and entry.get("enable"):
                    logger.info(
                        f"NetherLink: 平台 {GAME_PLATFORM_ID} 尚未实例化，正在补加载"
                    )
                    await self.context.platform_manager.load_platform(entry)
                    adapter = self.platform.lookup_adapter()
            if adapter is None:
                logger.error(
                    f"NetherLink: 平台 {GAME_PLATFORM_ID} 仍未能实例化——"
                    "游戏内对话会回退到内置提示。请查 AstrBot 启动日志。"
                )
                return
            if type(adapter) is not self.platform.current_adapter_class():
                logger.warning(
                    "NetherLink: 检测到陈旧的平台适配器实例（仍在运行旧代码），"
                    "正在重建它"
                )
                entry = self.platform.entry()
                if entry is not None:
                    try:
                        await self.context.platform_manager.reload(entry)
                    except Exception as e:
                        logger.error(f"NetherLink: 重建平台适配器失败: {e}")
                    adapter = self.platform.find_live_adapter()
            if adapter is None:
                logger.error("NetherLink: 平台适配器重建后仍不可用。")
                return
            adapter.bind_plugin(self)
            logger.info(
                f"NetherLink: 游戏侧平台适配器已就绪并绑定（id={GAME_PLATFORM_ID}）"
            )
            self._warn_about_display_flags()
        except Exception as e:
            logger.error(f"NetherLink: 绑定游戏侧平台适配器失败: {e}")

    @filter.on_plugin_loaded()
    async def _rebind_game_platform_after_reload(self, metadata) -> None:
        try:
            name = getattr(metadata, "name", "") or ""
            if name and name != PLUGIN_NAME:
                return
            inst = self.platform.find_live_adapter()
            if inst is None:
                return
            if type(inst) is not self.platform.current_adapter_class():
                logger.warning(
                    "NetherLink: 检测到陈旧的平台适配器实例（仍在运行旧代码），"
                    "正在重建它"
                )
                entry = self.platform.entry()
                if entry is not None:
                    try:
                        await self.context.platform_manager.reload(entry)
                    except Exception as e:
                        logger.error(f"NetherLink: 重建平台适配器失败: {e}")
                    inst = self.platform.find_live_adapter()
            if inst is None:
                return
            inst.bind_plugin(self)
            logger.info(
                "NetherLink: 重载后已把游戏侧平台适配器重新绑定到新插件实例"
            )
        except Exception as e:
            logger.error(f"NetherLink: 重载后重绑平台适配器失败: {e}")

    def _warn_about_display_flags(self) -> None:
        try:
            ps = self.context.get_config().get("provider_settings") or {}
        except Exception:
            return
        want = [
            ("show_tool_use_status", "显示工具调用状态"),
            ("show_tool_call_result", "显示工具返回结果"),
            ("display_reasoning_text", "显示思考过程"),
        ]
        off = [label for key, label in want if not ps.get(key)]
        if off:
            logger.info(
                "NetherLink: 以下 AstrBot 开关当前是关的，游戏内看不到 AI 的"
                f"工具调用/思考：{chr(12289).join(off)}。"
                "要看到请在 WebUI 的提供商设置里打开对应项。"
            )

    # ------------------------------------------------------------------
    # 注入钩子 / QQ 回复转发
    # ------------------------------------------------------------------
    @filter.on_llm_request()
    async def inject_qq_identity(self, event, req) -> None:
        """把好感度规则、在线服务器与发起者身份作为**临时块**追加到用户消息。

        🔴 不碰 `req.system_prompt`：它是提示缓存的前缀，逐请求改写会让缓存每次落空。
        人格由 AstrBot 按会话自己应用，插件不再重复注入。
        """
        try:
            game = self._is_game_event(event)
            # 绑定本次请求实际使用的对话，避免确认时读到群里新切换的对话。
            cid = getattr(getattr(req, "conversation", None), "cid", "") or ""
            event.set_extra("netherlink_cid", cid)
            if game:
                # 身份先记到事件上，与这次请求要不要注入无关：工具靠它认出「游戏侧发起」。
                # 放在「已注入就返回」后面的话，同一请求第二次进钩子的那个事件就会被当成 QQ 侧
                player, server_id = self._note_game_initiator(event)
            if _has_injected_context(req):
                return
            if game:
                text = await self._build_context(
                    player, self._game_is_admin(player), server_id, "game"
                )
                who = (f"发起者 {player}，"
                       f"服务器 {self.transport.server_display(server_id)}")
            else:
                if not self._is_aiocqhttp_event(event):
                    return
                identity = str(event.get_sender_name() or event.get_sender_id() or "?")
                is_admin = self._qq_is_admin(event)
                text = await self._build_context(
                    identity, is_admin, "", "qq",
                    qq_id=str(event.get_sender_id() or ""),
                )
                who = f"发起者 {identity}，{'是' if is_admin else '不是'}管理员"
            notices = self.actions.pending_notices(cid) if cid else {}
            if notices:
                text += "\n\n" + "\n".join(notices.values())
            if not _append_ephemeral_user_context(req, text):
                return
            if notices:
                event.set_extra("netherlink_notice_tokens", list(notices))
            # 每次请求都走这里，info 会刷屏；真要排查时打开 debug
            logger.debug(f"NetherLink: 已注入对话上下文 —— {who}")
        except Exception as e:
            logger.error(f"NetherLink: 注入对话上下文失败: {e}")


    @filter.on_llm_response()
    async def acknowledge_action_notices(self, event, resp) -> None:
        # 其他插件可能在请求阶段停止事件，等到模型确实返回后再消费通知。
        tokens = event.get_extra("netherlink_notice_tokens")
        if tokens and getattr(resp, "role", None) == "assistant":
            self.actions.acknowledge_notices(event.get_extra("netherlink_cid"), tokens)
            event.set_extra("netherlink_notice_tokens", None)

    @filter.on_decorating_result()
    async def forward_qq_reply_to_mc(self, event) -> None:
        try:
            if not self._is_aiocqhttp_event(event):
                return
            if event.get_platform_id() == GAME_PLATFORM_ID:
                return
            if not self.settings.flag("sync_bot_msgs", True):
                return
            if not self.settings.flag("enable_qq_to_mc", True):
                return
            group_id = str(event.get_group_id() or "")
            if group_id not in self.settings.group_names:
                return
            if getattr(event, "_netherlink_forwarded", False):
                return
            result = event.get_result()
            chain = getattr(result, "chain", None)
            if not chain:
                return
            text = _mc_chain_to_plain(chain)
            if not text:
                return
            group_name = self.settings.group_names.get(group_id, group_id)
            line = (
                self.settings.templates["qq_to_mc"]
                .replace("{group}", group_name)
                .replace("{sender}", self.settings.mc_bot_name)
                .replace("{text}", text.replace("§", "&"))
            )
            try:
                event._netherlink_forwarded = True
            except Exception:
                pass
            await self.transport.broadcast_to_mc({"type": "chat", "line": line})
        except Exception as e:
            logger.error(f"NetherLink: QQ 侧 AI 回复转发进游戏失败: {e}")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event):
        try:
            if event.get_platform_id() == GAME_PLATFORM_ID:
                event.is_at_or_wake_command = True
                return
            group_id = str(event.get_group_id() or "")
            if group_id not in self.settings.group_names:
                return
            self._qq_umo_seen = event.unified_msg_origin
            if not self.settings.flag("enable_qq_to_mc", True):
                return
            self_id = (
                str(event.get_self_id() or "")
                if hasattr(event, "get_self_id") else ""
            )
            if self_id and str(event.get_sender_id() or "") == self_id:
                if not self.settings.flag("sync_bot_msgs", True):
                    return
            text = (event.message_str or "").strip()
            if not text:
                text = _mc_chain_to_plain(getattr(event, "message_obj", None))
                if not text:
                    return
            # AstrBot 已在唤醒检查阶段去掉前缀并置 is_at_or_wake_command；只挡被唤醒的指令，
            # 没唤醒的同名消息是普通聊天
            if qq_commands.is_command(text, getattr(event, "is_at_or_wake_command", False)):
                return          # 本插件的指令是问机器人的，不转进游戏聊天
            if self.settings.enable_binding and await self.bindings.try_bind_with_code(
                event, group_id, text
            ):
                return
            group_name = self.settings.group_names.get(group_id, group_id)
            clean_text = text.replace("§", "&")
            line = (
                self.settings.templates["qq_to_mc"]
                .replace("{group}", group_name)
                .replace("{sender}", str(event.get_sender_name() or "?"))
                .replace("{text}", clean_text)
            )
            await self.transport.broadcast_to_mc({"type": "chat", "line": line})
        except Exception as e:
            logger.error(f"NetherLink: QQ->MC 转发失败: {e}")

    # ------------------------------------------------------------------
    # QQ 端指令（只读、不扣好感、不触发 AI、不进游戏聊天）
    # 逻辑与文案在 qq_commands.py；处理器必须是插件类上的方法，AstrBot 只认这里的
    # ------------------------------------------------------------------
    @filter.command("查询好感")
    async def cmd_query_karma(self, event):
        """/查询好感：你自己的好感值"""
        async for ret in self._qq_command(
                event, lambda: self.qq_commands.karma_text(event)):
            yield ret

    @filter.command("查询服务器")
    async def cmd_query_servers(self, event):
        """/查询服务器：在线的服务器和在线人数"""
        async for ret in self._qq_command(event, self.qq_commands.servers_text):
            yield ret

    async def _qq_command(self, event, make_text):
        """把一段话当作指令的回复发出去：只留在 QQ，发完就停，不交给 AI。"""
        try:
            # 游戏里没有「自己的 QQ 好感」可查；好感与在线人数都在本地菜单里
            text = (qq_commands.GAME_HINT if self._is_game_event(event)
                    else await make_text())
        except Exception as e:
            logger.error(f"NetherLink: QQ 指令执行失败: {e}")
            text = qq_commands.ERROR
        try:
            # 与 forward_qq_reply_to_mc 约定的标记：这条回复不转进游戏聊天
            event._netherlink_forwarded = True
        except Exception:
            pass
        yield event.plain_result(text)
        # 必须停：AstrBot 在处理器跑完后会清掉结果、再照常调 AI（见其 star_request 与
        # ProcessStage）；停了之后结果保留、只发这一条，后面的处理器与 AI 都不再跑
        event.stop_event()

    def _is_qq_event(self, event) -> bool:
        """是不是 QQ（aiocqhttp）来的消息，群聊或私聊都算。拿不准（读不到平台列表）时当作是。"""
        try:
            ids = self._inject_platform_ids()
            return not ids or str(event.get_platform_id() or "") in ids
        except Exception:
            return True

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _note_game_initiator(self, event) -> tuple:
        """把游戏侧发起者记到事件上，返回 `(玩家, 服务器)`。工具据此认出「游戏侧发起」。"""
        direct = event.get_extra("netherlink_direct_initiator") or {}
        player = str(
            direct.get("player")
            or event.get_sender_name()
            or event.get_sender_id()
            or "?"
        )
        server_id = str(
            direct.get("server_id") or event.get_session_id() or ""
        )
        event.set_extra(
            "netherlink_ctx",
            {"source": "game", "player": player, "server_id": server_id},
        )
        return player, server_id

    @staticmethod
    def _game_identity_from(event):
        try:
            extra = event.get_extra("netherlink_ctx")
        except Exception:
            return None
        if not isinstance(extra, dict) or extra.get("source") != "game":
            return None
        player = str(extra.get("player") or "")
        server_id = str(extra.get("server_id") or "")
        if not player:
            return None
        return {"player": player, "server_id": server_id}

    def _qq_is_admin(self, event) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        try:
            return str(event.get_sender_id() or "") in self.settings.admin_qq
        except Exception:
            return False

    @staticmethod
    def _command_payload(item, server_id, connected, ok, output, message) -> dict:
        return {
            "name": item["name"],
            "cmd": item["cmd"],
            "server": item["server"],
            "server_id": server_id,
            "connected": connected,
            "ok": ok,
            "output": output,
            "message": message,
        }

    # ------------------------------------------------------------------
    # 面板路由
    # ------------------------------------------------------------------
    def _register_panel_routes(self) -> None:
        if self.context is None:
            return
        if not PANEL_AVAILABLE:
            logger.warning(
                "NetherLink: 当前 AstrBot 没有 astrbot.api.web"
                "（Plugin Pages 需要较新版本），管理面板不可用；"
                "插件其余功能不受影响。"
            )
            return
        routes = (
            ("servers", self.panel.api_servers, ["GET"], "在线服务器列表"),
            ("karma", self.panel.api_karma, ["GET"], "好感度记录"),
            ("bindings", self.panel.api_bindings, ["GET"], "QQ↔游戏账号绑定表"),
            ("diagnostics", self.panel.api_diagnostics, ["GET"], "配置解析结果"),
            ("config", self.panel.api_config, ["GET"], "配置项列表"),
            ("players", self.panel.api_players, ["GET"], "在线玩家"),
            ("audit", self.panel.api_audit, ["GET"], "指令审计"),
            ("karma/set", self.panel.api_karma_set, ["POST"], "设置好感度"),
            ("karma/delete", self.panel.api_karma_delete, ["POST"], "删除好感度记录"),
            ("config/save", self.panel.api_config_save, ["POST"], "保存配置项"),
            ("bindings/rebind", self.panel.api_bindings_rebind, ["POST"], "改绑"),
            ("bindings/unbind", self.panel.api_bindings_unbind, ["POST"], "解绑"),
            ("bindings/migrate", self.panel.api_bindings_migrate, ["POST"], "迁移好感"),
            ("actions", self.panel.api_actions, ["GET"], "AI 游戏工具列表"),
            ("commands", self.panel.api_commands, ["GET"], "快捷指令"),
            ("commands/run", self.panel.api_commands_run, ["POST"], "执行快捷指令"),
            ("commands/save", self.panel.api_commands_save, ["POST"], "保存快捷指令"),
            ("prompts", self.panel.api_prompts, ["GET"], "消息模板列表"),
            ("prompts/save", self.panel.api_prompts_save, ["POST"], "保存消息模板"),
            ("prompts/reset", self.panel.api_prompts_reset, ["POST"], "恢复默认"),
            ("prompts/preview", self.panel.api_prompts_preview, ["POST"], "预览消息模板"),
        )
        registered = 0
        try:
            for route_name, handler, methods, desc in routes:
                self.context.register_web_api(
                    panel.route(route_name), handler, methods, desc
                )
                registered += 1
        except Exception as e:
            if registered:
                logger.error(
                    f"NetherLink: 注册面板路由时在第 {registered + 1} 条"
                    f"（共 {len(routes)} 条）失败——**已注册 {registered} 条**，"
                    f"面板处于半可用状态: {e}"
                )
            else:
                logger.error(f"NetherLink: 注册面板路由失败: {e}")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _write_handoff(self) -> None:
        """卸载前把在线服务器写进交接条，给下一个实例看（见 handoff.py）。

        ⚠️ 必须在 `ws.stop()` **之前**调：连接一关，`_mc_conns` 就空了。
        写不进去只记日志，不影响卸载——代价只是重载后多播一句「已连接」。
        """
        try:
            connected = sorted(
                sid for sid, conn in list(self._mc_conns.items()) if not conn.closed
            )
            if handoff.write_handoff(self.settings.handoff_path, connected):
                logger.info(
                    f"NetherLink: 已留交接条（卸载时在线：{'、'.join(connected)}）；"
                    f"它们在宽限期内重新连上时不播「已连接」"
                )
        except Exception as e:
            logger.warning(f"NetherLink: 写交接条失败（忽略）: {e}")

    async def terminate(self):
        self._terminating = True
        try:
            self.actions.unregister_tools()
        except Exception:
            pass
        self._pending_actions.clear()

        # 交接条：趁连接还在，先记下现在连着谁（见 handoff.py）。
        self._write_handoff()

        # 停 WS：先取消启动/绑定任务，再并行关连接，最后 cleanup runner。
        if self._ws_task is not None:
            self._ws_task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._ws_task), timeout=2.0
                )
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
            self._ws_task = None
        try:
            await self.ws.stop()
        except Exception as e:
            logger.warning(f"NetherLink: 停止 WS 服务端失败（忽略）: {e}")

        for sid in list(self._server_offline_tasks):
            self.dispatcher.cancel_offline_broadcast(sid)
        self._mc_conns.clear()
        self._port_owner.clear()
        self._live_ws.clear()

        for fut in self._pending_cmds.values():
            if not fut.done():
                fut.cancel()
        self._pending_cmds.clear()
        for fut in self._pending_inspects.values():
            if not fut.done():
                fut.cancel()
        self._pending_inspects.clear()
        for fut in self._pending_snapshots.values():
            if not fut.done():
                fut.cancel()
        self._pending_snapshots.clear()
        for fut in self._pending_inventories.values():
            if not fut.done():
                fut.cancel()
        self._pending_inventories.clear()

        try:
            await self.audit_log.flush()
        except Exception as e:
            logger.error(f"NetherLink: 刷写审计日志失败: {e}")
        try:
            await self.persist.flush()
        except Exception as e:
            logger.error(f"NetherLink: 退出时落盘失败: {e}")
        self.persist.close()
        logger.info("NetherLink 已卸载")
