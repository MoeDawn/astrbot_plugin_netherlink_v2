# -*- coding: utf-8 -*-
"""动作层的纯 CPU 开销与给模型的文本量。用法：py bench_actions.py old|new

量的是「AI 调一次工具，插件这边算完、发卡之前」的那段同步计算 —— 不含网络、不含 LLM。
两边各跑若干轮取最小值（最小值最接近纯计算成本，不受机器抖动影响）。
"""

from __future__ import annotations

import json
import pathlib
import sys
import time

ROOT = pathlib.Path(r"D:\eyf\astrbot&mc")
IMPL = sys.argv[1] if len(sys.argv) > 1 else "new"
ROUNDS = 7
N = 2000


def best(fn) -> float:
    """每轮跑 N 次，返回最快一轮的单次耗时（微秒）。"""
    fn()                      # 预热：注册表、正则、lazy 构建都在这一遍里做掉
    out = []
    for _ in range(ROUNDS):
        t0 = time.perf_counter()
        for _ in range(N):
            fn()
        out.append((time.perf_counter() - t0) / N * 1e6)
    return min(out)


def wire(name, description, parameters) -> int:
    return len(json.dumps({"name": name, "description": description,
                           "parameters": parameters}, ensure_ascii=False))


def run_old() -> dict:
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink" / "tests"))
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink"))
    import test_karma_integration as stubs

    stubs.install_stubs()
    import actions as A
    import action_tools

    acts = A.load_actions(str(ROOT / "astrbot_plugin_netherlink" / "actions.default.yaml"))
    by_name = {a.name: a for a in acts}
    texts = {a.name: wire(a.name, action_tools.build_description(a),
                          action_tools.build_parameters(a)) for a in acts}
    trade = by_name["trade_item"]
    fill = by_name["fill_item"]

    raw_trade = {
        "player": "Steve",
        "take": [{"slot": "inventory.13", "count": 8, "display_name": "绿宝石"}],
        "items": [{"id": "minecraft:heart_of_the_sea", "count": 1, "display_name": "海洋之心"}],
    }

    def trade_once():
        v = A.validate_params(trade, raw_trade)
        cost = A.resolve_karma(trade, v, None)
        A.expand_steps(trade, v)
        A.build_card(trade, v, cost)
        A.render_command(trade, v)

    # 旧设计里凭空给东西要 AI 自己报价（price 为负 = 消耗），这里替它填一个
    raw_fill = {"player": "Steve", "price": -16,
                "items": [{"id": "minecraft:diamond_sword", "count": 1, "display_name": "绝影",
                           "components": {"custom_name": {"text": "绝影", "color": "red"},
                                          "enchantments": {"minecraft:sharpness": 5}}}]}

    def fill_once():
        v = A.validate_params(fill, raw_fill)
        cost = A.resolve_karma(fill, v, None)
        A.expand_steps(fill, v)
        A.build_card(fill, v, cost)
        A.render_command(fill, v)

    t_read = best(lambda: A.load_actions(str(ROOT / "astrbot_plugin_netherlink" / "actions.default.yaml")))
    return {
        "impl": "old",
        "tools": len(acts),
        "text_total": sum(texts.values()),
        "text_each": texts,
        "us_per_trade": best(trade_once),
        "us_per_give": best(fill_once),
        "us_read_catalog_once": t_read,
    }


def run_new() -> dict:
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink_v2" / "tests"))
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink_v2"))
    import stubs

    stubs.install_stubs()
    import defaults
    import item_ops
    import mc_tools
    import pricing

    get = defaults.PROMPT_SPEC_BY_ID
    table = pricing.parse_price_table(defaults.DEFAULT_ITEM_PRICE_TABLE)
    line = "价目表(表内以表为准):" + pricing.render_price_table(table)
    texts = {}
    for tool in mc_tools.build_tools(None):
        spec = mc_tools.spec_of(tool.name)
        desc, param_descs = mc_tools.tool_texts(spec, lambda pid: get[pid]["default"])
        mc_tools.apply_tool_texts(tool, desc, param_descs, line)
        texts[tool.name] = wire(tool.name, tool.description, tool.parameters)

    # 一份 30 格的背包：足够让挑槽位真的去排序、去凑数
    inv = {"weapon.mainhand": {"id": "minecraft:diamond_sword", "count": 1, "name": "绝影",
                               "plain": False, "components": 'custom_name="绝影"'}}
    for i in range(9):
        inv["hotbar.%d" % i] = {"id": "minecraft:cobblestone", "count": 64, "name": "",
                                "plain": True, "components": ""}
    inv["inventory.9"] = {"id": "minecraft:emerald", "count": 3, "name": "", "plain": True,
                          "components": ""}
    inv["inventory.10"] = {"id": "minecraft:emerald", "count": 11, "name": "", "plain": True,
                          "components": ""}
    for i in range(11, 36):
        inv["inventory.%d" % i] = {"id": "minecraft:dirt", "count": 64, "name": "",
                                   "plain": True, "components": ""}
    inv["weapon.offhand"] = {"id": "minecraft:shield", "count": 1, "name": "", "plain": True,
                             "components": ""}
    inv["armor.head"] = {"id": "minecraft:diamond_helmet", "count": 1, "name": "", "plain": False,
                         "components": ""}

    raw_trade = {
        "player": "Steve",
        "take": [{"id": "minecraft:emerald", "count": 8, "display_name": "绿宝石"}],
        "give": [{"id": "minecraft:heart_of_the_sea", "count": 1, "display_name": "海洋之心"}],
    }

    def trade_once():
        v = mc_tools.validate_trade(raw_trade)
        left = {slot: e["count"] for slot, e in inv.items()}
        out = []
        for want in v["take"]:
            out += item_ops.select_take(want, inv, left)
        v["take"] = out
        v["modify"] = []
        mc_tools.no_slot_overlap(v["take"], v["modify"])
        steps = mc_tools.give_steps(v["give"]) + mc_tools.modify_steps(v["modify"])
        cost = pricing.trade_cost(table, v["give"], v["modify"], v["take"])
        mc_tools.trade_steps(v["take"], v["modify"], v["give"])
        mc_tools.trade_card(v, cost)
        mc_tools.segments_text(mc_tools.trade_segments(v["take"], v["give"], v["modify"], cost))

    raw_give = {
        "player": "Steve",
        "give": [{"id": "minecraft:diamond_sword", "count": 1, "display_name": "绝影",
                  "components": {"custom_name": {"text": "绝影", "color": "red"},
                                 "enchantments": {"minecraft:sharpness": 5}}}],
    }

    def give_once():
        v = mc_tools.validate_trade(raw_give)
        cost = pricing.trade_cost(table, v["give"], [], [])
        mc_tools.trade_steps([], [], v["give"])
        mc_tools.trade_card(v, cost)

    raw_gift = {"player": "Steve", "decision": "accept", "delta": 3, "message": "勉为其难收下这份心意吧"}

    def gift_once():
        v = mc_tools.validate_gift(raw_gift)
        left = {slot: e["count"] for slot, e in inv.items()}
        v["items"] = item_ops.select_take(dict(item_ops.HAND_WANT), inv, left)
        mc_tools.take_steps(v["items"])
        mc_tools.segments_text(mc_tools.gift_segments(v["items"]))

    return {
        "impl": "new",
        "tools": len(texts),
        "text_total": sum(texts.values()),
        "text_each": texts,
        "us_per_trade": best(trade_once),
        "us_per_give": best(give_once),
        "us_per_gift": best(gift_once),
    }


if __name__ == "__main__":
    print(json.dumps(run_old() if IMPL == "old" else run_new(), ensure_ascii=False, indent=1))
