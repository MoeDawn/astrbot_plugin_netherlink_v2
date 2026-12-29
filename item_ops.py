# -*- coding: utf-8 -*-
"""物品的两个原语：**收**（玩家 → AI）与**给**（AI → 玩家）。这里只管「算」。

AI 不填槽位，只说是什么、几个（或者「手上的」）。收之前先向 MC 要一份整包清单
（`nl_snapshot.request_inventory`），由这里挑槽位。规则按顺序命中就停：

  1. **手上**：`from: hand` 收主手那一组，不填数量就是整组
  2. **按 ID 找普通的**（没有任何改动的堆）：主手优先，然后多的那组先拿，不够跨组凑
  3. **只有一组，或者其中一组就在主手上**（哪怕带附魔 / 改名）：就是它
  4. **分不清就不猜**：普通的不够、或带附魔改名的有多组又都不在手上 —— 报给 AI，
     请玩家把要给的那组拿在手上再说一次

槽位顺序：主手 → 快捷栏 → 背包 → 副手 → 装备栏。背包里有就绝不碰身上的。

「做」不在这里：steps 交给 `action_flow` 发卡或直接执行，MC 端执行前照旧复核。
挑槽位时的任何不确定都抛 `ToolParamError`（消息回给 AI），绝不「尽量拿一个」。
"""

from __future__ import annotations

import asyncio

try:
    from . import mc_tools
    from . import nl_snapshot as snapshot_mod
except ImportError:  # 插件以顶层模块方式加载时
    import mc_tools
    import nl_snapshot as snapshot_mod

ToolParamError = mc_tools.ToolParamError

HAND = "weapon.mainhand"
HAND_WANT = {"id": "", "count": None, "name": "", "hand": True}   # 「他手上那一组」
_ARMOR = ("armor.head", "armor.chest", "armor.legs", "armor.feet")


def slot_rank(slot: str) -> tuple:
    """按 ID 找时的先后：主手 → 快捷栏 → 背包 → 副手 → 装备栏。认不出的槽位排最后。"""
    if slot == HAND:
        return (0, 0)
    kind, _, n = str(slot).rpartition(".")
    try:
        if kind == "hotbar":
            return (1, int(n))
        if kind == "inventory":
            return (2, int(n))
    except ValueError:
        return (5, 0)
    if slot == "weapon.offhand":
        return (3, 0)
    if slot in _ARMOR:
        return (4, _ARMOR.index(slot))
    return (5, 0)


def _path(item_id: str) -> str:
    return str(item_id).rsplit(":", 1)[-1]


def _entry(slot: str, found: dict, count: int, name: str = "") -> dict:
    """挑定的一组：播报、卡片、steps 都用它。名字优先级：AI 给的 > 物品自己的显示名 > ID。

    `named` 记着这个名字是不是真的（前两种）；拿 ID 兜底的那个只给人和 AI 读，
    不发给 MC 端当显示名 —— 那边有物品的本地化名。
    """
    own = name or found.get("name")
    return {"slot": slot, "id": found["id"], "count": int(count),
            "name": own or _path(found["id"]), "named": bool(own),
            "components": found.get("components", "")}


def _take_order(pair) -> tuple:
    """按 ID 收的时候先拿哪一组：主手 → 快捷栏和背包（多的那组先拿）→ 副手 → 装备栏。

    副手和装备栏里的东西再大也排在背包后面：身上的只有背包里凑不够时才动。
    """
    slot, found = pair
    rank = slot_rank(slot)
    where = 0 if rank[0] == 0 else (1 if rank[0] <= 2 else 2)
    return (where, -found["count"], rank)


def _label(want: dict, found: dict = None) -> str:
    """报给 AI 的名字：AI 给的 > 那一件自己的显示名 > ID。"""
    return (want.get("name") or (found or {}).get("name") or _path(want["id"]))


def _special_note(special: list) -> str:
    return ("；另有 %d 组带附魔或改名的，不会动" % len(special)) if special else ""


def _hand(want: dict, inv: dict, left: dict) -> dict:
    found = inv.get(HAND)
    if not found or left.get(HAND, 0) <= 0:
        raise ToolParamError("他手上没有拿东西")
    if want["id"] and found["id"] != mc_tools.normalize_item_id(want["id"]):
        raise ToolParamError("他手上拿的是 %s，不是 %s"
                             % (found.get("name") or _path(found["id"]), _path(want["id"])))
    return found


def select_take(want: dict, inv: dict, left: dict) -> list:
    """收的一件 → 实际从哪几格各拿几个。

    `inv` 是整包清单 `{槽位: {id, count, name, plain, components}}`；
    `left` 是每格还能拿的数（调用方维护：同一格可能被几件东西先后用到）。
    """
    if want.get("hand"):
        found = _hand(want, inv, left)
        need = int(want["count"] or left[HAND])     # 不填数量 = 手上那一组整个
        if need > left[HAND]:
            raise ToolParamError("他手上的%s只有 %d 个，不够 %d"
                                 % (_label(want, found), left[HAND], need))
        left[HAND] -= need
        return [_entry(HAND, found, need, want.get("name"))]
    if not want.get("id"):
        raise ToolParamError("要填 id（如 minecraft:emerald），或者 from 填 hand")
    need = int(want["count"] or 1)
    item_id = mc_tools.normalize_item_id(want["id"])
    cands = [(s, inv[s]) for s in sorted(inv, key=slot_rank)
             if inv[s]["id"] == item_id and left.get(s, 0) > 0]
    if not cands:
        raise ToolParamError("他身上没有 %s" % (want.get("name") or _path(want["id"])))
    label = _label(want)
    plain = [(s, e) for s, e in cands if e["plain"]]
    special = [(s, e) for s, e in cands if not e["plain"]]
    if plain:
        total = sum(min(e["count"], left[s]) for s, e in plain)
        if total < need:
            raise ToolParamError(
                "他的%s只有 %d 个是普通的，不够 %d%s。请他把要交的那组拿在手上再说一次"
                % (label, total, need, _special_note(special)))
        out = []
        for slot, found in sorted(plain, key=_take_order):
            if need <= 0:
                break
            n = min(need, found["count"], left[slot])
            if n > 0:
                out.append(_entry(slot, found, n, want.get("name")))
                left[slot] -= n
                need -= n
        return out
    # 没有普通的：只有一组、或者其中一组就在主手上（玩家指着它），才认得出。
    # cands 已按槽位顺序排好，主手在第一位
    if len(special) == 1 or special[0][0] == HAND:
        slot, found = special[0]
        avail = min(found["count"], left.get(slot, 0))
        if avail >= need:
            left[slot] = left.get(slot, 0) - need
            return [_entry(slot, found, need, want.get("name"))]
        raise ToolParamError("他那件%s只有 %d 个，不够 %d"
                             % (_label(want, found), avail, need))
    raise ToolParamError(
        "他有 %d 组带附魔或改名的%s，分不清是哪一组。请他把要交的那组拿在手上再说一次"
        % (len(special), label))


def select_modify(want: dict, inv: dict, left: dict) -> dict:
    """要改的那一件 → 在哪一格。改的是整件，所以只认得出「哪一组」时才动手。

    这里**不看** `left`：要改的那件正好也是要收的，由 `mc_tools.no_slot_overlap`
    在两者都挑完之后报出准确的原因（「同一格」），而不是在这儿说「他身上没有」。
    """
    if want.get("hand"):
        found = inv.get(HAND)
        if not found:
            raise ToolParamError("他手上没有拿东西")
        if want["id"] and found["id"] != mc_tools.normalize_item_id(want["id"]):
            raise ToolParamError("他手上拿的是 %s，不是 %s"
                                 % (found.get("name") or _path(found["id"]), _path(want["id"])))
        return _entry(HAND, found, found["count"], want.get("name"))
    if not want.get("id"):
        raise ToolParamError("要填 id（如 minecraft:diamond_sword），或者 from 填 hand")
    item_id = mc_tools.normalize_item_id(want["id"])
    cands = [(s, inv[s]) for s in sorted(inv, key=slot_rank) if inv[s]["id"] == item_id]
    if not cands:
        raise ToolParamError("他身上没有 %s" % (want.get("name") or _path(want["id"])))
    # 只有一组、或者其中一组就在主手上：认得出
    if len(cands) > 1 and cands[0][0] != HAND:
        raise ToolParamError(
            "他有 %d 组%s，分不清要改哪一组。请他把要改的那件拿在手上再说一次"
            % (len(cands), _label(want)))
    slot, found = cands[0]
    return _entry(slot, found, found["count"], want.get("name"))


class ItemOps:
    """一次工具调用里的「算」：取一次整包清单，按顺序挑槽位。

    同一次调用里收、改共用一份 `left`：先被挑中的格子不会再分给别人
    （既不会收两次，也不会收下之后又去改它）。
    """

    def __init__(self, plugin, server_id: str, player: str) -> None:
        self.plugin = plugin
        self.server_id = server_id
        self.player = player
        self._inv: dict = {}
        self._left: dict = {}
        self._loaded = False

    async def inventory(self) -> dict:
        if not self._loaded:
            self._inv = await snapshot_mod.request_inventory(
                self.plugin, self.server_id, self.player)
            self._left = {slot: e["count"] for slot, e in self._inv.items()}
            self._loaded = True
        return self._inv

    async def prepare(self, take: list, modify: list, give: list) -> tuple:
        """认物品 + 试造一次做完：`(收到的槽位条目, 改的条目)`。

        要改的东西得先知道在哪一格，所以顺序是「整包清单 → 试造」。但试造的只有
        **给的新物品**时（`modify` 为空）两件事互不依赖，同时发出去 —— 少等一次往返。
        哪一步失败都原样抛出（`SnapshotError`），调用方什么都不发。
        """
        if not modify:
            taken, _ = await asyncio.gather(self.take(take), self.give(give, ()))
            return taken, []
        taken = await self.take(take)
        mods = await self.modify(modify)
        before = await self.give(give, mods)
        for it in mods:
            if not (it.get("enchant_add") or it.get("enchant_remove")):
                continue
            if it["slot"] not in before:
                # 握手时声明过支持才会走到这里；到这儿还没回报，就是不照做 —— 不能按猜的价格发卡
                raise snapshot_mod.SnapshotError(
                    "MC 没有回报 ⌜%s⌝ 原有的附魔（那台的 MC 插件可能不支持加减附魔），确认卡没有发出。"
                    % it["name"])
            it["before"] = before[it["slot"]]
        return taken, mods

    # ---- 收 ----
    async def take(self, wants: list) -> list:
        """每件东西 → 实际从哪几格各拿几个（摊平）。空清单不向 MC 要清单。"""
        if not wants:
            return []
        await self.inventory()
        out = []
        for want in wants:
            out += select_take(want, self._inv, self._left)
        return out

    async def hand(self) -> list:
        """他手上那一组（整组）。手上没东西返回空列表。"""
        await self.inventory()
        if not self._inv.get(HAND):
            return []
        return select_take(dict(HAND_WANT), self._inv, self._left)

    # ---- 改 ----
    async def modify(self, wants: list) -> list:
        if not wants:
            return []
        await self.inventory()
        return [dict(select_modify(want, self._inv, self._left),
                     components_ir=want["components_ir"],
                     enchant_add=want["enchant_add"], enchant_remove=want["enchant_remove"])
                for want in wants]

    # ---- 给 ----
    async def give(self, give: list, modify: list = ()) -> None:
        """给的东西先让服务器试造一遍、改的先在真物品上合并试一遍：造不出来现在就报。"""
        if not give and not modify:
            return
        result = await snapshot_mod.request_snapshot(
            self.plugin, self.server_id,
            mc_tools.give_steps(give) + mc_tools.modify_steps(modify), self.player)
        # `{槽位: 原有的附魔}`（只有带了附魔增删的 merge 试造才会有；见 nl_snapshot.apply_result）
        return result.get("_enchant_before", {}) if isinstance(result, dict) else {}

