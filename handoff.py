# -*- coding: utf-8 -*-
"""交接条：插件卸载时记下「当时哪些 MC 服务器在线」，给下一个实例看。

为什么要有它（2026-12-28）：面板保存配置后 AstrBot 会把整个插件卸载重建（新配置只有重载才
生效），MC 端断开后约 3 秒就自己连回来。卸载那一侧认得「正在卸载」——
`Dispatcher.schedule_offline_broadcast` 看到 `_terminating` 直接返回，不播「已断开」；可连上
那一侧不认得：防抖只看「这台服的下线确认任务还在等」，那张表是新实例 `__init__` 里新建的，
是空的，于是照播「已连接」。群友看到的便是「什么都没发生，机器人却说服务器已连接」。

为什么落盘而不是放内存：热重载会重新导入插件模块，内存里的标记不保证活得过重载；
AstrBot 整个重启更是什么都不剩。文件就几十字节，卸载时写一次、启动时读一次。

⚠️ 这张条只回答一个问题：「这台服在卸载那一刻是不是连着的」。它**不**决定要不要播——
决定在 `Dispatcher.broadcast_server_status`（宽限期、播过「已断开」就划掉，都在那儿）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


def handoff_path(data_dir: Path) -> Path:
    """`<插件数据根>/netherlink/handoff.json`（与 audit.jsonl 同一层）。

    ⚠️ `data_dir` 是**插件数据根**（`get_astrbot_plugin_data_path()` 的返回值），
    不是 `netherlink/` 那一层——本函数自己拼，与 `audit.audit_path` 同一个约定。
    """
    return Path(data_dir) / "netherlink" / "handoff.json"


def write_handoff(path: Path, servers) -> bool:
    """卸载前调用：记下当时在线的服务器。返回是否写了文件。

    没人在连就**不写**，并把上一张条删掉——这张条永远只描述「最近一次卸载」，
    留着旧的会让下一次启动对着一张过期的名单做判断。

    写不进去（目录只读、磁盘满……）返回 False，不抛：卸载路径上多播一句「已连接」
    比卸载失败轻得多。先写临时文件再 `os.replace`，崩在半路也不会留下半个 JSON。
    """
    path = Path(path)
    names = sorted({str(s) for s in (servers or ()) if str(s).strip()})
    try:
        if not names:
            try:
                path.unlink()
            except OSError:
                pass
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"t": time.time(), "servers": names}, ensure_ascii=False) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as f:
            f.write(data.encode("utf-8"))
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def read_handoff(path: Path) -> dict:
    """启动时读回 `{服务器: 卸载时刻}`。

    文件不在、坏了、形状不对、时间戳不合理 → 空表：行为与没有这张条时完全一样
    （该播的照播），绝不因为一张坏条目把播报弄哑。
    """
    try:
        obj = json.loads(Path(path).read_bytes().decode("utf-8", errors="replace"))
        t = float(obj["t"])
        names = obj["servers"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}
    if not isinstance(names, list) or not (t > 0.0 and t < float("inf")):
        return {}
    return {str(s): t for s in names if str(s).strip()}
