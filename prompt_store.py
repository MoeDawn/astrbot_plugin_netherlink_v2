# -*- coding: utf-8 -*-
"""提示词与消息模板的统一存储。

* 默认值只有 `defaults.PROMPT_SPECS` 一份。
* 改动落在 data/plugin_data/netherlink/prompts.json（原子写）。
* 保存后立即生效：模板表原地刷新、工具描述重装，下一轮对话就读到新文本。
* 价目表（`item_price_table`）保存时逐行校验，必须有一行「*=数字」。
"""

from __future__ import annotations

import json
from pathlib import Path

from astrbot.api import logger

try:
    from . import defaults, pricing
    from .nl_prompt import _fill_placeholders
except ImportError:  # 插件以顶层模块方式加载时
    import defaults
    import pricing
    from nl_prompt import _fill_placeholders

PRICE_TABLE_ID = "item_price_table"

# 面板预览用的示例值
SAMPLE_VALUES = {
    "server": "生存服", "bot": "ai", "player": "Steve", "text": "大家好",
    "message": "Steve 被苦力怕炸死了", "group": "水群", "sender": "Alex",
    "code": "482913", "qq": "123456", "qq_name": "小明", "ttl": "5 分钟",
    "cost": 12, "items": "⌜钻石⌝ ×3", "delta": "+3", "say": "勉为其难收下这份心意吧",
    "summary": "获得 ⌜钻石剑⌝ ×1,花费 3 好感", "target": "最近的村庄(1234 -567)",
    "effect": "夜视", "duration": "10 分钟",
    "price_table": "价目表(表内以表为准): diamond=3, golden_apple=3, …, *=3",
    "identity": "Steve", "is_admin": "是管理员.", "binding": "",
    "karma_min": -50, "karma_max": 200, "karma_initial": 20,
    "advancement": "获得木头",
}


class PromptValidationError(ValueError):
    """文案不合法；`str(e)` 是给面板用户看的原因。"""


def normalize_prompt(text) -> str:
    """统一行尾、去掉首尾空行；其余原样保留（模板首尾的空格可能是有意的）。"""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def validate_prompt(spec: dict, text) -> str:
    """校验一条文案，返回可保存的文本；不合法抛 PromptValidationError。"""
    clean = normalize_prompt(text)
    if not clean.strip():
        raise PromptValidationError("内容不能为空;要恢复默认请点「恢复默认」")
    tag = spec["tag"]
    if tag and ("<%s>" % tag not in clean or "</%s>" % tag not in clean):
        raise PromptValidationError(
            "必须保留 <%s>…</%s> 标签(注入与去重靠它识别)" % (tag, tag)
        )
    missing = [ph for ph in spec["required"] if ph not in clean]
    if missing:
        raise PromptValidationError("必须保留占位符: %s" % " ".join(missing))
    if spec["id"] == "template_bind_hint" and clean.lstrip().startswith("["):
        # 以 [ 开头却不是 JSON 数组时，运行期会静默退回纯文本路径——在保存这步就拦下。
        try:
            doc = json.loads(clean)
        except ValueError as e:
            raise PromptValidationError(
                "以 [ 开头但不是合法 JSON: %s(纯文本模板请换个开头)" % e
            ) from None
        if not isinstance(doc, list):
            raise PromptValidationError("tellraw JSON 必须是数组")
        if not all(isinstance(node, (dict, str)) for node in doc):
            raise PromptValidationError("tellraw JSON 数组的每一项必须是对象或字符串")
    if spec["id"] == PRICE_TABLE_ID:
        # 价目表坏一行，整张表在运行期都会退回默认——在保存这步就拦下。
        try:
            pricing.parse_price_table(clean)
        except pricing.PriceError as e:
            raise PromptValidationError(str(e)) from None
    return clean


class PromptStore:
    """全部提示词与消息模板的运行期真源。"""

    def __init__(self, path, persist) -> None:
        self.path = Path(path)
        self.persist = persist
        self._values: dict = {}
        self._on_change = None
        self._load()

    @staticmethod
    def _spec(pid: str) -> dict:
        try:
            return defaults.PROMPT_SPEC_BY_ID[pid]
        except KeyError:
            raise KeyError("未知的文案 id: %r" % (pid,)) from None

    def _load(self) -> None:
        saved = {}
        try:
            if self.path.exists():
                doc = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    saved = doc
        except Exception as e:
            # 读不出来就按默认文案跑；文件原样留给用户处理，只有下一次保存才会整体重写。
            logger.error(f"NetherLink: 读取 prompts.json 失败，暂用默认文案: {e}")
        for spec in defaults.PROMPT_SPECS:
            val = saved.get(spec["id"])
            self._values[spec["id"]] = (
                normalize_prompt(val) if isinstance(val, str) and val.strip()
                else spec["default"]
            )

    def get(self, pid: str) -> str:
        return self._values.get(pid, self._spec(pid)["default"])

    def values(self) -> dict:
        return dict(self._values)

    def templates(self) -> dict:
        """`settings.templates` 那张表：{模板键: 文本}。"""
        return {s["tkey"]: self.get(s["id"]) for s in defaults.TEMPLATE_SPECS}

    def items(self) -> list:
        """面板列表：元数据 + 当前值 + 默认值 + 是否已修改。"""
        out = []
        for spec in defaults.PROMPT_SPECS:
            val = self.get(spec["id"])
            out.append({
                "id": spec["id"],
                "kind": spec["kind"],
                "group": spec["group"],
                "title": spec["title"],
                "desc": spec["desc"],
                "placeholders": list(spec["placeholders"]),
                "required": list(spec["required"]),
                "value": val,
                "default": spec["default"],
                "modified": val != spec["default"],
            })
        return out

    def set(self, pid: str, text) -> str:
        clean = validate_prompt(self._spec(pid), text)
        self._values[pid] = clean
        self._save()
        self._notify()
        logger.info(f"NetherLink: 文案已保存并生效: {pid}")
        return clean

    def reset(self, pid: str = None) -> None:
        if pid is None:
            self._values = {s["id"]: s["default"] for s in defaults.PROMPT_SPECS}
        else:
            self._values[pid] = self._spec(pid)["default"]
        self._save()
        self._notify()
        logger.info("NetherLink: 文案已恢复默认: %s" % ("全部" if pid is None else pid))

    def preview(self, pid: str, text=None, settings=None) -> str:
        """用示例值渲染一条文案（不保存）；好感范围取 settings 里的实际配置。"""
        self._spec(pid)
        values = dict(SAMPLE_VALUES)
        if settings is not None:
            for key in ("karma_min", "karma_max", "karma_initial"):
                values[key] = getattr(settings, key, SAMPLE_VALUES[key])
        return _fill_placeholders(
            self.get(pid) if text is None else normalize_prompt(text), values
        )

    def on_change(self, fn) -> None:
        self._on_change = fn

    def _save(self) -> None:
        self.persist.write_json(
            "prompts:file", self.path, dict(self._values), delay=0.0
        )

    def _notify(self) -> None:
        if callable(self._on_change):
            try:
                self._on_change()
            except Exception as e:
                logger.error(f"NetherLink: 文案变更后的刷新失败: {e}")
