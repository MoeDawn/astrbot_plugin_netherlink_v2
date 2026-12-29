# -*- coding: utf-8 -*-
"""协议层数据类。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CmdResult:
    """一次控制台指令执行的结局。

    ok=False 表示服务器明确回了失败（必须退费）；ok=True + output=""
    表示执行成功只是没输出；None 表示没有回执。
    """

    ok: bool
    output: str


@dataclass
class McConn:
    """一台已握手 MC 服务器的连接。"""

    ws: object
    port: int
    reported_name: str
    features: tuple = ()       # hello 帧里声明的可选能力（如 "enchant_merge"）；旧版插件没有

    @property
    def closed(self) -> bool:
        try:
            return bool(getattr(self.ws, "closed", True))
        except Exception:
            return True
