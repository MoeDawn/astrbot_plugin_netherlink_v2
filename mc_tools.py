# -*- coding: utf-8 -*-
"""AI 游戏工具：参数表、参数校验、steps、确认卡、指令。

7 个工具在这里**声明**：名字、参数表（JSON Schema）、哪几条说明取自文案页。

    mc_trade     给物品 / 交换 / 修改玩家身上的物品
    mc_gift      收礼（accept）或婉拒（reject）
    mc_effect    药水效果
    mc_teleport  地点传送：坐标 / 最近的结构 / 最近的群系
    mc_inspect   查背包（只读）
    mc_command   其余指令（AI 报 cost）
    mc_karma     查询 / 增减好感

工具**怎么被调用**（校验 → 定价 → 发卡 → 结算）在 `action_flow.py`；钱怎么算在
`pricing.py`。除了 `FunctionTool` 基类，本模块不依赖 AstrBot 的运行期对象。

## 安全边界（🔴 改动前必读）

参数值会被拼进**以控制台身份执行**的命令。每种参数有自己的白名单，字符集按 MC 命令
解析器的未加引号字符集来定 —— 拼出来的命令永远不需要加引号，也就不存在「引号里
逃逸」这条路。校验是 fail-closed：不认识的值一律抛 `ToolParamError`，消息直接回给
AI 让它改参数，绝不「尽量拼一个」。
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from astrbot.api import FunctionTool

# ⚠️ 双路导入（与 main.py 同一写法）：AstrBot 把插件当包时 `from . import x` 成立；
# 当顶层模块加载时只有 `import x` 能用。
try:
    from . import item_components as IC
    from . import pricing
except ImportError:  # 插件以顶层模块方式加载时
    import item_components as IC
    import pricing


class ToolParamError(ValueError):
    """参数有问题。**调用方把 str(e) 原样回给 AI**，让它改参数重试。"""


# ---------------------------------------------------------------------------
# 归一函数：每种参数一个白名单
# ---------------------------------------------------------------------------

# 按 MC 命令解析器的未加引号字符集：字母数字与 `_ . + -`；长度上限同玩家名（16）。
_RE_PLAYER = re.compile(r"^[A-Za-z0-9_.+-]{1,16}$")
# 坐标：绝对数（可负、可小数）、相对 `~`、局部 `^`。分号、空格、换行、`@`、`$` 全挡在外面。
_RE_COORD = re.compile(r"^(?:[~^]-?\d{0,10}(?:\.\d{1,6})?|-?\d{1,10}(?:\.\d{1,6})?)$")
_RE_NS = re.compile(r"^[a-z0-9_.-]+$")
_RE_PATH = re.compile(r"^[a-z0-9/._-]+$")


def normalize_player(value) -> str:
    s = str(value if value is not None else "").strip()
    if not _RE_PLAYER.match(s):
        raise ToolParamError(
            "玩家名 %r 非法：只允许 1-16 个字母/数字/下划线/点/加号/减号" % s)
    return s


def normalize_coord(value, axis: str = "") -> str:
    s = str(value if value is not None else "").strip()
    if not _RE_COORD.match(s):
        raise ToolParamError(
            "坐标%s %r 非法：只允许数字（可带小数与负号），或 `~` / `^` 开头的相对坐标"
            % (axis, s))
    return s


def normalize_item_id(value) -> str:
    """`name` 或 `ns:name` → 带命名空间的小写 ID。"""
    s = str(value or "").strip().lower()
    if not s:
        raise ToolParamError("物品 ID 不能为空")
    return normalize_identifier(s)


def normalize_identifier(value, allow_tag: bool = False) -> str:
    """维度 / 效果 / 结构 / 群系的 ID：`ns:path` 或 `path`（补 minecraft:）。

    `allow_tag` 给结构用：`#minecraft:village` 这种标签。
    """
    raw = str(value if value is not None else "").strip()
    s = raw.lower()
    tag = False
    if s.startswith("#"):
        if not allow_tag:
            raise ToolParamError("ID %r 不能以 # 开头" % raw)
        tag, s = True, s[1:]
    if not s:
        raise ToolParamError("ID 不能为空")
    if s.count(":") > 1:
        raise ToolParamError("ID %r 非法：冒号只允许一个" % raw)
    ns, path = s.split(":", 1) if ":" in s else ("minecraft", s)
    if not _RE_NS.match(ns) or not _RE_PATH.match(path):
        raise ToolParamError(
            "ID %r 非法（只允许小写字母/数字/下划线/点/斜杠/减号）" % raw)
    return ("#" if tag else "") + ns + ":" + path


def normalize_int(value, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    """整数并夹范围。**不做「尽量转」**：`"3.7"` / `"abc"` 一律拒绝。"""
    if isinstance(value, bool) or value is None:
        raise ToolParamError("需要一个整数，实际是 %r" % (value,))
    if isinstance(value, int):
        n = value
    elif isinstance(value, str) and re.match(r"^-?\d+$", value.strip()):
        n = int(value.strip())
    else:
        raise ToolParamError("需要一个整数，实际是 %r" % (value,))
    if lo is not None and n < lo:
        raise ToolParamError("数值 %d 小于下限 %d" % (n, lo))
    if hi is not None and n > hi:
        raise ToolParamError("数值 %d 大于上限 %d" % (n, hi))
    return n


def normalize_duration(value, lo: Optional[int] = None, hi: Optional[int] = None):
    """时长：正整数秒，或字面量 `infinite`（永久）。两种语义，不能折叠成一个数。"""
    if isinstance(value, bool) or value is None:
        raise ToolParamError("需要秒数或 infinite，实际是 %r" % (value,))
    if isinstance(value, str) and value.strip().lower() == "infinite":
        return "infinite"
    return normalize_int(value, lo, hi)


# ---------------------------------------------------------------------------
# 槽位与效果名
# ---------------------------------------------------------------------------

# 允许寻址的槽位。**故意不含 `contents` 这类范围槽**（多格，语义不清）。
_SLOTS = frozenset(
    ["weapon.mainhand", "weapon.offhand", "armor.head", "armor.chest",
     "armor.legs", "armor.feet"]
    + ["hotbar.%d" % i for i in range(9)]
    + ["inventory.%d" % i for i in range(9, 36)]
)

# 原版效果 ID → 中文名（只影响显示）。认不出的（模组效果）原样显示 ID。
_EFFECT_NAMES = {
    "speed": "速度", "slowness": "缓慢", "haste": "急迫",
    "mining_fatigue": "挖掘疲劳", "strength": "力量",
    "instant_health": "瞬间治疗", "instant_damage": "瞬间伤害",
    "jump_boost": "跳跃提升", "nausea": "反胃", "regeneration": "生命恢复",
    "resistance": "抗性提升", "fire_resistance": "抗火",
    "water_breathing": "水下呼吸", "invisibility": "隐身",
    "blindness": "失明", "night_vision": "夜视", "hunger": "饥饿",
    "weakness": "虚弱", "poison": "中毒", "wither": "凋零",
    "health_boost": "生命提升", "absorption": "伤害吸收",
    "saturation": "饱和", "glowing": "发光", "levitation": "飘浮",
    "luck": "幸运", "unluck": "霉运", "slow_falling": "缓降",
    "conduit_power": "潮涌能量", "dolphins_grace": "海豚的恩惠",
    "bad_omen": "不祥之兆", "hero_of_the_village": "村庄英雄",
    "darkness": "黑暗", "trial_omen": "试炼之兆", "raid_omen": "袭击之兆",
    "wind_charged": "蓄风", "weaving": "织网", "oozing": "渗浆",
    "infested": "寄生", "breath_of_the_nautilus": "鹦鹉螺之息",
}

# 常见结构 / 群系 / 维度在卡片上的中文名（认不出的显示 ID）。
_PLACE_NAMES = {
    "village": "村庄", "stronghold": "要塞", "ancient_city": "远古城市",
    "trial_chambers": "试炼密室", "mansion": "林地府邸", "monument": "海底神殿",
    "pillager_outpost": "掠夺者前哨站", "shipwreck": "沉船",
    "ruined_portal": "废弃传送门", "desert_pyramid": "沙漠神殿",
    "igloo": "雪屋", "swamp_hut": "女巫小屋", "mineshaft": "废弃矿井",
    "fortress": "下界要塞", "bastion_remnant": "堡垒遗迹", "end_city": "末地城",
    "cherry_grove": "樱花林", "mushroom_fields": "蘑菇岛", "jungle": "丛林",
    "badlands": "恶地", "flower_forest": "花森林", "ice_spikes": "冰刺之地",
    "deep_dark": "深暗之域", "lush_caves": "繁茂洞穴", "pale_garden": "苍白花园",
}
_DIMENSION_NAMES = {
    "overworld": "主世界", "the_nether": "下界", "the_end": "末地",
}


def effect_display_name(effect_id) -> str:
    key = str(effect_id or "").rsplit(":", 1)[-1]
    return _EFFECT_NAMES.get(key, str(effect_id))


def _place_name(identifier: str) -> str:
    """`#minecraft:village` → 「村庄」；表里没有的去掉命名空间原样显示。"""
    key = str(identifier or "").lstrip("#").rsplit(":", 1)[-1]
    return _PLACE_NAMES.get(key, key)


# ---------------------------------------------------------------------------
# 组件注册表
# ---------------------------------------------------------------------------

_REGISTRY = None


def component_registry():
    """惰性加载随插件分发的组件注册表。加载失败抛 ToolParamError。"""
    global _REGISTRY
    if _REGISTRY is None:
        # 🔴 路径必须基于 __file__：相对路径取决于 cwd，AstrBot 的 cwd 不是插件目录。
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "item_components.yaml")
        try:
            _REGISTRY = IC.load_registry(path)
        except Exception as e:
            raise ToolParamError("组件注册表不可用：%s" % e)
    return _REGISTRY


def _validate_components_ir(value) -> dict:
    try:
        return IC.validate_components(component_registry(), value, scope="pending")
    except IC.ComponentError as e:
        raise ToolParamError(str(e))


def _render_components(ir, scope: str) -> str:
    try:
        return IC.render_components(component_registry(), ir, scope=scope)
    except IC.ComponentError as e:
        raise ToolParamError(str(e))


# ---------------------------------------------------------------------------
# 参数表
# ---------------------------------------------------------------------------

_ID_PATTERN = "^(?:[A-Za-z0-9_.-]+:)?[A-Za-z0-9_./-]+$"
_COUNT = {"type": "integer", "minimum": 1, "maximum": 6400}
_NAME = {"type": "string", "minLength": 1, "maxLength": 24}
_SLOT = {"type": "string", "enum": sorted(_SLOTS)}

SERVER_DESC_ID = "server_param_desc"
INSPECT_DEFAULT_LIMIT = 50    # 整个背包 42 格一次列完
INSPECT_MAX_LIMIT = 200

_COMMON_EFFECTS = (
    "speed 速度, haste 急迫, strength 力量, jump_boost 跳跃提升, "
    "regeneration 生命恢复, resistance 抗性提升, fire_resistance 抗火, "
    "water_breathing 水下呼吸, invisibility 隐身, night_vision 夜视, "
    "health_boost 生命提升, absorption 伤害吸收, saturation 饱和, "
    "slow_falling 缓降, dolphins_grace 海豚的恩惠, conduit_power 潮涌能量, "
    "luck 幸运, glowing 发光, hero_of_the_village 村庄英雄, "
    "instant_health 瞬间治疗, breath_of_the_nautilus 鹦鹉螺之息, "
    "slowness 缓慢, mining_fatigue 挖掘疲劳, weakness 虚弱, poison 中毒, "
    "wither 凋零, blindness 失明, nausea 反胃, hunger 饥饿, "
    "levitation 飘浮, darkness 黑暗, unluck 霉运, instant_damage 瞬间伤害, "
    "bad_omen 不祥之兆, trial_omen 试炼之兆, raid_omen 袭击之兆, "
    "weaving 织网, oozing 渗浆, wind_charged 蓄风, infested 寄生"
)


def _components_schema() -> dict:
    return IC.json_schema(component_registry())


def _object(properties: dict, required=()) -> dict:
    out = {"type": "object", "properties": properties}
    if required:
        out["required"] = list(required)
    return out


def _entries(properties: dict, required=()) -> dict:
    return {"type": "array", "minItems": 1,
            "items": dict(_object(properties, required), additionalProperties=False)}


def _take_schema() -> dict:
    return _entries({"slot": copy.deepcopy(_SLOT), "count": dict(_COUNT),
                     "display_name": dict(_NAME)}, ("slot",))


def _give_schema() -> dict:
    return _entries({
        "id": {"type": "string", "pattern": _ID_PATTERN},
        "count": dict(_COUNT),
        "display_name": dict(_NAME),
        "components": _components_schema(),
    }, ("id", "display_name"))


def _modify_schema() -> dict:
    return _entries({
        "slot": copy.deepcopy(_SLOT),
        "display_name": {"type": "string", "maxLength": 24},
        "components": _components_schema(),
    }, ("slot", "components"))


def _player_param() -> dict:
    return {"type": "string", "description": "要操作的玩家游戏 ID"}


def _server_param() -> dict:
    return {"type": "string"}


def _coord_param(axis: str) -> dict:
    # pattern 与 normalize_coord 用同一条正则（ECMA 语法，没有环视）：强制 schema 的
    # 模型服务在调用侧就挡掉乱写的坐标，模型也从参数表里看得到允许的写法。
    return {"type": "string", "pattern": _RE_COORD.pattern,
            "description": "%s 坐标，如 100；~5 表示玩家当前位置加 5" % axis}


@dataclass(frozen=True)
class ToolSpec:
    """一个工具的声明：参数表是 JSON Schema，说明文字能从文案页取的都记 id。"""
    name: str
    label: str            # 给人看的名字（面板、通知）
    desc_id: str          # 文案页：工具描述
    params: dict          # JSON Schema
    param_desc_ids: dict  # 参数名 → 文案页条目 id；没登记的参数用 params 里的固定说明
    priced: bool          # 受 enable_actions 控制的定价工具
    pricing: str          # 面板：一句「怎么收费」
    confirm: str          # 面板：一句「有没有确认卡」


_SPECS = None


def tool_specs() -> tuple:
    """7 个工具的声明表（参数表里要嵌组件 schema，所以惰性构建一次）。"""
    global _SPECS
    if _SPECS is None:
        gift = pricing.GIFT_KARMA
        _SPECS = (
            ToolSpec(
                "mc_trade", "交易", "mc_trade_tool_desc",
                _object({
                    "player": _player_param(),
                    "server": _server_param(),
                    "take": dict(_take_schema(), description=(
                        "玩家要交出的材料，数组。每项：slot（先用 mc_inspect 查到，不要猜）、"
                        "count（默认 1）、display_name（中文名，可省）。材料按价目表折抵这一单的花费")),
                    "give": dict(_give_schema(), description=(
                        "要新给玩家的物品，数组。每项：id（如 minecraft:diamond_sword）、"
                        "count（默认 1）、display_name（给玩家看的中文名，必填）、components（可选，对象）")),
                    "modify": dict(_modify_schema(), description=(
                        "要原地修改的玩家身上的槽位，数组，数量一律 1。每项：slot、"
                        "display_name（可省）、components（必填，对象；没写的组件保持原样，"
                        "enchantments 是整套替换，要保留的附魔一起写）。先用 mc_inspect 查清原物品")),
                }, ("player",)),
                {"server": SERVER_DESC_ID}, True,
                "按价目表：给出的东西减去收下的材料，最低 0", "有"),
            ToolSpec(
                "mc_gift", "送礼", "mc_gift_tool_desc",
                _object({
                    "player": _player_param(),
                    "server": _server_param(),
                    "decision": {"type": "string", "enum": ["accept", "reject"],
                                 "description": "礼物填 accept，垃圾填 reject（判断标准见工具说明）"},
                    "items": dict(_entries({
                        "slot": copy.deepcopy(_SLOT),
                        "count": dict(_COUNT),
                        "display_name": dict(_NAME),
                    }, ("display_name",)), description=(
                        "玩家送的东西，数组。每项：display_name（中文名，必填）、"
                        "count（默认 1）；accept 时还要填 slot（先用 mc_inspect 查到）")),
                }, ("player", "decision", "items")),
                {"server": SERVER_DESC_ID}, True,
                "收下礼物后玩家好感 +%d；拒收不花不扣" % gift,
                "收下时有"),
            ToolSpec(
                "mc_effect", "药水效果", "mc_effect_tool_desc",
                _object({
                    "player": _player_param(),
                    "server": _server_param(),
                    "effect": {"type": "string",
                               "description": "效果 ID，可省略 minecraft: 前缀。常用：" + _COMMON_EFFECTS},
                    "level": {"type": "integer", "minimum": 1, "maximum": 256,
                              "description": "等级，玩家说几级就填几；默认 1"},
                    "seconds": dict({"type": ["integer", "string"], "minimum": 1,
                                     "maximum": 1000000,
                                     "description": (
                                         "持续秒数，默认 600（10 分钟）；永久填 infinite。"
                                         "instant_health / instant_damage 填的是刻（20 刻 = 1 秒）")}),
                }, ("player", "effect")),
                {"server": SERVER_DESC_ID}, True,
                "按效果、等级、时长", "有"),
            ToolSpec(
                "mc_teleport", "传送", "mc_teleport_tool_desc",
                _object({
                    "player": _player_param(),
                    "server": _server_param(),
                    "x": _coord_param("X"),
                    "y": _coord_param("Y"),
                    "z": _coord_param("Z"),
                    "structure": {"type": "string"},
                    "biome": {"type": "string",
                              "description": "最近的生物群系，填 ID，如 minecraft:cherry_grove"},
                    "dimension": {"type": "string",
                                  "description": (
                                      "跨维度传送时填目标维度，如 minecraft:the_nether；"
                                      "只跟坐标一起用")},
                }, ("player",)),
                {"server": SERVER_DESC_ID, "structure": "mc_teleport_place_desc"}, True,
                "每 %d 格 %d 好感，至少 1；跨维度 +%d" % (
                    pricing.TELEPORT_BLOCKS_PER_PRICE, 1, pricing.CROSS_DIM_PRICE),
                "有"),
            ToolSpec(
                "mc_inspect", "查背包", "mc_inspect_tool_desc",
                _object({
                    "player": {"type": "string", "description": "要查谁的游戏 ID"},
                    "server": _server_param(),
                    "slot": {"type": "string", "description": (
                        "只看某个槽位，如 weapon.mainhand / armor.head / hotbar.3 / inventory.13；"
                        "写 inventory = 整个主背包。留空 = 扫全身与背包")},
                    "match": {"type": "string", "description": (
                        "物品 ID 或英文名字的片段，如 sword / diamond / nether_star。"
                        "留空 = 不限名字")},
                    "limit": {"type": "integer", "minimum": 1, "maximum": INSPECT_MAX_LIMIT,
                              "description": "最多返回几件，默认 %d（整个背包一次列完）"
                                             % INSPECT_DEFAULT_LIMIT},
                }, ("player",)),
                {"server": SERVER_DESC_ID}, False, "免费", "无"),
            ToolSpec(
                "mc_command", "执行指令", "mc_command_tool_desc",
                _object({
                    "cmd": {"type": "string"},
                    "cost": {"type": "integer"},
                    "server": _server_param(),
                }, ("cmd", "cost")),
                {"server": SERVER_DESC_ID, "cmd": "mc_command_cmd_param_desc",
                 "cost": "mc_command_cost_param_desc"}, False,
                "AI 报 cost，受「手写指令的消耗上限」封顶", "无"),
            ToolSpec(
                "mc_karma", "好感度", "karma_tool_desc",
                _object({"delta": {"type": "integer"}}, ("delta",)),
                {"delta": "mc_karma_delta_param_desc"}, False, "不涉及", "无"),
        )
    return _SPECS


def spec_of(name: str) -> ToolSpec:
    for spec in tool_specs():
        if spec.name == name:
            return spec
    raise KeyError(name)


def tool_texts(spec: ToolSpec, get_text) -> tuple:
    """从文案页取一个工具的描述与参数说明：`(描述, {参数名: 说明})`。"""
    desc = str(get_text(spec.desc_id) or "").strip()
    param_descs = {name: str(get_text(pid) or "").strip()
                   for name, pid in spec.param_desc_ids.items()}
    return desc, param_descs


@dataclass
class McTool(FunctionTool):
    """一个声明出来的工具。

    ⚠️ 继承 `FunctionTool`（pydantic dataclass）并用 `@dataclass`：`name` /
    `description` / `parameters` 是基类的无默认字段，必须排在最前；自定义字段
    一律带默认值、排在后面。AstrBot 调工具时走 `run(event, **kwargs)`。
    """
    name: str = ""
    description: str = ""
    parameters: dict = field(default_factory=dict)
    tool: str = ""
    plugin: Any = None

    async def run(self, event, **kwargs):
        return await self.plugin.actions.run_tool(self.tool, event, kwargs)


def build_tools(plugin, include_priced: bool = True) -> list:
    """按声明表造出可直接 `add_llm_tools` 的工具对象（描述文字之后由 flow 装上）。"""
    return [McTool(name=spec.name, description=spec.label,
                   parameters=copy.deepcopy(spec.params), tool=spec.name, plugin=plugin)
            for spec in tool_specs() if include_priced or not spec.priced]


def apply_tool_texts(tool, desc: str, param_descs: dict, price_table_line: str = "") -> None:
    """把文案页的文本装到工具对象上（就地修改，已注册的工具立刻读到新文本）。"""
    tool.description = desc.replace("{price_table}", price_table_line)
    props = (getattr(tool, "parameters", None) or {}).get("properties") or {}
    for pname, text in param_descs.items():
        if text and pname in props and isinstance(props[pname], dict):
            props[pname]["description"] = text


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------

def _check_keys(raw, tool: str, allowed) -> dict:
    if not isinstance(raw, dict):
        raise ToolParamError("参数必须是一个对象，实际是 %s" % type(raw).__name__)
    bad = [k for k in raw if k not in allowed]
    if bad:
        raise ToolParamError(
            "%s 不认识这些参数：%s（可用：%s）"
            % (tool, ", ".join(sorted(bad)), ", ".join(sorted(allowed))))
    return raw


def _player(raw) -> str:
    if raw.get("player") in (None, ""):
        raise ToolParamError("缺少必填参数 player")
    return normalize_player(raw["player"])


def _server(raw) -> str:
    return str(raw.get("server") or "").strip()


def _display_name(raw, at: str, required: bool = True) -> str:
    value = raw.get("display_name")
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ToolParamError("%s 缺少 display_name（给玩家看的中文名）" % at)
        return ""
    if not isinstance(value, str):
        raise ToolParamError("%s 的 display_name 必须是字符串" % at)
    name = value.strip()
    if len(name) > 24:
        raise ToolParamError("%s 的 display_name 太长（最多 24 字）" % at)
    return name


def _slot(raw, at: str) -> str:
    slot = str(raw.get("slot") or "").strip()
    if slot not in _SLOTS:
        raise ToolParamError(
            "%s 的 slot %r 不认识。可用：%s" % (at, slot, "、".join(sorted(_SLOTS))))
    return slot


def _targets(value, where: str) -> list:
    """take / modify 的条目：`{slot, count, name, components}`。"""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ToolParamError("%s 必须是数组" % where)
    out = []
    for i, raw in enumerate(value, 1):
        at = "%s 第 %d 项" % (where, i)
        if not isinstance(raw, dict):
            raise ToolParamError(at + "必须是对象")
        bad = [k for k in raw if k not in ("slot", "count", "display_name", "components")]
        if bad:
            raise ToolParamError(at + "不认识字段 %s" % ", ".join(sorted(bad)))
        out.append({"slot": _slot(raw, at), "count": normalize_int(raw.get("count", 1), 1, 6400),
                    "name": _display_name(raw, at, required=False),
                    "components": raw.get("components")})
    return out


def _items(value, where: str) -> list:
    """give 的条目：`{id, count, name, components_ir?}`。"""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ToolParamError("%s 必须是数组" % where)
    out = []
    for i, raw in enumerate(value, 1):
        at = "%s 第 %d 项" % (where, i)
        if not isinstance(raw, dict):
            raise ToolParamError(at + "必须是对象")
        bad = [k for k in raw if k not in ("id", "count", "display_name", "components")]
        if bad:
            raise ToolParamError(at + "不认识字段 %s" % ", ".join(sorted(bad)))
        entry = {"id": normalize_item_id(raw.get("id")),
                 "count": normalize_int(raw.get("count", 1), 1, 6400),
                 "name": _display_name(raw, at)}
        # 空对象 / 非对象 / 不认识的组件都要在发卡前报出来，不能因为 falsy 就静默丢弃。
        if raw.get("components") is not None:
            entry["components_ir"] = _validate_components_ir(raw["components"])
        out.append(entry)
    return out


def _no_duplicate_slots(entries, label: str) -> None:
    slots = [e["slot"] for e in entries]
    dup = sorted({s for s in slots if slots.count(s) > 1})
    if dup:
        raise ToolParamError(
            "%s 里槽位重复：%s。同一格只能出现一次，数量合并到 count" % (label, "、".join(dup)))


def validate_trade(raw) -> dict:
    _check_keys(raw, "mc_trade", ("player", "server", "take", "give", "modify"))
    player = _player(raw)          # 先查最根本的：给谁
    take = _targets(raw.get("take"), "take")
    give = _items(raw.get("give"), "give")
    modify = _targets(raw.get("modify"), "modify")
    for it in take:
        if it.pop("components") is not None:
            raise ToolParamError("take 的条目不写 components（那是玩家自己的东西，原样收下）")
    for it in modify:
        comps = it.pop("components")
        if comps is None:
            raise ToolParamError("modify 的条目必须给 components：说清要改哪几项")
        it["components_ir"] = _validate_components_ir(comps)
    if not give and not modify:
        raise ToolParamError("give 与 modify 至少填一个；只收玩家的东西请用 mc_gift")
    # 槽位冲突必须在这里拒绝：MC 预校验逐条独立看，两组同槽会都通过，
    # 执行时第一组清掉物品、第二组失败 ⇒ 交易中止但物品已扣。
    _no_duplicate_slots(take, "take")
    _no_duplicate_slots(modify, "modify")
    both = sorted({e["slot"] for e in take} & {e["slot"] for e in modify})
    if both:
        raise ToolParamError("take 与 modify 不能是同一个槽位：%s" % "、".join(both))
    slots = [e["slot"] for e in take] + [e["slot"] for e in modify]
    if "weapon.mainhand" in slots:
        hotbars = sorted({s for s in slots if s.startswith("hotbar.")})
        if hotbars:
            raise ToolParamError(
                "weapon.mainhand 与 %s 是同一格，只能选一种写法" % "、".join(hotbars))
    return {"player": player, "server": _server(raw),
            "take": take, "give": give, "modify": modify}


def validate_gift(raw) -> dict:
    _check_keys(raw, "mc_gift", ("player", "decision", "items", "server"))
    player = _player(raw)
    decision = str(raw.get("decision") or "").strip().lower()
    if decision not in ("accept", "reject"):
        raise ToolParamError("decision 只能是 accept（礼物）或 reject（垃圾）")
    value = raw.get("items")
    if not isinstance(value, list) or not value:
        raise ToolParamError("items 必须是非空数组")
    items = []
    for i, entry in enumerate(value, 1):
        at = "items 第 %d 项" % i
        if not isinstance(entry, dict):
            raise ToolParamError(at + "必须是对象")
        bad = [k for k in entry if k not in ("slot", "count", "display_name")]
        if bad:
            raise ToolParamError(at + "不认识字段 %s" % ", ".join(sorted(bad)))
        item = {"slot": "", "count": normalize_int(entry.get("count", 1), 1, 6400),
                "name": _display_name(entry, at)}
        # reject 不动游戏：slot 填了也不看
        if decision == "accept":
            item["slot"] = _slot(entry, at)
        items.append(item)
    if decision == "accept":
        _no_duplicate_slots(items, "items")
    return {"player": player, "decision": decision, "items": items,
            "server": _server(raw)}


def validate_effect(raw) -> dict:
    _check_keys(raw, "mc_effect", ("player", "effect", "level", "seconds", "server"))
    player = _player(raw)
    if not str(raw.get("effect") or "").strip():
        raise ToolParamError("缺少必填参数 effect")
    return {"player": player,
            "effect": normalize_identifier(raw["effect"]),
            "level": normalize_int(raw.get("level", 1), 1, 256),
            "seconds": normalize_duration(raw.get("seconds", 600), 1, 1000000),
            "server": _server(raw)}


def validate_teleport(raw) -> dict:
    _check_keys(raw, "mc_teleport",
                ("player", "x", "y", "z", "structure", "biome", "dimension", "server"))
    player = _player(raw)
    coords = [str(raw.get(k) or "").strip() for k in ("x", "y", "z")]
    structure = str(raw.get("structure") or "").strip()
    biome = str(raw.get("biome") or "").strip()
    dimension = str(raw.get("dimension") or "").strip()
    if sum(1 for has in (all(coords), bool(structure), bool(biome)) if has) != 1:
        raise ToolParamError(
            "地点三选一，只填一种：坐标 x、y、z（三个都要填）；或 structure；或 biome")
    out = {"player": player, "server": _server(raw)}
    if structure:
        out["locate"] = ("structure", normalize_identifier(structure, allow_tag=True))
    elif biome:
        out["locate"] = ("biome", normalize_identifier(biome))
    else:
        out["xyz"] = [normalize_coord(c, axis) for c, axis in zip(coords, "xyz")]
    if dimension:
        if "xyz" not in out:
            raise ToolParamError("dimension 只跟坐标一起用；结构只在玩家当前维度里找")
        out["dimension"] = normalize_identifier(dimension)
    return out


# ---------------------------------------------------------------------------
# steps（MC 端只认这几种原子操作，check 必须排在所有 clear 之前）
# ---------------------------------------------------------------------------

def trade_steps(values: dict) -> list:
    steps = []
    for it in values["take"]:
        steps.append({"op": "check", "slot": it["slot"], "count": it["count"], "name": it["name"]})
    for it in values["take"]:
        steps.append({"op": "clear", "slot": it["slot"], "count": it["count"], "name": it["name"]})
    for it in values["modify"]:
        it["sbt"] = _render_components(it["components_ir"], scope=it["slot"])
        step = {"op": "modify", "slot": it["slot"], "raw": it["sbt"]}
        if it["name"]:
            step["name"] = it["name"]
        steps.append(step)
    for it in values["give"]:
        step = {"op": "give", "item": it["id"], "count": it["count"], "name": it["name"]}
        if it.get("components_ir"):
            step["components"] = it["sbt"] = _render_components(
                it["components_ir"], scope=it["id"].rsplit(":", 1)[-1])
        steps.append(step)
    return steps


def gift_steps(values: dict) -> list:
    steps = []
    for it in values["items"]:
        steps.append({"op": "check", "slot": it["slot"], "count": it["count"], "name": it["name"]})
    for it in values["items"]:
        steps.append({"op": "clear", "slot": it["slot"], "count": it["count"], "name": it["name"]})
    return steps


# ---------------------------------------------------------------------------
# 确认卡（MC 端按 title / lines[{label, items|text}] / cost_value / 两个 hover 渲染）
# ---------------------------------------------------------------------------

def _cost_hover(cost: int) -> dict:
    return {"confirm_hover": ("同意,扣除 %d 好感" % cost) if cost else "同意,不消耗好感",
            "cancel_hover": "否决,无消耗"}


def _item_view(entry: dict, keys) -> dict:
    """卡片 / 播报里的一个物品条目。`sbt` 是渲染好的组件串，对外叫 `components`。"""
    out = {}
    for k in keys:
        if k == "sbt":
            if entry.get("sbt"):
                out["components"] = entry["sbt"]
        elif entry.get(k):
            out[k] = entry[k]
    if entry.get("name"):
        out["name"] = entry["name"]
    return out


def trade_card(values: dict, cost: int) -> dict:
    lines = []
    if values["take"]:
        lines.append({"label": "上交", "items": [
            _item_view(it, ("slot", "count")) for it in values["take"]]})
    if values["give"]:
        lines.append({"label": "获得", "items": [
            _item_view(it, ("id", "count", "sbt")) for it in values["give"]]})
    if values["modify"]:
        lines.append({"label": "当前", "items": [
            _item_view(it, ("slot",)) for it in values["modify"]]})
        lines.append({"label": "改成", "items": [
            _item_view(it, ("slot", "sbt")) for it in values["modify"]]})
    card = {"title": "交易确认", "lines": lines}
    if cost:
        card["cost_value"] = cost
    card.update(_cost_hover(cost))
    return card


def gift_card(values: dict) -> dict:
    return {"title": "礼物", "confirm_hover": "收下,好感 +%d" % pricing.GIFT_KARMA,
            "cancel_hover": "婉拒,无消耗",
            "lines": [{"label": "收下", "items": [
                _item_view(it, ("slot", "count")) for it in values["items"]]}]}


def format_duration(seconds) -> str:
    if seconds == "infinite":
        return "永久"
    n = int(seconds)
    if n >= 3600 and n % 3600 == 0:
        return "%d 小时" % (n // 3600)
    if n >= 60 and n % 60 == 0:
        return "%d 分钟" % (n // 60)
    return "%d 秒" % n


def effect_command(values: dict) -> str:
    """`effect give <玩家> <效果> <秒> <等级-1> true`（粒子固定隐藏）。"""
    return "effect give %s %s %s %d true" % (
        values["player"], values["effect"], values["seconds"], values["level"] - 1)


def effect_card(values: dict, cost: int) -> dict:
    card = {"title": "效果确认", "lines": [
        {"label": "效果", "text": effect_display_name(values["effect"])},
        {"label": "等级", "text": str(values["level"])},
        {"label": "持续", "text": format_duration(values["seconds"])},
    ]}
    if cost:
        card["cost_value"] = cost
    card.update(_cost_hover(cost))
    return card


# ---------------------------------------------------------------------------
# 传送
# ---------------------------------------------------------------------------

# `data get entity <玩家> Pos` 的回执：`[123.5d, 64.0d, -200.3d]`
_POS_RE = re.compile(
    r"\[\s*(-?[\d.]+)\s*[dDfF]?\s*,\s*(-?[\d.]+)\s*[dDfF]?\s*,\s*(-?[\d.]+)\s*[dDfF]?\s*\]")
# `locate` 的回执：`The nearest minecraft:village_plains is at [-520, ~, 872] (1042 blocks away)`
_LOCATE_RE = re.compile(
    r"\[\s*(-?[\d.]+)\s*[dD]?\s*,\s*~\s*,\s*(-?[\d.]+)\s*[dD]?\s*\]")


def parse_position(output) -> tuple | None:
    """从 `data get entity … Pos` 的回执里取 (x, y, z)；取不到返回 None。"""
    m = _POS_RE.search(str(output or ""))
    return (float(m.group(1)), float(m.group(2)), float(m.group(3))) if m else None


def parse_locate(output) -> tuple | None:
    """从 `locate` 的回执里取目标的 (x, z)；取不到返回 None。"""
    m = _LOCATE_RE.search(str(output or ""))
    return (float(m.group(1)), float(m.group(2))) if m else None


def locate_command(values: dict) -> str:
    kind, target = values["locate"]
    return "execute as %s at @s run locate %s %s" % (values["player"], kind, target)


def position_command(player: str) -> str:
    return "data get entity %s Pos" % player


def _resolve_coord(text: str, axis: int, pos) -> float | None:
    """一个坐标分量 → 绝对值。局部坐标 `^` 解析不了；相对坐标要玩家位置。"""
    if not text.startswith(("~", "^")):
        return float(text)
    if text.startswith("^") or pos is None:
        return None
    rest = text[1:]
    return pos[axis] + (float(rest) if rest else 0.0)


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else ("%.2f" % v).rstrip("0").rstrip(".")


def teleport_plan(values: dict, pos, located=None) -> dict:
    """定下目的地、指令、卡片与花费。

    `pos` 是玩家坐标（量不到给 None）；`located` 是 `locate` 取到的 (x, z)。
    结构/群系只知道 x、z，落点由游戏取地面高度。
    """
    player = values["player"]
    cross = bool(values.get("dimension"))
    if "xyz" in values:
        target = tuple(_resolve_coord(c, i, pos) for i, c in enumerate(values["xyz"]))
        if None in target:
            raise ToolParamError("拿不到玩家坐标，相对坐标（~ ^）换算不了：请改填绝对坐标")
        where = " ".join(_num(v) for v in target)
        cmd = "tp %s %s" % (player, where)
    else:
        if located is None:
            kind, target_id = values["locate"]
            raise ToolParamError(
                "附近没有找到 %s %s（或者服务器没有回话）" % ("结构" if kind == "structure" else "群系", target_id))
        target = (located[0], pos[1] if pos else 0.0, located[1])
        where = "%s %s" % (_num(target[0]), _num(target[2]))
        cmd = ("execute positioned %s 0 %s positioned over motion_blocking_no_leaves "
               "run tp %s ~ ~ ~" % (_num(target[0]), _num(target[2]), player))
    dist = pricing.distance(pos, target) if pos else 0.0
    cost = pricing.teleport_price(dist)
    if cross:
        cost = pricing.cross_dimension_price(cost)
        cmd = "execute in %s run %s" % (values["dimension"], cmd)
    if "locate" in values:
        place = "最近的" + _place_name(values["locate"][1])
    else:
        place = "坐标"
    lines = [{"label": "目的地", "text": place}, {"label": "坐标", "text": where}]
    if pos:
        lines.append({"label": "距离", "text": "约 %d 格" % round(dist)})
    if cross:
        lines.append({"label": "维度",
                      "text": _DIMENSION_NAMES.get(values["dimension"].rsplit(":", 1)[-1],
                                                   values["dimension"])})
    card = {"title": "传送确认", "lines": lines}
    if cost:
        card["cost_value"] = cost
    card["confirm_hover"] = "同意,传送至 %s,扣除 %d 好感" % (where, cost)
    card["cancel_hover"] = "否决,无消耗"
    return {"cmd": cmd, "card": card, "cost": cost, "distance": dist,
            "where": where, "target": "%s(%s)" % (place, where)}


# ---------------------------------------------------------------------------
# 完成播报：同一段内容既给群里的纯文本，也给公屏带物品悬停的结构化部件
# ---------------------------------------------------------------------------

def trade_segments(values: dict, cost: int) -> list:
    """交易的播报内容：`[("text", 文本) | ("items", 条目)]`。

    文字段不带首尾空格，与物品之间的那个空格由 `segments_text` 统一补。
    """
    segs = []
    if values["take"]:
        segs += [("text", "交出"),
                 ("items", [_item_view(it, ("slot", "count")) for it in values["take"]])]
    if values["give"]:
        segs += [("text", ",获得" if segs else "获得"),
                 ("items", [_item_view(it, ("id", "count", "sbt")) for it in values["give"]])]
    if values["modify"]:
        segs += [("text", ",修改了" if segs else "修改了"),
                 ("items", [_item_view(it, ("slot",)) for it in values["modify"]])]
    if cost:
        segs.append(("text", ",花费 %d 好感" % cost))
    return segs


def gift_segments(values: dict) -> list:
    return [("items", [_item_view(it, ("slot", "count")) for it in values["items"]])]


_SLOT_LABELS = {
    "weapon.mainhand": "主手", "weapon.offhand": "副手", "armor.head": "头盔",
    "armor.chest": "胸甲", "armor.legs": "护腿", "armor.feet": "靴子",
}


def slot_label(slot: str) -> str:
    """槽位的中文名：没填 display_name 的条目在播报里靠它说人话。"""
    label = _SLOT_LABELS.get(slot)
    if label:
        return label
    kind, _, n = str(slot).rpartition(".")
    try:
        if kind == "hotbar":
            return "快捷栏 %d" % (int(n) + 1)
        if kind == "inventory":
            return "背包 %d" % (int(n) - 8)
    except ValueError:
        pass
    return slot


def _item_text(entry: dict) -> str:
    name = (entry.get("name") or entry.get("id")
            or (slot_label(entry["slot"]) if entry.get("slot") else "") or "?")
    out = "⌜%s⌝" % name
    # 数量总是写出来（×1 也写）：读的人不用猜「没写数量是一个还是若干」。
    # 只有「改了哪一格」这种没有数量可言的条目不带 count 键。
    if "count" in entry:
        out += " ×%d" % int(entry["count"] or 1)
    return out


def segments_text(segs: list) -> str:
    """纯文本：物品写成 `⌜名字⌝ ×数量`，几件用顿号隔开，与相邻文字之间空一格。"""
    out = ""
    for kind, payload in segs:
        if kind == "text":
            out += payload
            continue
        if out and not out.endswith(" "):
            out += " "
        out += "、".join(_item_text(it) for it in payload)
    return out.strip()


def segments_parts(segs: list) -> list:
    """MC 公屏的结构化部件：`{type: text|items}`。"""
    return [{"type": kind, ("text" if kind == "text" else "items"): payload}
            for kind, payload in segs]
