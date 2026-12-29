# -*- coding: utf-8 -*-
"""配置解析与运行期常量。

一次解析、处处复用：热路径只做属性读取，不再逐事件 `config.get(...)`。
配置解析仍然是**静默**的——填错不报错，只是安静地不生效；启动日志的四行
「已配置的…」是唯一能立刻看出解析结果的地方。

⚠️ 与 `_conf_schema.json` 的 default 必须逐项对齐；默认值集中在 `defaults.py`，
避免代码与 schema 两份副本漂移。提示词与消息模板不在配置项里，由
`prompt_store.PromptStore` 管理；模板表在插件构造时填进 `templates`。
"""

from __future__ import annotations

from pathlib import Path

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

try:
    from . import audit, bindings, data_dir, defaults, handoff
    from .nl_config import (
        _as_str_list,
        _flatten,
        _parse_csv,
        _parse_gate_servers,
        _parse_group_names,
        _parse_ws_ports,
        _read_int,
        config_get,
    )
except ImportError:  # 插件以顶层模块方式加载时
    import audit
    import bindings
    import data_dir
    import defaults
    import handoff
    from nl_config import (
        _as_str_list,
        _flatten,
        _parse_csv,
        _parse_gate_servers,
        _parse_group_names,
        _parse_ws_ports,
        _read_int,
        config_get,
    )

# 游戏内一次 LLM 对话回复的最大长度（超出截断，MC 聊天框放不下太长的文本）
MC_REPLY_MAX_LEN = 1500

# 游戏侧在 AstrBot 里的**平台标识**。
GAME_PLATFORM_ID = "netherlink_mc"

# 插件自身的名字，必须与 metadata.yaml 的 `name` 逐字一致。
# 2026-12-26 起带 _v2：这是重写后的新插件，与旧版 astrbot_plugin_netherlink 并存时靠它认自己。
PLUGIN_NAME = "astrbot_plugin_netherlink_v2"

# 兜底显示名：没在 ws_ports 里给那台配显示名时用它。
DEFAULT_SERVER_DISPLAY = "MC"

# 下线播报延迟确认（秒）——断线防抖。MC 端断开后这么久还没连回来，才往群里播下线；
# 期间连回来的，上下线都不播（MC 端的重连退避是 3 → 6 → 10 秒，之后每 10 秒一次）。
# 改这个数要同步配置页提示与文案页说明（守卫 test_docs_follow_the_offline_delay）。
SERVER_OFFLINE_CONFIRM_DELAY = 30.0

# 交接条宽限期（秒）——插件重载 / AstrBot 重启后，这段时间内连回来的服务器不播「已连接」：
# 群友没见过它断开（卸载时本来就不播「已断开」，见 Dispatcher.schedule_offline_broadcast）。
# MC 端的重连退避最长 10 秒，AstrBot 重启一般几十秒，120 秒足够宽。
# 改这个数要同步 README「服务器状态」的说明与配置页提示（守卫 test_docs_follow_the_grace）。
HANDOFF_GRACE = 120.0


class Settings:
    """把 AstrBot 配置解析成运行期属性。

    `config` 保留引用：面板与少量需要「改完立即生效」的开关仍从它读。
    其余值在构造时定型——AstrBot 保存配置后会重载插件，定型是安全的。
    """

    def __init__(self, config) -> None:
        self.config = config
        # 配置在文件里是分组的（{"connection": {...}, "qq": {...}}）。下面一律读摊平后
        # 的视图，各处照旧只认一个键；写回不走这份视图，见 nl_config.config_set。
        config = _flatten(config)

        # ---- WS 服务端 ----
        self.ws_host: str = config.get("ws_host", "0.0.0.0")
        self.ws_bindings: list = _parse_ws_ports(config.get("ws_ports", []))
        self.port_display_names: dict = dict(
            (port, label) for label, port in self.ws_bindings if label
        )
        self.auth_token: str = config.get("auth_token", "")

        # ---- QQ 侧 ----
        self.qq_platform_id: str = str(config.get("qq_platform_id") or "").strip()
        self.admin_qq: set = _parse_csv(config.get("admin_qq", []))
        self.group_names: dict = _parse_group_names(config.get("group_names") or [])
        self.mc_bot_name: str = str(
            config.get("mc_bot_name", defaults.DEFAULT_BOT_NAME) or defaults.DEFAULT_BOT_NAME
        )

        # ---- 游戏侧名单 ----
        self.mc_ignored_players: set = _parse_csv(config.get("mc_ignored_players", []))
        self.admin_mc: set = _parse_csv(config.get("admin_mc", []))
        self.admin_mc_lower: set = {k.lower() for k in self.admin_mc}
        self.ignored_lower: set = {str(k).strip().lower() for k in self.mc_ignored_players}

        # ---- 开关（启动期定型）----
        self.enable_server_status: bool = bool(config.get("enable_server_status", True))
        self.enable_cross_server: bool = bool(config.get("enable_cross_server", False))
        self.enable_actions: bool = bool(config.get("enable_actions", True))
        self.enable_binding: bool = bool(config.get("enable_binding", True))
        # 「踢出未绑定玩家的服务器」名单（2026-12-29 改版：原是「子开关 binding_join_gate + server-name
        # 名单」）：一行一个端口或显示名，解析成**端口集合**（`nl_config._parse_gate_servers`）；
        # 认不出的条目单列，启动日志与面板诊断里都看得到。留空 = 哪台都不踢（只发提示和验证码）。
        self.binding_gate_servers: list = _as_str_list(config.get("binding_gate_servers", []))
        self.binding_gate_ports: set = set()
        self.binding_gate_unknown: list = []
        self.binding_gate_ports, self.binding_gate_unknown = _parse_gate_servers(
            self.binding_gate_servers, self.ws_bindings
        )
        self.log_karma_changes: bool = bool(config.get("log_karma_changes", True))
        self.log_command_audit: bool = bool(config.get("log_command_audit", True))

        # ---- 好感度 ----
        self.karma_min: int = _read_int(config, "karma_min", -50)
        self.karma_max: int = _read_int(config, "karma_max", 200)
        if self.karma_min >= self.karma_max:
            logger.warning(
                f"NetherLink: karma_min({self.karma_min}) >= karma_max({self.karma_max})，"
                f"区间非法，已回退默认 -50~200"
            )
            self.karma_min, self.karma_max = -50, 200
        try:
            from .karma import clamp_value
        except ImportError:
            from karma import clamp_value
        try:
            self.karma_initial: int = clamp_value(
                int(config.get("karma_initial", 20)), self.karma_min, self.karma_max
            )
        except (TypeError, ValueError, OverflowError):
            self.karma_initial = clamp_value(20, self.karma_min, self.karma_max)
        try:
            self.karma_death_penalty: int = max(
                0, int(config.get("karma_death_penalty", 2))
            )
        except (TypeError, ValueError, OverflowError):
            self.karma_death_penalty = 2
        try:
            self.max_command_cost: int = max(0, int(config.get("max_command_cost", 100)))
        except (TypeError, ValueError, OverflowError):
            self.max_command_cost = 100

        # ---- 绑定 ----
        self.binding_group: str = str(config.get("binding_group") or "").strip()
        self.binding_code_length: int = _read_int(config, "binding_code_length", 6)
        self.binding_code_ttl: int = _read_int(config, "binding_code_ttl", 300)
        self.binding_exempt_players: set = _parse_csv(
            config.get("binding_exempt_players", [])
        )
        self.exempt_lower: set = {
            str(k).strip().lower() for k in self.binding_exempt_players
        }

        # ---- AI 游戏工具 ----
        try:
            ttl = float(config.get("action_confirm_ttl", 120))
        except (TypeError, ValueError):
            ttl = 120.0
        self.action_confirm_ttl: float = ttl if ttl > 0 else 120.0

        # ---- 消息模板 ----
        # 文案由 PromptStore 管理；插件构造时用它的 templates() 原地填满这张表，
        # 面板改完文案也是原地刷新——各处持有的引用不会失效。
        self.templates: dict = {}

        # ---- 数据目录 ----
        # AstrBot 的约定：持久化数据放 data/plugin_data/<插件名>/（2026-12-29 市场审核要求；v0.0.2 及之前
        # 写的是 data/plugin_data/netherlink/，还与旧版插件共用）。目录名就是插件 ID，不手写；
        # 五个文件都从这一层拼（bindings / audit / handoff 的 *_path 只拼文件名）。
        self.data_dir: Path = Path(get_astrbot_plugin_data_path())
        self.karma_dir: Path = self.data_dir / PLUGIN_NAME
        # 旧目录只用来做一次性迁移（main._migrate_legacy_data）和「旧版动作目录可删」的提示
        self.legacy_data_dir: Path = self.data_dir / data_dir.LEGACY_DIR_NAME
        self.karma_path: Path = self.karma_dir / "karma.json"
        self.prompt_path: Path = self.karma_dir / "prompts.json"
        self.bindings_path: Path = bindings.bindings_path(self.karma_dir)
        self.audit_path: Path = audit.audit_path(self.karma_dir)
        self.handoff_path: Path = handoff.handoff_path(self.karma_dir)

        # ---- 启动诊断（只报一次）----
        self._log_parsed_config()

    # ------------------------------------------------------------------
    # 动态开关（面板/配置保存后可即时生效的那几个）
    # ------------------------------------------------------------------
    def flag(self, key: str, default=True) -> bool:
        """读一个布尔配置项。热路径用；缺省值与旧实现一致。"""
        try:
            return bool(config_get(self.config, key, default))
        except Exception:
            return bool(default)

    def _log_parsed_config(self) -> None:
        """启动时打出**解析之后**的四项。"""
        servers = "、".join(
            f"{disp or DEFAULT_SERVER_DISPLAY}({port})" for disp, port in self.ws_bindings
        ) or "无"
        groups = "、".join(
            f"{name}({gid})" for gid, name in self.group_names.items()
        ) or "无"
        admins = (
            f"qq: {'、'.join(sorted(self.admin_qq)) or '无'}; "
            f"mc: {'、'.join(sorted(self.admin_mc)) or '无'}"
        )
        binding = "已开启" if self.enable_binding else "未开启"
        if self.enable_binding:
            binding += "（踢未绑定玩家的服务器: " + (
                "、".join(self.gate_server_labels()) or "不踢人"
            ) + "）"
        logger.info(
            "NetherLink: 已配置的服务器 —— %s\n"
            "NetherLink: 已绑定的群聊 —— %s\n"
            "NetherLink: 已配置的管理员 —— %s\n"
            "NetherLink: 账号绑定 —— %s",
            servers, groups, admins, binding,
        )
        if self.binding_gate_unknown:
            logger.warning(
                "NetherLink: binding_gate_servers 里有认不出的条目，已忽略: %s"
                "——一行一个，填 ws_ports 里的端口（如 9001）或显示名（如 生存服）；现在可填的有: %s",
                "、".join(self.binding_gate_unknown), servers,
            )

    def gate_server_labels(self) -> list:
        """名单里的端口 → `显示名(端口)`，按 ws_ports 里的顺序。启动日志与面板诊断共用。"""
        return [
            f"{label or DEFAULT_SERVER_DISPLAY}({port})"
            for label, port in self.ws_bindings
            if port in self.binding_gate_ports
        ]

    def binding_gate_applies(self, port) -> bool:
        """这个端口（ws_ports 里的一台）要不要踢未绑定玩家。端口未知（None / 没连上）→ 不踢。

        ⚠️ 名单认的是**端口**（或 ws_ports 里的显示名），不是上报名：调用方拿上报名反查端口
        （`main.port_of_server`）再问这里。
        """
        try:
            return int(port) in self.binding_gate_ports
        except (TypeError, ValueError):
            return False
