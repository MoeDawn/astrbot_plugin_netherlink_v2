# -*- coding: utf-8 -*-
"""数据目录：旧目录 → 新目录的一次性迁移。

AstrBot 的约定是持久化数据放在 `data/plugin_data/<插件名>/`（2026-12-29 v0.0.2 市场审核未通过，
理由就是这一条）。此前写的是 `data/plugin_data/netherlink/`，还与旧版插件共用一个目录。

升级后**第一次启动**：新目录里一个数据文件都没有、旧目录里有，就把这几个文件复制过去。
* 复制不是移动：旧目录原样留着（不删用户的文件；旧版插件可能还要它），日志里说一声可以手动删；
* 只做一次：新目录里只要有其中一个文件，就再也不看旧目录；
* 哪一个文件复制失败就跳过那一个，不抛——迁移失败不该让插件起不来。

本模块只依赖标准库，不 import astrbot；调用方是 `main.NetherLinkPlugin._migrate_legacy_data`，
必须在任何东西读写数据文件**之前**调（PromptStore / AuditLog / BindingService 构造时会读）。
"""

from __future__ import annotations

import shutil
from pathlib import Path

# 旧目录名（v0.0.2 及之前）；新目录名就是插件 ID（`settings.PLUGIN_NAME`），不在这里重复
LEGACY_DIR_NAME = "netherlink"

# 会迁的文件：好感镜像、绑定表、文案存档、指令审计、交接条（交接条只有重载 / 重启后 120 秒内才有意义，
# 带过去无害：升级就是一次重载）
DATA_FILES = ("karma.json", "bindings.json", "prompts.json", "audit.jsonl", "handoff.json")


def migrate_legacy_data(new_dir: Path, old_dir: Path) -> list:
    """旧目录里有、新目录里一个都没有 → 复制过去。返回复制成功的文件名（没得迁返回空表）。

    任何一步出错都只影响那一个文件，不抛。
    """
    new_dir, old_dir = Path(new_dir), Path(old_dir)
    if new_dir == old_dir or not old_dir.is_dir():
        return []
    # 新目录里已经有任何一个数据文件 = 早就迁过（或是全新安装写过东西），不再碰旧目录
    if any((new_dir / name).exists() for name in DATA_FILES):
        return []
    present = [name for name in DATA_FILES if (old_dir / name).is_file()]
    if not present:
        return []
    moved = []
    for name in present:
        try:
            new_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old_dir / name, new_dir / name)
        except OSError:
            continue
        moved.append(name)
    return moved
