# -*- coding: utf-8 -*-
"""异步持久化与审计缓冲。

设计目标：**事件循环上不做同步磁盘 I/O**。

旧实现里每次好感变化都会同步执行两次落盘（karma.json + AstrBot 的
`save_config()`），每次审计追加还会把整个 audit.jsonl 读一遍做裁剪；
这些都在事件循环上，单次几毫秒到几十毫秒，高并发时会把 WS 收发、
LLM 回复、QQ 推送一起拖住。

本模块提供：

* `Persistence` —— 单线程 IO 执行器 + 按键合并（debounce）的落盘调度；
  同一时刻同一类数据最多只有一个待写任务，崩溃/卸载时 `flush()` 等待
  全部落盘。
* `AuditLog` —— 内存环形缓冲 + 后台批量追加；裁剪只在行数超过
  「上限 + 余量」时做一次，不再每条记录全文件重写。

⚠️ 所有写盘都在**同一个**后台线程串行执行，天然避免同一文件并发写。
"""

from __future__ import annotations

import asyncio
import collections
import functools
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from astrbot.api import logger

try:
    from . import audit as audit_mod
except ImportError:  # 插件以顶层模块方式加载时
    import audit as audit_mod


def write_json_atomic(path: Path, payload) -> None:
    """原子写 JSON（后台线程里调用）。临时文件 + os.replace。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(data)
    os.replace(tmp, path)


class Persistence:
    """单线程后台 IO + 合并调度。

    `schedule(key, delay, fn)`：同一个 key 只保留最后一次；到期后在
    IO 线程执行 `fn`。`flush()` 取消所有未到期的定时器，立即执行并等待。
    """

    def __init__(self) -> None:
        self._loop = asyncio.get_event_loop()
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="NetherLink-IO"
        )
        self._pending: set = set()
        self._timers: dict = {}
        self._dirty: dict = {}
        self._closed = False
        self._flush_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    def run(self, fn, *args):
        """把一个阻塞函数丢到 IO 线程；返回 Future（通常不需要 await）。"""
        if self._closed:
            return None
        try:
            fut = self._loop.run_in_executor(
                self._executor, functools.partial(fn, *args)
            )
        except RuntimeError:
            return None
        self._pending.add(fut)
        fut.add_done_callback(self._on_done)
        return fut

    def _on_done(self, fut) -> None:
        self._pending.discard(fut)
        try:
            exc = fut.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.error(f"NetherLink: 后台落盘失败（已忽略）: {exc}")

    def schedule(self, key: str, delay: float, fn, *args,
                 on_loop: bool = False) -> None:
        """合并同一 key 的落盘：只保留最后一次。

        `on_loop=False`：到期后交给 IO 线程；`on_loop=True`：到期后在事件循环上
        直接调用（`save_config` 的两种写法都必须留在循环线程上）。
        """
        if self._closed:
            return
        old = self._timers.pop(key, None)
        if old is not None:
            old.cancel()
        self._dirty[key] = (fn, args, on_loop)
        self._timers[key] = self._loop.call_later(
            max(0.0, float(delay)), self._run_scheduled, key
        )

    def _run_scheduled(self, key: str) -> None:
        self._timers.pop(key, None)
        item = self._dirty.pop(key, None)
        if item is not None:
            self._dispatch(item)

    def _dispatch(self, item) -> None:
        fn, args, on_loop = item
        if not on_loop:
            self.run(fn, *args)
            return
        try:
            fn(*args)
        except Exception as e:
            logger.error(f"NetherLink: 事件循环上的写回失败（已忽略）: {e}")

    def write_json(self, key: str, path: Path, payload, delay: float = 0.2) -> None:
        """延迟写一个 JSON 文件（同一 key 合并）。payload 应是可丢弃的快照。"""
        if isinstance(payload, dict):
            payload = dict(payload)
        self.schedule(key, delay, write_json_atomic, Path(path), payload)

    def save_config(self, config, delay: float = 0.25) -> None:
        """延迟写回 AstrBot 配置。

        新框架带 `save_config_async`：到期后在事件循环上起一个任务去 await 它，
        任务记进 `_pending`，`flush()` 会等它写完。
        没有它的旧框架：`save_config()` 的实现没核实过，回到事件循环上同步调用——
        同一个线程上的两次同步写天然串行；放到别的线程，WebUI 保存配置与这里
        各写各的，配置文件可能被写坏。
        """
        if self._closed:
            return
        async_save = getattr(config, "save_config_async", None)
        if callable(async_save):
            self.schedule("astrbot:config", delay, self._save_config_async,
                          async_save, on_loop=True)
        else:
            self.schedule("astrbot:config", delay, config.save_config, on_loop=True)

    def _save_config_async(self, async_save) -> None:
        """事件循环上：起任务 await 官方的异步写回，并纳入 flush() 的等待范围。"""
        task = asyncio.ensure_future(async_save())
        self._pending.add(task)
        task.add_done_callback(self._on_done)


    async def flush(self) -> None:
        """等待所有未落盘的数据写完（卸载/面板显式操作前调用）。"""
        async with self._flush_lock:
            for handle in list(self._timers.values()):
                handle.cancel()
            self._timers.clear()
            dirty = list(self._dirty.values())
            self._dirty.clear()
            for item in dirty:
                self._dispatch(item)
            pending = [f for f in list(self._pending) if not f.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def close(self) -> None:
        self._closed = True
        for handle in list(self._timers.values()):
            handle.cancel()
        self._timers.clear()
        self._dirty.clear()
        self._executor.shutdown(wait=False)


class AuditLog:
    """审计日志：内存最近 N 条 + 后台批量追加。

    * `append()` 只做一次 json.dumps + 入队，微秒级；
    * 后台线程按批 append，行数超过 `max_entries + margin` 才裁剪一次；
    * `read()` 从内存环形缓冲读，面板不再碰磁盘。
    """

    MARGIN = 200

    def __init__(self, path: Path, max_entries: int, persist: Persistence,
                 flush_delay: float = 0.15) -> None:
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self.persist = persist
        self.flush_delay = flush_delay
        self._recent = collections.deque(maxlen=self.max_entries)
        self._buf: list = []
        self._timer = None
        self._disk_lines = 0
        self._load_existing()

    def _load_existing(self) -> None:
        """启动时读入最近 N 条，供面板在重启后立刻可见。"""
        try:
            if self.path.exists():
                raw = self.path.read_bytes()
                self._disk_lines = len(
                    [ln for ln in raw.split(b"\n") if ln.strip()]
                )
            # 按时间顺序（旧 → 新）入队，与运行期 append 的方向一致：`read()` 靠反转得出「新的在前」。
            # 以前照 read_audit 的「新的在前」原样塞，重启后旧记录那一段就正好反过来
            # （2026-12-28 真机截图：重启后表里旧的在前，新记录接在后面又是新的在前）。
            for rec in reversed(audit_mod.read_audit(self.path, self.max_entries)):
                self._recent.append(rec)
        except Exception as e:
            logger.warning(f"NetherLink: 读取审计日志失败（忽略）: {e}")

    def append(self, record: dict) -> None:
        """追加一条记录（不阻塞）。"""
        try:
            line = json.dumps(
                record, ensure_ascii=False, separators=(",", ":")
            ) + "\n"
        except Exception as e:
            logger.warning(f"NetherLink: 审计记录序列化失败（忽略）: {e}")
            return
        self._buf.append(line)
        self._recent.append(record)
        self._schedule()

    def _schedule(self) -> None:
        if self._timer is not None:
            return
        loop = asyncio.get_event_loop()
        self._timer = loop.call_later(self.flush_delay, self._flush_now)

    def _flush_now(self) -> None:
        self._timer = None
        if not self._buf:
            return
        data = "".join(self._buf).encode("utf-8")
        self._buf.clear()
        self.persist.run(self._write_batch, data)

    def _write_batch(self, data: bytes) -> None:
        """后台线程：追加 + 必要时裁剪。

        ⚠️ `_disk_lines` 只在本方法与 `_load_existing` 里读写，而
        `_load_existing` 只在构造期（事件循环）执行；两者不会并发。
        """
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as f:
            f.write(data)
        self._disk_lines += data.count(b"\n")
        if self._disk_lines <= self.max_entries + self.MARGIN:
            return
        # 裁剪：按字节处理，坏字节原样带过（见 audit._trim 的说明）。
        try:
            raw = path.read_bytes()
            keep = [ln for ln in raw.split(b"\n") if ln.strip()]
            keep = keep[-self.max_entries:]
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "wb") as f:
                f.write(b"\n".join(keep) + b"\n")
            os.replace(tmp, path)
            self._disk_lines = len(keep)
        except OSError:
            pass

    async def flush(self) -> None:
        """把缓冲写盘（面板读取/卸载前调用）。"""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._flush_now()
        await self.persist.flush()

    def read(self, limit: int = 100) -> list:
        """最近 limit 条，新的在前（内存，不碰盘）。"""
        if limit <= 0:
            return []
        out = list(self._recent)
        out.reverse()
        return out[:limit]

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._flush_now()
