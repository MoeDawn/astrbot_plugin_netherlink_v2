# -*- coding: utf-8 -*-
"""发卡前的物品快照：请求体构造与结果整形。

设计见 docs/superpowers/specs/2026-10-19-item-flow-design.md §5。
本模块**不 import astrbot**，可脱离框架单测。
"""
from __future__ import annotations

import asyncio
import uuid

try:
    from . import item_components as IC
except ImportError:  # 插件以顶层模块方式加载时
    import item_components as IC


class SnapshotError(ValueError):
    """快照拿不到或校验不过。消息是**给 LLM 看的**。"""


def build_request(steps, player: str) -> dict:
    """从 steps 抽出要读的槽位与要试造的物品。

    · `check` / `clear` / `modify` 的 `slot` → 读那一格
    · `give` 的 `item`+`components` → 试造
    · `modify` 的 `slot`+`raw` → 在真实物品上合并后试造（key = `merge:<slot>`）
    """
    slots = []
    seen = set()
    builds = []
    for st in steps:
        op = str(st.get("op") or "")
        slot = st.get("slot")
        if slot and slot not in seen:
            seen.add(slot)
            slots.append({"slot": slot})
        if op == "give":
            builds.append({"key": str(st.get("item") or ""),
                           "id": str(st.get("item") or ""),
                           "count": int(st.get("count") or 1),
                           "components": str(st.get("components") or "")})
        elif op == "modify":
            build = {"key": "merge:" + str(slot),
                     "slot": slot,
                     "components": str(st.get("raw") or "")}
            for key in ("enchant_add", "enchant_remove"):   # 附魔的增删带过去，MC 端在真物品上试合并
                if st.get(key):
                    build[key] = st[key]
            builds.append(build)
    return {"player": player, "slots": slots, "builds": builds}


def _label(key: str) -> str:
    """把 `merge:<slot>` 的 key 还原成给 LLM 看的槽位名。"""
    return key[6:] if key.startswith("merge:") else key


def apply_result(request: dict, result: dict) -> dict:
    """把 MC 的回执行成 `{slot: {id, count, components}}`；任一失败即抛。

    回执**必须覆盖**请求里的每个槽位与每个试造项：少一条就说明 MC 侧没有
    完整执行，宁可阻断发卡也不能让执行阶段才发现给不出物品。
    """
    # MC 端处理快照时自己兜底回来的错误（如畸形请求）。它可能带着
    # `online: true` 与空数组，必须优先于后面的逐条校验直接抛出。
    err = str(result.get("error") or "").strip()
    if err:
        # 🔴 前缀由 MC 回执自带（「快照处理失败：…」），这里**原样抛出**，
        #    不能再拼一次 —— 否则玩家/LLM 会看到双重前缀。
        raise SnapshotError(err)
    if not result.get("online"):
        raise SnapshotError("玩家 %s 不在线，确认卡没有发出。"
                            % request.get("player", ""))
    out = {}
    for entry in result.get("slots") or []:
        slot = str(entry.get("slot") or "")
        if not slot:
            raise SnapshotError("快照回执里有槽位名为空的条目，确认卡没有发出。")
        if not entry.get("ok"):
            raise SnapshotError("槽位 %s 读不到：%s"
                                % (slot, entry.get("error") or "未知原因"))
        item_id = str(entry.get("id") or "")
        count = int(entry.get("count") or 0)
        if not item_id:
            raise SnapshotError("槽位 %s 读到了空物品 id，确认卡没有发出。" % slot)
        if count <= 0:
            raise SnapshotError("槽位 %s 的物品数量是 %d，确认卡没有发出。"
                                % (slot, count))
        out[slot] = {"id": item_id,
                     "count": count,
                     "components": str(entry.get("components") or "")}
    built = set()
    for entry in result.get("builds") or []:
        key = str(entry.get("key") or "")
        if entry.get("ok"):
            built.add(key)
            continue
        raise SnapshotError("物品 %s 造不出来：%s"
                            % (_label(key), entry.get("error") or "未知原因"))
    for want in request.get("slots") or []:
        slot = str(want.get("slot") or "")
        if slot not in out:
            raise SnapshotError("槽位 %s 没有回执，确认卡没有发出。" % slot)
    for want in request.get("builds") or []:
        key = str(want.get("key") or "")
        if key not in built:
            raise SnapshotError("物品 %s 没有试造回执，确认卡没有发出。"
                                % _label(key))
    # merge 试造回执里的 `before`：那件物品**原有的附魔** `{id: 等级}`（新版 MC 插件才带）。
    # 计价与卡片要用它；带了附魔增删却没回报的，由 item_ops 拒掉
    before = {}
    for entry in result.get("builds") or []:
        key = str(entry.get("key") or "")
        if key.startswith("merge:") and entry.get("before") is not None:
            old = entry["before"]
            if not isinstance(old, dict):
                raise SnapshotError("试造回执里 %s 原有的附魔写法不对，确认卡没有发出。" % _label(key))
            before[key[6:]] = {IC.enchant_key(k): int(v) for k, v in old.items()}
    if before:
        out["_enchant_before"] = before
    return out


async def request_snapshot(plugin, server_id, steps, player, timeout=8.0) -> dict:
    """向 MC 要一份快照。超时/离线/构建失败都抛 SnapshotError。"""
    req = build_request(steps, player)
    req["type"] = "item_snapshot"
    req_id = uuid.uuid4().hex
    req["id"] = req_id
    fut = asyncio.get_running_loop().create_future()
    plugin._pending_snapshots[req_id] = fut
    if not await plugin.transport.send_to_mc(req, server_id):
        plugin._pending_snapshots.pop(req_id, None)
        raise SnapshotError("发给 MC 的请求没送出去（连接刚断？），确认卡没有发出。")
    try:
        result = await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        plugin._pending_snapshots.pop(req_id, None)
        raise SnapshotError("MC 服务器 %g 秒没有回应，确认卡没有发出。"
                            % timeout)
    return apply_result(req, result)


async def request_inventory(plugin, server_id, player: str, timeout=6.0) -> dict:
    """向 MC 要一份**整包清单**（所有非空槽位）→ `{槽位: {id, count, name, plain, components}}`。

    认物品、挑槽位用它（`item_ops.py`）。超时 / 离线 / 旧版 MC 插件都抛 `SnapshotError`。
    """
    req_id = uuid.uuid4().hex
    fut = asyncio.get_running_loop().create_future()
    plugin._pending_inventories[req_id] = fut
    if not await plugin.transport.send_to_mc(
            {"type": "inventory", "id": req_id, "player": player}, server_id):
        plugin._pending_inventories.pop(req_id, None)
        raise SnapshotError("发给 MC 的请求没送出去（连接刚断？），什么都没有执行。")
    try:
        result = await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        plugin._pending_inventories.pop(req_id, None)
        raise SnapshotError(
            "MC 服务器 %g 秒没有回话（MC 插件可能是旧版，不认识整包清单），"
            "什么都没有执行。" % timeout)
    return parse_inventory(player, result)


def parse_inventory(player: str, result: dict) -> dict:
    """把 `inventory_result` 回执行成查找表。离线 / MC 端报错 / 条目畸形都如实抛出。"""
    err = str(result.get("error") or "").strip()
    if err:
        raise SnapshotError(err)
    if not result.get("online"):
        raise SnapshotError("玩家 %s 不在线，什么都没有执行。" % player)
    out = {}
    for entry in result.get("items") or []:
        if not isinstance(entry, dict):
            continue
        slot = str(entry.get("slot") or "")
        item_id = str(entry.get("id") or "")
        count = entry.get("count")
        # 畸形条目跳过：宁可少认一件，不认错
        if not slot or not item_id or not isinstance(count, int) or count <= 0:
            continue
        out[slot] = {"id": item_id, "count": count,
                     "name": str(entry.get("name") or ""),
                     # 没说就当普通的：旧回执没有这个字段时不至于全被判成「分不清」
                     "plain": bool(entry.get("plain", True)),
                     "components": str(entry.get("components") or "")}
    return out
