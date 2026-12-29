# -*- coding: utf-8 -*-
"""好感度服务：读无锁、写合并落盘。

旧实现每次 `add` 都同步写 karma.json + `config.save_config()`，并持有
asyncio.Lock 连读也要抢；AI 每轮对话查询好感、每次指令扣费都会撞上。
现在：

* `get` 无锁（单键 dict 读取在 GIL 下原子），不再阻塞并发对话；
* `add` 只在写路径持锁，改完内存立刻返回，落盘交给 `Persistence`
  合并调度（同一时刻最多一个待写任务）；
* `flush()` 供面板显式操作与卸载时等待真正落盘。
"""

from __future__ import annotations

import asyncio
import json

from astrbot.api import logger

try:
    from . import binding_flow, bindings
    from .karma import (
        KARMA_MAX_RECORDS,
        clamp_value,
        evict_oldest,
        karma_identity_key,
        merge_records,
    )
    from .nl_config import config_get, config_set
except ImportError:  # 插件以顶层模块方式加载时
    import binding_flow
    import bindings
    from karma import (
        KARMA_MAX_RECORDS,
        clamp_value,
        evict_oldest,
        karma_identity_key,
        merge_records,
    )
    from nl_config import config_get, config_set


class _KarmaView:
    """面板/旧调用方兼容的只读视图（`karma.store.snapshot()`）。"""

    def __init__(self, service: "KarmaService") -> None:
        self._service = service

    def snapshot(self) -> dict:
        return self._service.snapshot()

    @property
    def _path(self):
        return self._service.path


class KarmaService:
    """好感域运行时状态。"""

    def __init__(self, settings, config, persist) -> None:
        self.settings = settings
        self.config = config
        self.persist = persist
        self.karma_min = settings.karma_min
        self.karma_max = settings.karma_max
        self.karma_initial = settings.karma_initial
        self.log_karma_changes = settings.log_karma_changes
        self.path = settings.karma_path
        self.lock = asyncio.Lock()
        self.store = _KarmaView(self)
        self.degraded = False
        # 记录变了之后的异步通知 `(键, 新值)`；插件用它把好感推给 MC 端。None = 不通知
        self.on_change = None

        # 只读配置项（`karma_records` 是唯一权威来源）；读不出来进入降级态。
        try:
            self._records = merge_records(
                {}, self._parse_config_records(), self.karma_min, self.karma_max
            )
        except Exception as e:
            logger.error(
                f"NetherLink: 好感度记录加载失败（配置项不可读）: {e}"
            )
            self._records = {}
            self.degraded = True

    # ------------------------------------------------------------------
    def _parse_config_records(self) -> dict:
        """解析 `karma_records`（JSON 文本或 dict）。

        🔴 「有内容但读不出来」一律抛异常，绝不与空配置混为一谈——
        坏 JSON 被当成空表会在下一次写回时清掉管理员手填的记录。
        """
        raw = config_get(self.config, "karma_records", {})
        if isinstance(raw, dict):
            return dict(raw)
        if raw is None:
            return {}
        text = str(raw).strip()
        if text in ("", "{}"):
            return {}
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError(
                f"karma_records 必须是 JSON 对象，实际是 {type(parsed).__name__}"
            )
        return parsed

    def config_has_records(self) -> bool:
        """配置项里有没有记录；读不出来时当作有（fail-safe）。"""
        try:
            return bool(self._parse_config_records())
        except Exception:
            return True

    # ------------------------------------------------------------------
    def get(self, key: str) -> int:
        """读取好感值（无锁、无副作用）。"""
        rec = self._records.get(key)
        if isinstance(rec, dict):
            rec = rec.get("value")
        if isinstance(rec, bool) or not isinstance(rec, (int, float)):
            return self.karma_initial
        try:
            return clamp_value(rec, self.karma_min, self.karma_max)
        except (TypeError, ValueError, OverflowError):
            return self.karma_initial

    async def add(self, key: str, delta: int, origin: str = "") -> tuple:
        """增减好感；内存立刻生效，落盘合并调度。数值变了才通知 `on_change`（在锁外）。"""
        old, new, moved = await self._add(key, delta, origin)
        if moved:
            await self._notify(key, new)
        return old, new

    async def _notify(self, key: str, new: int) -> None:
        if self.on_change is None:
            return
        try:
            await self.on_change(key, new)
        except Exception as e:
            logger.warning(f"NetherLink: 好感变化通知失败（忽略）: {e}")

    async def _add(self, key: str, delta: int, origin: str) -> tuple:
        async with self.lock:
            old = self.get(key)
            if not delta:
                return old, old, False
            new = clamp_value(old + int(delta), self.karma_min, self.karma_max)
            self._records[key] = new
            self._records, dropped = evict_oldest(
                self._records, KARMA_MAX_RECORDS
            )
            if dropped:
                logger.warning(
                    f"NetherLink: 好感度记录已达上限 {KARMA_MAX_RECORDS} 条，"
                    f"按好感值从低到高淘汰 {len(dropped)} 条: {dropped}"
                )
            self._schedule_persist()
            if origin and self.log_karma_changes:
                logger.info(
                    f"NetherLink: [{origin}] {key} 好感 {old} → {new}"
                    f"（{int(delta):+d}，范围 {self.karma_min}~{self.karma_max}）"
                )
            return old, new, old != new

    def _schedule_persist(self) -> None:
        """内存快照 + 延迟写 karma.json + 延迟 save_config。"""
        snapshot = dict(self._records)
        self.persist.write_json(
            "karma:file", self.path, snapshot, delay=0.2
        )
        try:
            config_set(
                self.config, "karma_records",
                json.dumps(snapshot, ensure_ascii=False),
            )
        except Exception as e:
            logger.error(f"NetherLink: 写回 karma_records 配置失败: {e}")
            return
        self.persist.save_config(self.config, delay=0.25)

    # ------------------------------------------------------------------
    async def set(self, key: str, target: int) -> tuple:
        """把某键设成目标值。降级态拒绝。"""
        if self.degraded:
            logger.error(
                f"NetherLink: 好感记录处于降级态，拒绝设置 {key} —— "
                f"写回会清掉管理员手填的 karma_records"
            )
            return "degraded", None, None
        current = self.get(key)
        old, new = await self.add(key, int(target) - int(current))
        return "set", old, new

    def write_config(self) -> bool:
        """无条件写回配置项（面板显式删除用）。"""
        if self.degraded:
            logger.error(
                "NetherLink: 好感记录处于降级态，跳过显式写回配置，"
                "以免清空管理员手填的 karma_records"
            )
            return False
        try:
            snapshot = dict(self._records)
            config_set(
                self.config, "karma_records",
                json.dumps(snapshot, ensure_ascii=False),
            )
            self.persist.save_config(self.config, delay=0.0)
            return True
        except Exception as e:
            logger.error(f"NetherLink: 显式写回 karma_records 配置失败: {e}")
            return False

    async def delete(self, key: str) -> tuple:
        """删除一个好感键。降级态拒绝；返回 (结果, 旧值)。删掉了就通知 `on_change`。"""
        result, old = await self._delete(key)
        if result == "deleted":
            await self._notify(key, self.get(key))
        return result, old

    async def _delete(self, key: str) -> tuple:
        async with self.lock:
            if self.degraded:
                logger.error(
                    f"NetherLink: 好感记录处于降级态，拒绝删除 {key} —— "
                    f"写回会清掉管理员手填的 karma_records"
                )
                return "degraded", None
            if key not in self._records:
                return "missing", None
            old = self.get(key)
            del self._records[key]
            self.persist.write_json(
                "karma:file", self.path, dict(self._records), delay=0.2
            )
            if not self.write_config():
                logger.error(
                    f"NetherLink: 好感记录 {key} 已从内存删除，但写回配置项失败 —— "
                    f"重启后它会从配置项回来"
                )
                return "write_failed", old
            return "deleted", old

    async def migrate(self) -> tuple:
        """把已绑定玩家的 mc: 好感并入 qq:<QQ>。"""
        async with self.lock:
            if self.degraded:
                logger.error(
                    "NetherLink: 好感记录处于降级态，拒绝迁移 —— "
                    "写回会清掉管理员手填的 karma_records"
                )
                return "degraded", [], []
            snapshot = dict(self._records)
            plan = binding_flow.plan_migration(
                self._bindings_table(), snapshot,
                self.karma_min, self.karma_max,
            )
            if not plan:
                return "nothing", [], []
            consumed = binding_flow.migrated_keys(
                self._bindings_table(), snapshot
            )
            changes = []
            table = self._bindings_table()
            for qq_key in sorted(plan):
                qq = qq_key[len("qq:"):]
                players = [
                    k[3:] for k in consumed
                    if bindings.lookup(table, k[3:]) == qq
                ]
                changes.append({
                    "key": qq_key,
                    "qq": qq,
                    "old": self.get(qq_key),
                    "value": plan[qq_key],
                    "players": players,
                    "removed": ["mc:%s" % p for p in players],
                })
            warnings = []
            for qq_key in sorted(plan):
                current = self.get(qq_key)
                try:
                    self._records[qq_key] = clamp_value(
                        int(plan[qq_key]), self.karma_min, self.karma_max
                    )
                except Exception as e:
                    warnings.append("镜像写入失败：%s" % qq_key)
                    logger.error(f"NetherLink: 迁移写 {qq_key} 失败: {e}")
            for mc_key in consumed:
                self._records.pop(mc_key, None)
            self.persist.write_json(
                "karma:file", self.path, dict(self._records), delay=0.2
            )
            if not self.write_config():
                logger.error(
                    "NetherLink: 好感迁移已改内存，但写回 karma_records 失败 —— "
                    "重启后会回落到迁移前的状态，请修好后重启再试"
                )
                return "write_failed", changes, warnings
            logger.info(
                f"NetherLink: 好感迁移完成 —— {len(plan)} 个 qq: 键、"
                f"{len(consumed)} 条 mc: 记录并入"
            )
            return "migrated", changes, warnings

    def _bindings_table(self) -> dict:
        """取绑定表（由主插件注入，避免循环依赖）。"""
        getter = getattr(self, "_table_getter", None)
        return getter() if getter else {}

    def bind_table(self, getter) -> None:
        """注入绑定表读取函数。"""
        self._table_getter = getter

    def sync_to_config(self) -> None:
        """把快照写回配置项（内部记账用）。"""
        if self.degraded:
            return
        try:
            snapshot = dict(self._records)
            if not snapshot and self.config_has_records():
                logger.error(
                    "NetherLink: 好感快照为空但配置项有记录，跳过写回以免清空"
                )
                return
            config_set(
                self.config, "karma_records",
                json.dumps(snapshot, ensure_ascii=False),
            )
            self.persist.save_config(self.config, delay=0.25)
        except Exception as e:
            logger.error(f"NetherLink: 写回 karma_records 配置失败: {e}")

    def snapshot(self) -> dict:
        return dict(self._records)

    def identity_key(self, source: str, initiator: str, qq: str) -> str:
        """好感身份键的唯一入口。"""
        return karma_identity_key(
            source, initiator, qq, self._bindings_table()
        )

    async def flush(self) -> None:
        await self.persist.flush()
