# -*- coding: utf-8 -*-
"""AI 游戏工具：参数表、参数校验、steps、确认卡、指令。

7 个工具在这里**声明**：名字、参数表（JSON Schema）、哪几条说明取自消息模板页。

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
_ITEM_ID = {"type": "string", "pattern": _ID_PATTERN}
# 「他拿在主手的那一组」。槽位由插件自己找（item_ops），AI 不填槽位
_FROM = {"type": "string", "enum": ["hand"],
         "description": "填 hand 表示他拿在主手的那一组（数量不填 = 整组）"}
_RE_SAY_ILLEGAL = re.compile(r"[§\x00-\x1f\x7f]")
MESSAGE_MAX = 60                   # AI 留言最长字数（公屏一行放得下）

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


def _components_schema(exclude=()) -> dict:
    # 附魔不在这张表里：它有专门的 enchant_add / enchant_remove（那一项是整套替换，会冲掉原有附魔）
    return IC.json_schema(component_registry(), exclude=exclude)


def _object(properties: dict, required=()) -> dict:
    out = {"type": "object", "properties": properties}
    if required:
        out["required"] = list(required)
    return out


def _entries(properties: dict, required=()) -> dict:
    return {"type": "array", "minItems": 1,
            "items": dict(_object(properties, required), additionalProperties=False)}


def _take_schema() -> dict:
    return _entries({"id": dict(_ITEM_ID), "count": dict(_COUNT),
                     "display_name": dict(_NAME), "from": dict(_FROM)})


def _give_schema() -> dict:
    return _entries({
        "id": dict(_ITEM_ID),
        "count": dict(_COUNT),
        "display_name": dict(_NAME),
        "components": _components_schema(("enchantments",)),
        "enchant_add": dict(_ENCHANT_ADD_PARAM),
    }, ("id", "display_name"))


def _modify_schema() -> dict:
    # components 与 enchant_add / enchant_remove 至少填一样：跨字段规则，由 _modify_want 把关
    return _entries({
        "id": dict(_ITEM_ID),
        "display_name": {"type": "string", "maxLength": 24},
        "components": _components_schema(("enchantments",)),
        "enchant_add": dict(_ENCHANT_ADD_PARAM),
        "enchant_remove": dict(_ENCHANT_REMOVE_PARAM),
        "from": dict(_FROM),
    })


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
    """一个工具的声明：参数表是 JSON Schema，说明文字能从消息模板页取的都记 id。"""
    name: str
    label: str            # 给人看的名字（面板、通知）
    desc_id: str          # 消息模板页：工具描述
    params: dict          # JSON Schema
    param_desc_ids: dict  # 参数名 → 消息模板页条目 id；没登记的参数用 params 里的固定说明
    priced: bool          # 受 enable_actions 控制的定价工具
    pricing: str          # 面板：一句「怎么收费」
    confirm: str          # 面板：一句「有没有确认卡」


_SPECS = None


def tool_specs() -> tuple:
    """7 个工具的声明表（参数表里要嵌组件 schema，所以惰性构建一次）。"""
    global _SPECS
    if _SPECS is None:
        _SPECS = (
            ToolSpec(
                "mc_trade", "交易", "mc_trade_tool_desc",
                _object({
                    "player": _player_param(),
                    "server": _server_param(),
                    "take": dict(_take_schema(), description=(
                        "玩家要交出的材料，数组。每项：id（如 minecraft:emerald）、count（默认 1）、"
                        "display_name（中文名，可省）；他拿在手上交的填 from: hand。槽位由插件找，不用查")),
                    "give": dict(_give_schema(), description=(
                        "要新给玩家的物品，数组。每项：id（如 minecraft:diamond_sword）、"
                        "count（默认 1）、display_name（给玩家看的中文名，必填）、components（可选，对象）、"
                        "enchant_add（可选，要附上的魔）")),
                    "modify": dict(_modify_schema(), description=(
                        "要原地修改的玩家身上的物品，数组，每项一件。每项：id、from（填 hand 表示改他"
                        "手上那件）、display_name（可省）、components（对象；没写的组件保持原样）、"
                        "enchant_add（同名覆盖原来的等级，其余附魔不动）、enchant_remove（列进去的删掉）。"
                        "components 与 enchant_add / enchant_remove 至少填一样。那种东西他身上只有一组、"
                        "或者就在他手上时才认得出是哪一件")),
                }, ("player",)),
                {"server": SERVER_DESC_ID}, True,
                "按价目表：给出的东西减去收下的材料，最低 0", "有"),
            ToolSpec(
                "mc_gift", "送礼", "mc_gift_tool_desc",
                _object({
                    "player": _player_param(),
                    "server": _server_param(),
                    "decision": {"type": "string", "enum": ["accept", "reject"],
                                 "description": "收下填 accept，婉拒填 reject（判断标准见工具说明）"},
                    "delta": {"type": "integer",
                              "description": "这次他的好感怎么变：正数加、负数减，你按东西的价值定"},
                    "message": {"type": "string", "maxLength": MESSAGE_MAX,
                                "description": "一句话留言，跟在公屏播报后面，像你当面说的那句"},
                    "items": {"type": "array",
                              "items": dict(_object({
                                  "id": dict(_ITEM_ID), "count": dict(_COUNT),
                                  "display_name": dict(_NAME), "from": dict(_FROM)}),
                                  additionalProperties=False),
                              "description": (
                                  "他送的东西，数组。每项：id、count（默认 1）、display_name（中文名，可省）；"
                                  "他拿在主手送的不用填。婉拒时不知道是什么也要写出 display_name")},
                }, ("player", "decision", "delta", "message")),
                {"server": SERVER_DESC_ID}, True,
                "好感变化由 AI 定，正负都可", "无"),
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
                    "cost": {"type": "integer", "minimum": 0},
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
    """从消息模板页取一个工具的描述与参数说明：`(描述, {参数名: 说明})`。"""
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
    """把消息模板页的文本装到工具对象上（就地修改，已注册的工具立刻读到新文本）。"""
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


_TAKE_KEYS = ("id", "count", "display_name", "from")
_MODIFY_KEYS = ("id", "display_name", "components", "from", "enchant_add", "enchant_remove")
_GIVE_KEYS = ("id", "count", "display_name", "components", "enchant_add")
# 附魔：给新东西用 enchant_add；改已有的东西用 enchant_add / enchant_remove，由 MC 端在真物品上合并
ENCHANT_FEATURE = "enchant_merge"          # MC 插件在 hello 里声明它，才认 modify 的附魔增删
ENCHANT_FEATURE_SINCE = "Paper 0.1.4 / Fabric 0.0.5 / NeoForge 0.0.3"
ENCHANT_MIN_LEVEL = 1
ENCHANT_MAX_LEVEL = 255
_ENCHANT_ADD_PARAM = {
    "type": "object", "minProperties": 1,
    "additionalProperties": {"type": "integer", "minimum": 1, "maximum": 255},
    "description": "要附上的魔 {附魔id:等级},如 {\"sharpness\": 3}",
}
_ENCHANT_REMOVE_PARAM = {
    "type": "array", "minItems": 1, "items": {"type": "string"},
    "description": "要去掉的附魔 id,如 [\"unbreaking\"];其余附魔不动",
}


def _each(value, where: str, allowed: tuple) -> list:
    """数组参数的公共检查：必须是数组、每项是对象、没有不认识的字段。"""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ToolParamError("%s 必须是数组" % where)
    out = []
    for i, raw in enumerate(value, 1):
        at = "%s 第 %d 项" % (where, i)
        if not isinstance(raw, dict):
            raise ToolParamError(at + "必须是对象")
        bad = [k for k in raw if k not in allowed]
        if bad:
            raise ToolParamError(at + "不认识字段 %s" % ", ".join(sorted(bad)))
        out.append((at, raw))
    return out


def _hand(raw, at: str) -> bool:
    """`from` 只认 hand（他拿在主手的那一组）。"""
    want = str(raw.get("from") or "").strip().lower()
    if want and want != "hand":
        raise ToolParamError(at + "的 from 只能填 hand")
    return want == "hand"


def _take_want(raw, at: str, nameless: bool = False) -> dict:
    """要收的一件：`{id?, count?, name, hand}`。槽位之后由 `item_ops` 找。"""
    hand = _hand(raw, at)
    item_id = str(raw.get("id") or "").strip()
    item_id = normalize_item_id(item_id) if item_id else ""
    name = _display_name(raw, at, required=False)
    if not item_id and not hand:
        if not nameless:
            raise ToolParamError(
                at + "要填 id（如 minecraft:emerald），或者 from 填 hand（他拿在手上的那组）")
        if not name:
            raise ToolParamError(at + "不知道是什么：填 id，或者写 display_name")
    count = None if raw.get("count") in (None, "") else normalize_int(raw["count"], 1, 6400)
    return {"id": item_id, "count": count, "name": name, "hand": hand}


def _enchant_add(raw, at: str) -> dict:
    """`enchant_add` → `{"minecraft:sharpness": 3}`（键补上 minecraft:，等级 1~255 的整数）。"""
    value = raw.get("enchant_add")
    if value in (None, {}, ""):
        return {}
    if not isinstance(value, dict):
        raise ToolParamError(at + "的 enchant_add 要写成 {附魔id:等级}，如 {\"sharpness\": 3}")
    out = {}
    for ench, level in value.items():
        eid = normalize_identifier(ench)              # 乱写的 id 在这里报
        if isinstance(level, bool) or not isinstance(level, int) \
                or not ENCHANT_MIN_LEVEL <= level <= ENCHANT_MAX_LEVEL:
            raise ToolParamError(
                "%s的附魔 %s 等级要写成 %d~%d 的整数，实际是 %r"
                % (at, eid.rsplit(":", 1)[-1], ENCHANT_MIN_LEVEL, ENCHANT_MAX_LEVEL, level))
        out[eid] = level
    return out


def _enchant_remove(raw, at: str) -> list:
    """`enchant_remove` → `["minecraft:unbreaking"]`（附魔 id 的数组，去重、保序）。"""
    value = raw.get("enchant_remove")
    if value in (None, [], ""):
        return []
    if not isinstance(value, list):
        raise ToolParamError(at + "的 enchant_remove 要写成附魔 id 的数组，如 [\"unbreaking\"]")
    out = []
    for ench in value:
        eid = normalize_identifier(ench)
        if eid not in out:
            out.append(eid)
    return out


def _check_enchants(add: dict, remove: list, at: str) -> None:
    both = sorted(set(add) & set(remove))
    if both:
        raise ToolParamError(at + "里 %s 既加又删：去掉其中一个"
                             % "、".join(e.rsplit(":", 1)[-1] for e in both))


def _reject_enchantments(components, at: str) -> None:
    """附魔不写在 components 里：那一项是整套替换，会把原有附魔全冲掉。"""
    if isinstance(components, dict) and "enchantments" in components:
        raise ToolParamError(at + "的附魔请用 enchant_add / enchant_remove，不要写在 components 里"
                                   "（那一项是整套替换，会把原有附魔全冲掉）")


def enchant_key(eid) -> str:
    """附魔 id 统一成带 minecraft: 的写法（定义在 item_components，nl_snapshot 也用它）。"""
    return IC.enchant_key(eid)


def final_enchantments(it: dict):
    """这一件改完之后的附魔 `{id: 等级}`。没带附魔增删、或还不知道原有等级时返回 None。"""
    add, remove = it.get("enchant_add") or {}, it.get("enchant_remove") or []
    if not add and not remove:
        return None
    if it.get("before") is None:
        return None
    final = {enchant_key(eid): int(lv) for eid, lv in it["before"].items()}
    for eid in remove:
        final.pop(enchant_key(eid), None)
    final.update(add)
    return final


def _modify_want(raw, at: str) -> dict:
    """要改的一件：`{id?, name, hand, components_ir, enchant_add, enchant_remove}`。"""
    hand = _hand(raw, at)
    item_id = str(raw.get("id") or "").strip()
    item_id = normalize_item_id(item_id) if item_id else ""
    if not item_id and not hand:
        raise ToolParamError(
            at + "要填 id（如 minecraft:diamond_sword），或者 from 填 hand（改他手上那件）")
    add = _enchant_add(raw, at)
    remove = _enchant_remove(raw, at)
    _check_enchants(add, remove, at)
    if raw.get("components") is None and not add and not remove:
        raise ToolParamError(at + "要填 components（改哪几项），或者 enchant_add / enchant_remove（加减附魔）")
    ir = {}
    if raw.get("components") is not None:
        _reject_enchantments(raw["components"], at)
        ir = _validate_components_ir(raw["components"])
    return {"id": item_id, "name": _display_name(raw, at, required=False), "hand": hand,
            "components_ir": ir, "enchant_add": add, "enchant_remove": remove}


def normalize_message(value) -> str:
    """AI 的留言：一行、不带 § 码与控制字符；首尾的引号去掉（引号由播报模板加）。"""
    text = re.sub(r"§.", "", str(value if value is not None else ""))   # § 码连同后面那个字符
    text = re.sub(r"\s+", " ", text)                  # 换行、连续空白并成一个空格
    text = _RE_SAY_ILLEGAL.sub("", text).strip()      # 其余控制字符
    text = text.strip('"“”「」『』').strip()
    if not text:
        raise ToolParamError("message 不能是空的：说一句你想让大家都看到的话")
    if len(text) > MESSAGE_MAX:
        raise ToolParamError("message 太长（最多 %d 字）" % MESSAGE_MAX)
    return text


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
        if "enchant_remove" in raw:
            raise ToolParamError(at + "是新给的东西，没有附魔可删：enchant_remove 只用在 modify 里")
        bad = [k for k in raw if k not in _GIVE_KEYS]
        if bad:
            raise ToolParamError(at + "不认识字段 %s" % ", ".join(sorted(bad)))
        entry = {"id": normalize_item_id(raw.get("id")),
                 "count": normalize_int(raw.get("count", 1), 1, 6400),
                 "name": _display_name(raw, at)}
        # 空对象 / 非对象 / 不认识的组件都要在发卡前报出来，不能因为 falsy 就静默丢弃。
        if raw.get("components") is not None:
            _reject_enchantments(raw["components"], at)
            entry["components_ir"] = _validate_components_ir(raw["components"])
        add = _enchant_add(raw, at)
        if add:
            # 给的新东西没有「原有附魔」：直接并进组件里，渲染与计价走原来那条路
            entry["components_ir"] = {**(entry.get("components_ir") or {}), "enchantments": add}
        out.append(entry)
    return out


def no_slot_overlap(take: list, modify: list) -> None:
    """挑好槽位之后：要收的格子不能再是要改的那件（收下它就改不了了）。"""
    both = sorted({e["slot"] for e in take} & {e["slot"] for e in modify})
    if both:
        raise ToolParamError("要收的和要改的是同一格（%s）：去掉其中一个" % "、".join(both))


def validate_trade(raw) -> dict:
    _check_keys(raw, "mc_trade", ("player", "server", "take", "give", "modify"))
    player = _player(raw)          # 先查最根本的：给谁
    take = [_take_want(r, at) for at, r in _each(raw.get("take"), "take", _TAKE_KEYS)]
    give = _items(raw.get("give"), "give")
    modify = [_modify_want(r, at) for at, r in _each(raw.get("modify"), "modify", _MODIFY_KEYS)]
    if not give and not modify:
        raise ToolParamError("give 与 modify 至少填一个；只收玩家的东西请用 mc_gift")
    return {"player": player, "server": _server(raw),
            "take": take, "give": give, "modify": modify}


def validate_gift(raw) -> dict:
    _check_keys(raw, "mc_gift", ("player", "decision", "delta", "message", "items", "server"))
    player = _player(raw)
    decision = str(raw.get("decision") or "").strip().lower()
    if decision not in ("accept", "reject"):
        raise ToolParamError("decision 只能是 accept（收下）或 reject（婉拒）")
    delta = normalize_int(raw.get("delta"), -10 ** 6, 10 ** 6)
    message = normalize_message(raw.get("message"))
    # 婉拒不动游戏：不知道是什么也要能播报，所以允许只有 display_name 的条目
    items = [_take_want(r, at, nameless=(decision == "reject"))
             for at, r in _each(raw.get("items"), "items", _TAKE_KEYS)]
    return {"player": player, "decision": decision, "delta": delta, "message": message,
            "items": items, "server": _server(raw)}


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
# 免费工具的校验（与定价工具同一套：不认识就拒，不「尽量转」）
# ---------------------------------------------------------------------------

def validate_inspect(raw) -> dict:
    """查背包：player 必填；slot 与 match 至少一个；limit 是 ≥1 的整数，超过上限截到上限（多要没有害处）。"""
    _check_keys(raw, "mc_inspect", ("player", "server", "slot", "match", "limit"))
    slot = str(raw.get("slot") or "").strip()
    match = str(raw.get("match") or "").strip()
    if not slot and not match:
        raise ToolParamError("slot 与 match 至少给一个 —— 不限定范围会列出整个背包。")
    # MC 端只认这 41 格，外加 `inventory`（整个主背包）这个别名；别的写法到了那边也是白跑一趟
    if slot and slot != "inventory" and slot not in _SLOTS:
        raise ToolParamError(
            "槽位 %s 不认识：只认 weapon.mainhand / weapon.offhand / armor.head|chest|legs|feet / "
            "hotbar.0~8 / inventory.9~35，或 inventory（整个主背包）" % slot)
    limit = min(normalize_int(raw.get("limit", INSPECT_DEFAULT_LIMIT), 1, 10 ** 6), INSPECT_MAX_LIMIT)
    return {"player": _player(raw), "server": _server(raw), "slot": slot, "match": match,
            "limit": limit}


def validate_command(raw) -> dict:
    """手写指令：一条指令、不能为空；cost 是 0 起的整数（AI 报的，裁剪在 `commands` 里）。"""
    _check_keys(raw, "mc_command", ("cmd", "cost", "server"))
    cmd = str(raw.get("cmd") or "").strip().lstrip("/")
    if not cmd:
        raise ToolParamError("指令不能为空")
    if "\n" in cmd or "\r" in cmd:
        raise ToolParamError("一次只能执行一条指令（不能换行）")
    return {"cmd": cmd, "cost": normalize_int(raw.get("cost"), 0, 10 ** 6),
            "server": _server(raw)}


def validate_karma(raw) -> dict:
    """查 / 改发起者的好感：delta 是整数，0 只查询。"""
    _check_keys(raw, "mc_karma", ("delta",))
    return {"delta": normalize_int(raw.get("delta"), -(10 ** 6), 10 ** 6)}


# ---------------------------------------------------------------------------
# steps（MC 端只认这几种原子操作，check 必须排在所有 clear 之前）
# ---------------------------------------------------------------------------

def take_steps(entries: list) -> list:
    """**收**（玩家 → AI）：每格先 check 后 clear。所有 check 排在所有 clear 之前（MC 端的约定）。

    check 带上挑选时看到的物品 ID：从挑槽位到执行之间，那一格可能被玩家换成了别的东西，
    MC 端据此复核（只数个数的话，换进来的钻石也会被当成绿宝石拿走）。
    """
    return ([{"op": "check", "slot": e["slot"], "id": e["id"], "count": e["count"],
              "name": e["name"]}
             for e in entries]
            + [{"op": "clear", "slot": e["slot"], "count": e["count"], "name": e["name"]}
               for e in entries])


def modify_steps(entries: list) -> list:
    """改：在原来那一格上合并组件（点名的整套替换）；附魔的增删单独带在步骤上，由 MC 端在真物品上合并。"""
    steps = []
    for it in entries:
        raw = _render_components(it["components_ir"], scope=it["slot"]) if it.get("components_ir") else ""
        step = {"op": "modify", "slot": it["slot"], "raw": raw}
        for key in ("enchant_add", "enchant_remove"):
            if it.get(key):
                step[key] = it[key]
        if it["name"]:
            step["name"] = it["name"]
        # 卡片「改成」的悬停：AI 写的组件 + 合并后的最终附魔（试造回执里有原有等级时才算得出来）
        it["sbt"] = raw
        final = final_enchantments(it)
        if final is not None:
            it["sbt"] = ",".join(p for p in (
                raw, _render_components({"enchantments": final}, scope=it["slot"])) if p)
        steps.append(step)
    return steps


def give_steps(entries: list) -> list:
    """**给**（AI → 玩家）：发物品。"""
    steps = []
    for it in entries:
        step = {"op": "give", "item": it["id"], "count": it["count"], "name": it["name"]}
        if it.get("components_ir"):
            step["components"] = it["sbt"] = _render_components(
                it["components_ir"], scope=it["id"].rsplit(":", 1)[-1])
        steps.append(step)
    return steps


def trade_steps(take: list, modify: list, give: list) -> list:
    """一单交易的 steps：收 → 改 → 给。"""
    return take_steps(take) + modify_steps(modify) + give_steps(give)


# ---------------------------------------------------------------------------
# 确认卡（MC 端按 title / lines[{label, items|text}] / cost_value / 两个 hover 渲染）
# ---------------------------------------------------------------------------

def _cost_hover(cost: int) -> dict:
    return {"confirm_hover": ("同意,扣除 %d 好感" % cost) if cost else "同意,不消耗好感",
            "cancel_hover": "否决,无消耗"}


def _item_view(entry: dict, keys) -> dict:
    """卡片 / 播报里的一个物品条目。

    `sbt` 是渲染好的组件串，对外叫 `components`；整包清单里带来的 `components`
    （Paper 端有）原样带出去 —— 收完东西那一格就空了，悬停只能靠它。
    """
    out = {}
    for k in keys:
        if k == "sbt":
            if entry.get("sbt"):
                out["components"] = entry["sbt"]
        elif k == "components":
            if entry.get("components"):
                out["components"] = entry["components"]
        elif entry.get(k):
            out[k] = entry[k]
    # 名字只有是「真的」（AI 起的、或物品自己改过名）才发：拿 ID 兜底的名字发过去，
    # MC 端会把它当 AI 起的名字显示，物品自己的本地化名就没机会出场了。
    if entry.get("name") and entry.get("named", True):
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

def trade_segments(take: list, give: list, modify: list, cost: int) -> list:
    """交易的播报内容：`[("text", 文本) | ("items", 条目)]`。

    文字段不带首尾空格，与物品之间的那个空格由 `segments_text` 统一补。
    收下的东西带着整包清单里的真实 ID：播报时那一格已经空了，悬停不能再靠槽位。
    """
    segs = []
    if take:
        segs += [("text", "交出"),
                 ("items", [_item_view(it, ("id", "count", "components")) for it in take])]
    if give:
        segs += [("text", ",获得" if segs else "获得"),
                 ("items", [_item_view(it, ("id", "count", "sbt")) for it in give])]
    if modify:
        segs += [("text", ",修改了" if segs else "修改了"),
                 ("items", [_item_view(it, ("id",)) for it in modify])]
    if cost:
        segs.append(("text", ",花费 %d 好感" % cost))
    return segs


def gift_segments(items: list) -> list:
    """送礼的播报内容：收下的带真实 ID（悬停），婉拒的可能只有名字。"""
    return [("items", [_item_view(it, ("id", "count", "components")) for it in items])]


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
    # 没有真名字的条目（`_item_view` 不把 ID 兜底的名字发出去）在这里按 ID 的短名读：
    # 「⌜diamond⌝」，给 AI 和群友看已经够用
    name = (entry.get("name") or str(entry.get("id") or "").rsplit(":", 1)[-1]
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
