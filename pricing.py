# -*- coding: utf-8 -*-
"""定价：价目表、组件加价、效果、传送。

**AI 不出任何价格。** 它只填物品、数量、等级、组件；价格全部在这里按表算出来。
纯函数，不 import astrbot、不碰网络，可以脱离框架单测。
（例外只有送礼：那是 AI 对一份心意的评价，不是价格，好感变化量由它填。）

价目表（消息模板页 `item_price_table`，每行 `物品ID=单价`）：
  · `#` 之后是注释，空行忽略
  · 带 `*` 的键是通配符，按物品 ID 的路径部分匹配（`*oak*`、`*_wool`）
  · 精确条目优先；通配符里取最长的那条；`*` 是其余物品的默认价，必须有一行

没有折扣、没有档位、没有超标档位：价格是多少就扣多少，买不买得起看玩家余额。
"""

from __future__ import annotations

import math
import re
from fnmatch import fnmatchcase


class PriceError(ValueError):
    """价目表或定价输入有问题。消息是**给 AI / 面板看的**，要能据此修改。"""


# ---------------------------------------------------------------------------
# 常量：这些数字就是全部的定价规则
# ---------------------------------------------------------------------------

DEFAULT_PRICE_KEY = "*"

# 组件加价
COSMETIC_SURCHARGE = 3            # 改名、说明及其余「其它组件」，每件一次
ENCHANT_PER_LEVEL = 1             # 附魔每级
ATTRIBUTE_PER_ENTRY = 1           # 属性修饰符每条
OVER_LIMIT_BASE = 10              # 只要超出原版上限，先加这么多
OVER_LIMIT_PER_LEVEL = 5          # 再按超出的级数加
UNBREAKABLE_SURCHARGE = 20        # 不可破坏

# 效果
EFFECT_FLAT = {"glowing": 1}                       # 一口价，多久都一样
EFFECT_PER_LEVEL = {"resistance": 5}               # 没列出来的都是 2
EFFECT_DEFAULT_PER_LEVEL = 2
EFFECT_BASE_SECONDS = 600                          # 其余效果按 10 分钟一个单位
EFFECT_RESISTANCE_SECONDS = 120                    # 抗性提升按 2 分钟一个单位
EFFECT_INFINITE_MULT = 10                          # 永久 = 基础 × 10
EFFECT_INFINITE_RESISTANCE_BASE = 110              # 永久抗性：110 + 20 × (等级 - 1)
EFFECT_INFINITE_RESISTANCE_PER_LEVEL = 20

# 传送
TELEPORT_BLOCKS_PER_PRICE = 1000   # 每 1000 格 1 好感，向上取整，至少 1
CROSS_DIM_PRICE = 10               # 跨维度加 10

# 送礼没有常量：好感变化多少由 AI 判断后填（`mc_gift.delta`），这里不定价。

# 原版附魔的等级上限（用来算「超出原版上限多少级」）。认不出的附魔不记超标。
ENCHANT_MAX = {
    "protection": 4, "fire_protection": 4, "feather_falling": 4,
    "blast_protection": 4, "projectile_protection": 4, "respiration": 3,
    "aqua_affinity": 1, "thorns": 3, "depth_strider": 3, "frost_walker": 2,
    "soul_speed": 3, "swift_sneak": 3, "binding_curse": 1, "vanishing_curse": 1,
    "sharpness": 5, "smite": 5, "bane_of_arthropods": 5, "knockback": 2,
    "fire_aspect": 2, "looting": 3, "sweeping_edge": 3, "mending": 1,
    "unbreaking": 3,
    "power": 5, "punch": 2, "flame": 1, "infinity": 1,
    "multishot": 1, "quick_charge": 3, "piercing": 4,
    "loyalty": 3, "impaling": 5, "riptide": 3, "channeling": 1,
    "efficiency": 5, "silk_touch": 1, "fortune": 3,
    "luck_of_the_sea": 3, "lure": 3,
    "density": 5, "breach": 4, "wind_burst": 3,
}

# ---------------------------------------------------------------------------
# 价目表
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-*:]+$")


def normalize_item_key(key: str) -> str:
    """物品键归一：小写；没有命名空间的补 `minecraft:`。"""
    s = str(key or "").strip().lower()
    return s if ":" in s else "minecraft:" + s


def parse_price_table(text) -> "PriceTable":
    """把消息模板页的价目表文本解析成查找表。坏行、缺默认价都抛 `PriceError`。"""
    exact: dict = {}
    patterns: list = []
    for n, raw in enumerate(str(text or "").replace("\r\n", "\n").split("\n"), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.rpartition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key or not value.isdigit() or not _KEY_RE.match(key):
            raise PriceError("第 %d 行不是「物品ID=单价」：%s" % (n, raw.strip()))
        price = int(value)
        if "*" in key:
            patterns.append((key, price))
        else:
            exact[normalize_item_key(key)] = price
    if DEFAULT_PRICE_KEY not in dict(patterns):
        raise PriceError("缺少默认价：需要一行「*=数字」，表里没有的物品按它算")
    # 长的通配符更具体，排在前面；同长度保持书写顺序
    patterns.sort(key=lambda kp: len(kp[0]), reverse=True)
    return PriceTable(exact, patterns)


class PriceTable:
    """价目表的查找视图：精确条目 → 最长的匹配通配符 → `*`。"""

    def __init__(self, exact: dict, patterns: list) -> None:
        self.exact = exact
        self.patterns = patterns

    def unit_price(self, item_id: str) -> int:
        iid = normalize_item_key(item_id)
        if iid in self.exact:
            return self.exact[iid]
        path = iid.rsplit(":", 1)[-1]
        for pattern, price in self.patterns:
            if fnmatchcase(path, pattern):
                return price
        return 0


def render_price_table(table: PriceTable) -> str:
    """给 AI 看的一行价目表：`diamond=3, golden_apple=3, …, *=3`（默认价收尾）。

    通配符按 `patterns` 现有的顺序（长的在前、`*` 在后）照抄，不再倒过来。
    """
    parts = [k.rsplit(":", 1)[-1] + "=" + str(v) for k, v in table.exact.items()]
    parts += [p + "=" + str(v) for p, v in table.patterns]
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# 物品与组件
# ---------------------------------------------------------------------------

def components_price(ir) -> int:
    """一件物品的组件加价。`ir` 是校验过的组件 IR（键不带 minecraft: 前缀）。

    改名、说明及其余组件一律 +3；附魔每级 +1；属性每条 +1；
    超出原版上限的附魔再 +10 + 5×超标级数；不可破坏 +20。
    """
    if not ir:
        return 0
    levels = 0
    over = 0
    for name in ("enchantments", "stored_enchantments"):
        for ench, level in (ir.get(name) or {}).items():
            lv = int(level)
            levels += lv
            key = str(ench).rsplit(":", 1)[-1]
            over += max(0, lv - ENCHANT_MAX.get(key, lv))
    attrs = len(ir.get("attribute_modifiers") or [])
    price = ENCHANT_PER_LEVEL * levels + ATTRIBUTE_PER_ENTRY * attrs
    others = [k for k in ir if k not in (
        "enchantments", "stored_enchantments", "attribute_modifiers", "unbreakable")]
    if others:
        price += COSMETIC_SURCHARGE
    if over:
        price += OVER_LIMIT_BASE + OVER_LIMIT_PER_LEVEL * over
    if ir.get("unbreakable"):
        price += UNBREAKABLE_SURCHARGE
    return price


def enchant_price(add: dict, before: dict = None) -> int:
    """给一件**已有**的东西加减附魔的加价。

    只算**新增的等级**：同名覆盖取差（锋利 III 升 V 收 2 级；降到 III 不收也不倒找钱），删除免费。
    超过原版上限的部分照旧另算。`add`、`before` 的键是附魔 id（带不带 minecraft: 都行）。
    """
    had = {}
    for eid, level in (before or {}).items():
        had[str(eid).rsplit(":", 1)[-1]] = int(level)
    levels = over = 0
    for ench, level in (add or {}).items():
        lv = int(level)
        key = str(ench).rsplit(":", 1)[-1]
        levels += max(0, lv - had.get(key, 0))
        over += max(0, lv - ENCHANT_MAX.get(key, lv))
    price = ENCHANT_PER_LEVEL * levels
    if over:
        price += OVER_LIMIT_BASE + OVER_LIMIT_PER_LEVEL * over
    return price


def item_price(table: PriceTable, item_id: str, count=1, components=None) -> int:
    """一件（组）物品的价钱：单价 × 数量 + 组件加价。"""
    return table.unit_price(item_id) * int(count or 1) + components_price(components)


def trade_cost(table: PriceTable, give: list, modify: list, take: list) -> int:
    """一单交易的花费：给出的东西加上要改的加价，减去收下东西的价钱，最低 0。

    收下物品的组件不计价（它们是玩家交上来的，按裸物品算）。
    """
    gross = sum(item_price(table, it["id"], it["count"], it.get("components_ir"))
                for it in give or ())
    # 改的东西：组件按写的算；附魔只算新增的等级（试造回执里有原有的等级）
    gross += sum(components_price(it.get("components_ir"))
                 + enchant_price(it.get("enchant_add"), it.get("before"))
                 for it in modify or ())
    offset = sum(table.unit_price(it["id"]) * int(it["count"]) for it in take or ())
    return max(0, gross - offset)


# ---------------------------------------------------------------------------
# 效果
# ---------------------------------------------------------------------------

def ceil_div(a, b) -> int:
    return -(-a // b)


def effect_price(effect: str, level: int, seconds) -> int:
    """药水效果的花费。`seconds` 是正整数或 `infinite`；`level` 从 1 起。"""
    key = str(effect or "").rsplit(":", 1)[-1]
    if key in EFFECT_FLAT:
        return EFFECT_FLAT[key]
    per_level = EFFECT_PER_LEVEL.get(key, EFFECT_DEFAULT_PER_LEVEL)
    base = per_level * int(level)
    if seconds == "infinite":
        if key in EFFECT_PER_LEVEL:
            return (EFFECT_INFINITE_RESISTANCE_BASE
                    + EFFECT_INFINITE_RESISTANCE_PER_LEVEL * (int(level) - 1))
        return base * EFFECT_INFINITE_MULT
    unit = EFFECT_RESISTANCE_SECONDS if key in EFFECT_PER_LEVEL else EFFECT_BASE_SECONDS
    return ceil_div(base * int(seconds), unit)


# ---------------------------------------------------------------------------
# 传送
# ---------------------------------------------------------------------------

def distance(a, b) -> float:
    """两点的三维直线距离。"""
    return math.sqrt(sum((float(p) - float(q)) ** 2 for p, q in zip(a, b)))


def teleport_price(dist) -> int:
    """传送的花费：每 1000 格 1 好感（向上取整，至少 1）。"""
    blocks = float(dist or 0)
    return max(1, math.ceil(blocks / TELEPORT_BLOCKS_PER_PRICE))


def cross_dimension_price(price: int) -> int:
    """跨维度在算好的价格上加 10。"""
    return int(price) + CROSS_DIM_PRICE
