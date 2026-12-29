# -*- coding: utf-8 -*-
"""新旧实现热路径基准。用法：py bench_core.py old|new"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import time

ROOT = pathlib.Path(r"D:\eyf\astrbot&mc")
IMPL = sys.argv[1] if len(sys.argv) > 1 else "new"

if IMPL == "old":
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink" / "tests"))
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink"))
    import test_karma_integration as stubs

    stubs.install_stubs()
    tmp = tempfile.mkdtemp(prefix="nl-old-")
    stubs._DATA_ROOT["path"] = tmp
else:
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink_v2" / "tests"))
    sys.path.insert(0, str(ROOT / "astrbot_plugin_netherlink_v2"))
    import stubs

    stubs.install_stubs()
    tmp = tempfile.mkdtemp(prefix="nl-new-")
    stubs._DATA_ROOT["path"] = tmp

import main  # noqa: E402

if IMPL == "old":
    # 旧版 transport 在模块层绑定了 MessageChain；测试替身不是一个可调用类，
    # 换成最小实现，保证基准真的走到 5 次 send_message。
    import nl_transport

    class _MC:
        def __init__(self, chain=None):
            self.chain = list(chain or [])

        @classmethod
        def message(cls, text):
            return cls([text])

    nl_transport.MessageChain = _MC


class Cfg(dict):
    def save_config(self):
        pass


async def bench() -> dict:
    p = main.NetherLinkPlugin(None, Cfg())
    result = {"impl": IMPL}

    # 1) 好感写入。新实现把落盘推迟合并，所以必须把收尾的 flush 一起计时——
    #    只计 add 不计 flush 等于拿「还没落盘」去比「已经落盘」。
    n = 100
    t0 = time.perf_counter()
    for i in range(n):
        await p.karma.add("qq:%d" % i, 1)
    result["karma_add_ms"] = (time.perf_counter() - t0) * 1000
    t1 = time.perf_counter()
    if IMPL == "new":
        await p.karma.flush()
    result["karma_flush_ms"] = (time.perf_counter() - t1) * 1000
    result["karma_total_ms"] = result["karma_add_ms"] + result["karma_flush_ms"]
    result["karma_per_op_ms"] = result["karma_total_ms"] / n

    # 2) 审计追加（旧实现每条都读全文件裁剪；新实现内存缓冲）
    import audit as audit_mod

    t0 = time.perf_counter()
    if IMPL == "old":
        for i in range(200):
            audit_mod.append_audit(p._audit_path, {"event": "x", "i": i})
        result["audit_append_ms"] = (time.perf_counter() - t0) * 1000
        result["audit_total_ms"] = result["audit_append_ms"]
    else:
        for i in range(200):
            p.audit_log.append({"event": "x", "i": i})
        result["audit_append_ms"] = (time.perf_counter() - t0) * 1000
        t1 = time.perf_counter()
        await p.audit_log.flush()
        result["audit_flush_ms"] = (time.perf_counter() - t1) * 1000
        result["audit_total_ms"] = result["audit_append_ms"] + result["audit_flush_ms"]

    # 3) 工具层准备。旧实现 = 读目录 + YAML 解析（注册时做一次）；v2 第五轮起没有目录，
    #    对应的是「造 7 个工具」（注册 / 热重载时做）。两边不是同一件事，只各自看量级。
    if IMPL == "old":
        import actions as acts

        p.actions.ensure_actions_file(p.actions.actions_path())
        t0 = time.perf_counter()
        for _ in range(200):
            acts.load_actions(str(p.actions.actions_path()))
        result["actions_total_ms"] = (time.perf_counter() - t0) * 1000
    else:
        import mc_tools

        t0 = time.perf_counter()
        for _ in range(200):
            mc_tools.build_tools(None)
        result["tools_build_ms"] = (time.perf_counter() - t0) * 1000

    # 4) 5 个群扇出（旧实现逐个 await；新实现 gather 并行）
    class Ctx:
        async def send_message(self, umo, chain):
            await asyncio.sleep(0.005)
            return True

    p.context = Ctx()
    if IMPL == "old":
        p.group_names = {str(i): str(i) for i in range(5)}
        p._resolve_qq_platform_id = lambda: "bot"
    else:
        p.settings.group_names = {str(i): str(i) for i in range(5)}
        p._resolve_qq_platform_id = lambda: "bot"
    t0 = time.perf_counter()
    for _ in range(20):
        await p.transport.broadcast("hi")
    result["broadcast_total_ms"] = (time.perf_counter() - t0) * 1000

    await p.terminate()
    return result


if __name__ == "__main__":
    print(json.dumps(asyncio.run(bench()), ensure_ascii=False))
