# -*- coding: utf-8 -*-
"""组件注册表：校验 LLM 给的结构化组件，渲染成 26.3 的 SNBT。

设计见 docs/superpowers/specs/2026-10-19-item-flow-design.md §4。
本模块**不 import astrbot**，可以脱离框架单测。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

import yaml


class ComponentError(ValueError):
    """组件写法有误。消息是**给 LLM 看的**，要能据此改参数重试。"""


SHAPES = ("text", "scalar", "list", "map", "flag")
KINDS = ("text", "int", "number", "bool", "string", "identifier",
         "enum", "list", "map", "any")
IDENT_RE = re.compile(r"[a-z0-9_:/.\-]+\Z")


@dataclass(frozen=True)
class TypeSpec:
    kind: str
    required: bool = False
    default: Any = None
    values: tuple = ()
    min: Any = None
    max: Any = None
    of: "TypeSpec | None" = None
    fields: dict = field(default_factory=dict)
    key: "TypeSpec | None" = None
    value: "TypeSpec | None" = None


@dataclass(frozen=True)
class ComponentDef:
    name: str
    desc: str
    shape: str
    value: TypeSpec | None = None
    key: TypeSpec | None = None
    item: dict = field(default_factory=dict)
    auto_id: bool = False


def _parse_type(spec, where: str) -> TypeSpec:
    if not isinstance(spec, dict):
        raise ComponentError("%s 的类型描述必须是映射" % where)
    kind = str(spec.get("kind") or "")
    if kind not in KINDS:
        raise ComponentError("%s 的 kind %r 不受支持" % (where, kind))
    kwargs = {
        "kind": kind,
        "required": bool(spec.get("required", False)),
        "default": spec.get("default"),
        "min": spec.get("min"),
        "max": spec.get("max"),
    }
    if kind == "enum":
        values = spec.get("values")
        ok = (isinstance(values, list) and bool(values)
              and all(isinstance(v, str) for v in values))
        if not ok:
            raise ComponentError("%s 的 values 必须是字符串列表" % where)
        kwargs["values"] = tuple(values)
    if kind == "list":
        kwargs["of"] = _parse_type(spec.get("of") or {"kind": "any"},
                                   where + "[of]")
    if kind == "map":
        if "fields" in spec:
            fields = spec["fields"]
            if not isinstance(fields, dict):
                raise ComponentError("%s 的 fields 必须是映射" % where)
            if not fields:
                raise ComponentError(
                    "%s 的 fields 不能为空（至少一个字段）" % where)
            kwargs["fields"] = {
                k: _parse_type(v, "%s.%s" % (where, k))
                for k, v in fields.items()
            }
        else:
            kwargs["key"] = _parse_type(spec.get("key") or {"kind": "string"},
                                        where + "[key]")
            kwargs["value"] = _parse_type(spec.get("value") or {"kind": "any"},
                                          where + "[value]")
    return TypeSpec(**kwargs)


def parse_registry(doc) -> dict[str, ComponentDef]:
    if not isinstance(doc, dict):
        raise ComponentError("组件注册表必须是一个映射")
    if not isinstance(doc.get("version"), int):
        raise ComponentError("组件注册表缺少整数 version")
    entries = doc.get("components")
    if not isinstance(entries, list) or not entries:
        raise ComponentError("组件注册表缺少 components 列表")
    out = {}
    for i, raw in enumerate(entries, 1):
        if not isinstance(raw, dict):
            raise ComponentError("第 %d 条组件不是映射" % i)
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ComponentError("第 %d 条组件缺少 name" % i)
        if name in out:
            raise ComponentError("组件 %r 重复定义" % name)
        shape = str(raw.get("shape") or "")
        if shape not in SHAPES:
            raise ComponentError("组件 %r 的 shape %r 不受支持（可用 %s）"
                                 % (name, shape, "/".join(SHAPES)))
        desc = str(raw.get("desc") or "").strip()
        if not desc:
            raise ComponentError("组件 %r 缺少 desc" % name)
        auto_id = raw.get("auto_id", False)
        if not isinstance(auto_id, bool):
            raise ComponentError("组件 %r 的 auto_id 必须是布尔值" % name)
        item_raw = raw.get("item", {})
        if not isinstance(item_raw, dict):
            raise ComponentError("组件 %r 的 item 必须是映射" % name)
        has_value = raw.get("value") is not None
        if shape == "scalar" and not has_value:
            raise ComponentError(
                "组件 %r 的 shape 是 scalar，必须提供 value 类型" % name)
        if shape == "list" and not item_raw and not has_value:
            raise ComponentError(
                "组件 %r 的 shape 是 list 且没有 item，必须提供 value 类型"
                % name)
        out[name] = ComponentDef(
            name=name,
            desc=desc,
            shape=shape,
            value=_parse_type(raw["value"], name + ".value")
            if has_value else None,
            key=_parse_type(raw["key"], name + ".key")
            if raw.get("key") is not None else None,
            item={k: _parse_type(v, "%s.%s" % (name, k))
                  for k, v in item_raw.items()},
            auto_id=auto_id,
        )
    return out


def load_registry(path) -> dict[str, ComponentDef]:
    with open(path, "rb") as f:
        doc = yaml.safe_load(f.read().decode("utf-8"))
    return parse_registry(doc)


_TAG_ORDER = ("text", "translate", "color", "bold", "italic", "underlined",
              "strikethrough", "obfuscated")


def _quote(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _fmt_number(v) -> str:
    if isinstance(v, bool):
        raise ComponentError("布尔值不能当数字")
    if isinstance(v, int):
        return str(v)
    f = float(v)
    if f.is_integer():
        return str(int(f))
    return repr(f)


_TEXT_STR_TAGS = ("text", "translate", "color")
_TEXT_BOOL_TAGS = ("bold", "italic", "underlined", "strikethrough",
                   "obfuscated")


def _validate_text(v, where: str):
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return [_validate_text(x, "%s[%d]" % (where, i))
                for i, x in enumerate(v)]
    if not isinstance(v, dict):
        raise ComponentError("%s 必须是文本" % where)
    bad = [k for k in v if k not in _TAG_ORDER]
    if bad:
        raise ComponentError("%s 不认识的文本标签 %s（可用：%s）"
                             % (where, ", ".join(sorted(bad)),
                                ", ".join(_TAG_ORDER)))
    if "text" not in v and "translate" not in v:
        raise ComponentError(
            "%s 文本组件必须带 text 或 translate" % where)
    for k in _TEXT_STR_TAGS:
        if k in v and not isinstance(v[k], str):
            raise ComponentError("%s.%s 必须是字符串" % (where, k))
    for k in _TEXT_BOOL_TAGS:
        if k in v and not isinstance(v[k], bool):
            raise ComponentError("%s.%s 必须是布尔值" % (where, k))
    return v


def _render_text(v) -> str:
    if isinstance(v, str):
        return _quote(v)
    if isinstance(v, list):
        return "[" + ",".join(_render_text(x) for x in v) + "]"
    if isinstance(v, dict):
        if "text" not in v and "translate" not in v:
            raise ComponentError("文本组件必须带 text 或 translate")
        parts = []
        for k in _TAG_ORDER:
            if k not in v:
                continue
            val = v[k]
            if k in ("bold", "italic", "underlined", "strikethrough",
                     "obfuscated"):
                if not isinstance(val, bool):
                    raise ComponentError("%s 必须是布尔值" % k)
                parts.append("%s:%s" % (k, "true" if val else "false"))
            elif k in ("text", "translate", "color"):
                parts.append("%s:%s" % (k, _quote(val)))
        return "{" + ",".join(parts) + "}"
    raise ComponentError("文本只能是字符串、对象或列表")


def _infer(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return _fmt_number(v)
    if isinstance(v, str):
        return _quote(v)
    if isinstance(v, list):
        return "[" + ",".join(_infer(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ",".join("%s:%s" % (_quote_key(k), _infer(x))
                              for k, x in v.items()) + "}"
    raise ComponentError("无法序列化的值：%r" % (v,))


def _quote_key(k) -> str:
    s = str(k)
    return s if re.match(r"^[A-Za-z0-9_.\-]+$", s) else _quote(s)


def _render(spec: TypeSpec, v, where: str) -> str:
    k = spec.kind
    if k == "bool":
        return "true" if v else "false"
    if k == "int":
        return str(int(v))
    if k == "number":
        return _fmt_number(v)
    if k in ("string", "identifier", "enum"):
        return _quote(v)
    if k == "text":
        return _render_text(v)
    if k == "list":
        return "[" + ",".join(_render(spec.of, x, where) for x in v) + "]"
    if k == "map":
        if spec.fields:
            out = []
            for name, fs in spec.fields.items():
                if name in v:
                    out.append("%s:%s" % (_quote_key(name),
                                          _render(fs, v[name], name)))
            return "{" + ",".join(out) + "}"
        return "{" + ",".join("%s:%s" % (_quote(vkey), _render(spec.value, x, where))
                              for vkey, x in v.items()) + "}"
    if k == "any":
        return _infer(v)
    raise ComponentError("%s 的 kind %r 不受支持" % (where, k))


def _coerce(spec: TypeSpec, v, where: str):
    k = spec.kind
    if k == "bool":
        if not isinstance(v, bool):
            raise ComponentError("%s 必须是 true 或 false" % where)
        return v
    if k == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise ComponentError("%s 必须是整数" % where)
        if spec.min is not None and v < spec.min:
            raise ComponentError("%s 不能小于 %s" % (where, spec.min))
        if spec.max is not None and v > spec.max:
            raise ComponentError("%s 不能大于 %s" % (where, spec.max))
        return v
    if k == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ComponentError("%s 必须是数字" % where)
        if not math.isfinite(v):
            raise ComponentError("%s 必须是有限数字" % where)
        if spec.min is not None and v < spec.min:
            raise ComponentError("%s 不能小于 %s" % (where, spec.min))
        if spec.max is not None and v > spec.max:
            raise ComponentError("%s 不能大于 %s" % (where, spec.max))
        return v
    if k == "string":
        if not isinstance(v, str):
            raise ComponentError("%s 必须是字符串" % where)
        return v
    if k == "identifier":
        if not isinstance(v, str) or not IDENT_RE.fullmatch(v):
            raise ComponentError("%s 必须是不含空格与特殊字符的标识符，实际 %r"
                                 % (where, v))
        return v
    if k == "enum":
        if v not in spec.values:
            raise ComponentError("%s 只能是 %s，实际 %r"
                                 % (where, " / ".join(spec.values), v))
        return v
    if k == "text":
        return _validate_text(v, where)
    if k == "list":
        if not isinstance(v, list):
            raise ComponentError("%s 必须是列表" % where)
        return [_coerce(spec.of, x, where + "[]") for x in v]
    if k == "map":
        if not isinstance(v, dict):
            raise ComponentError("%s 必须是映射" % where)
        if spec.fields:
            bad = [x for x in v if x not in spec.fields]
            if bad:
                raise ComponentError("%s 不认识字段 %s（可用：%s）"
                                     % (where, ", ".join(sorted(bad)),
                                        ", ".join(spec.fields)))
            out = {}
            for name, fs in spec.fields.items():
                if name in v:
                    out[name] = _coerce(fs, v[name], where + "." + name)
                elif fs.required:
                    raise ComponentError("%s 缺少必填字段 %s" % (where, name))
                elif fs.default is not None:
                    out[name] = fs.default
            return out
        return {_coerce(spec.key, kk, where + "<key>"):
                _coerce(spec.value, vv, where + "[" + str(kk) + "]")
                for kk, vv in v.items()}
    if k == "any":
        return v
    raise ComponentError("%s 的 kind %r 不受支持" % (where, k))


def _normalize_attr(v):
    """把属性名去掉 minecraft:generic. / generic. / minecraft: 前缀。

    26.3 的属性 id 不再带 generic. 命名空间，但 LLM 常写出旧写法。
    """
    if not isinstance(v, str):
        return v
    v = v.strip()
    for prefix in ("minecraft:generic.", "generic.", "minecraft:"):
        if v.startswith(prefix):
            return v[len(prefix):]
    return v


def _coerce_item(defn: ComponentDef, ir: dict) -> list:
    out = []
    for i, raw in enumerate(ir, 1):
        if not isinstance(raw, dict):
            raise ComponentError("%s 的第 %d 项必须是对象" % (defn.name, i))
        bad = [x for x in raw if x not in defn.item]
        if bad:
            raise ComponentError("%s 的第 %d 项不认识字段 %s（可用：%s）"
                                 % (defn.name, i, ", ".join(sorted(bad)),
                                    ", ".join(defn.item)))
        row = {}
        for name, spec in defn.item.items():
            if name in raw:
                v = raw[name]
                if defn.name == "attribute_modifiers" and name == "type":
                    v = _normalize_attr(v)
                row[name] = _coerce(spec, v,
                                    "%s[%d].%s" % (defn.name, i, name))
            elif spec.required:
                raise ComponentError("%s 的第 %d 项缺少必填字段 %s"
                                     % (defn.name, i, name))
            elif spec.default is not None:
                row[name] = spec.default
        out.append(row)
    return out


def validate_components(reg: dict, ir, scope: str) -> dict:
    if not isinstance(ir, dict):
        raise ComponentError("components 必须是一个对象，键是组件名")
    if not ir:
        raise ComponentError("components 不能是空的")
    unknown = [k for k in ir if k not in reg]
    if unknown:
        raise ComponentError("不支持的组件 %s。已支持：%s"
                             % (", ".join(sorted(unknown)),
                                ", ".join(sorted(reg))))
    out = {}
    for name, defn in reg.items():
        if name not in ir:
            continue
        v = ir[name]
        if defn.shape == "flag":
            if v is not True:
                raise ComponentError("%s 只接受 true（不带值时写 true）" % name)
            out[name] = True
        elif defn.shape == "text":
            out[name] = _coerce(TypeSpec("text"), v, name)
        elif defn.shape == "scalar":
            out[name] = _coerce(defn.value, v, name)
        elif defn.shape == "list":
            if not isinstance(v, list):
                raise ComponentError("%s 必须是列表" % name)
            if defn.item:
                out[name] = _coerce_item(defn, v)
            else:
                out[name] = [_coerce(defn.value, x, name + "[]") for x in v]
        elif defn.shape == "map":
            if not isinstance(v, dict):
                raise ComponentError("%s 必须是映射" % name)
            spec = TypeSpec("map", key=defn.key, value=defn.value)
            out[name] = _coerce(spec, v, name)
        if _passthrough(defn):
            hit = _unsafe_text(out[name])
            if hit is not None:
                raise ComponentError(
                    "%s 的值里有不允许的字符 %r —— 分号与换行一律禁止，"
                    "控制字符也不行" % (name, hit[:20]))
    return out


# 26.3 `Identifier.validPathChar` 允许的字符（源码
# `net/minecraft/resources/Identifier.java:262`）。
# scope 只进路径，**冒号绝不能出现**：路径里再出现冒号会让
# `Identifier.tryParse` 返回 null，带 attribute_modifiers 的物品在 MC 侧
# `createItemStack` 直接失败（卡片退回裸物品、预校验报错）。
_AUTO_ID_SCOPE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz0123456789_./-")


def _auto_scope(scope: str) -> str:
    """把作用域归一成 26.3 路径合法字符；非法字符（含冒号）换成 `_`。"""
    return "".join(c if c in _AUTO_ID_SCOPE_CHARS else "_"
                   for c in str(scope))


def _auto_ids(defn: ComponentDef, rows: list, scope: str) -> None:
    scope = _auto_scope(scope)
    seen = {}
    for row in rows:
        # 格式：`netherlink:<scope>/<attribute>/<operation>[_n]`。
        # 路径里**只能有一个冒号**（命名空间分隔符），分隔符一律用 `/`。
        base = "netherlink:%s/%s/%s" % (
            scope, row.get("type", "x"), row.get("operation", "x"))
        n = seen.get(base, 0) + 1
        seen[base] = n
        row["id"] = base if n == 1 else "%s_%d" % (base, n)


def render_components(reg: dict, ir, scope: str) -> str:
    norm = validate_components(reg, ir, scope)
    parts = []
    for name, defn in reg.items():
        if name not in norm:
            continue
        v = norm[name]
        if defn.shape == "flag":
            parts.append(name + "={}")
        elif defn.shape == "text":
            parts.append("%s=%s" % (name, _render_text(v)))
        elif defn.shape == "scalar":
            parts.append("%s=%s" % (name, _render(defn.value, v, name)))
        elif defn.shape == "list":
            if defn.item:
                if defn.auto_id:
                    _auto_ids(defn, v, scope)
                items = []
                for row in v:
                    fields = ["%s:%s" % (f, _render(defn.item[f], row[f], f))
                              for f in defn.item if f in row]
                    # `id` 不在 `defn.item` 里（它由插件生成，LLM 不可填），
                    # 所以必须单独追加 —— 漏了它修饰符就没有 id，
                    # MC 端会把它当成无 id 的修饰符或直接报错。
                    if defn.auto_id and "id" in row:
                        fields.append("id:%s" % _quote(row["id"]))
                    items.append("{" + ",".join(fields) + "}")
                parts.append("%s=[%s]" % (name, ",".join(items)))
            else:
                parts.append("%s=%s" % (name, _render(
                    TypeSpec("list", of=defn.value), v, name)))
        elif defn.shape == "map":
            parts.append("%s=%s" % (name, _render(
                TypeSpec("map", key=defn.key, value=defn.value), v, name)))
    return ",".join(parts)


# JSON Schema 的 pattern 按 ECMA-262 解释，不认识 Python 的 \Z 锚点。
# Python 侧校验用 IDENT_RE.fullmatch，结尾锚点在那里本就多余；
# schema 的 pattern 是子串匹配，必须显式 ^...$ 整串锚定，
# 末尾的 $(?![\s\S]) 再挡住 ECMA 允许的结尾换行。校验语义不变。
JSON_IDENT_PATTERN = "^" + IDENT_RE.pattern.replace(r"\Z", r"$(?![\s\S])")

_KIND_SCHEMA = {
    "int": {"type": "integer"},
    "number": {"type": "number"},
    "bool": {"type": "boolean"},
    "string": {"type": "string"},
    "identifier": {"type": "string", "pattern": JSON_IDENT_PATTERN},
    "text": {"type": ["string", "object", "array"]},
    "any": {},
}


def _schema_of(spec: TypeSpec) -> dict:
    if spec.kind == "enum":
        return {"type": "string", "enum": list(spec.values)}
    if spec.kind == "list":
        return {"type": "array", "items": _schema_of(spec.of)}
    if spec.kind == "map":
        if spec.fields:
            return {
                "type": "object",
                "properties": {k: _schema_of(v)
                               for k, v in spec.fields.items()},
                "required": [k for k, v in spec.fields.items() if v.required],
                "additionalProperties": False,
            }
        node = {"type": "object"}
        if spec.key is not None and spec.key.kind == "identifier":
            node["propertyNames"] = {"pattern": JSON_IDENT_PATTERN}
        node["additionalProperties"] = _schema_of(spec.value)
        return node
    out = dict(_KIND_SCHEMA.get(spec.kind, {}))
    if spec.min is not None:
        out["minimum"] = spec.min
    if spec.max is not None:
        out["maximum"] = spec.max
    return out


def _item_schema(item: dict) -> dict:
    return {
        "type": "object",
        "properties": {k: _schema_of(v) for k, v in item.items()},
        "required": [k for k, v in item.items() if v.required],
        "additionalProperties": False,
    }


def _passthrough(defn: ComponentDef) -> bool:
    """值原样交给游戏的组件：映射的值、或列表的元素是任意类型（`kind: any`）。"""
    if defn.shape == "map":
        return defn.value is not None and defn.value.kind == "any"
    if defn.shape == "list":
        return not defn.item and defn.value is not None and defn.value.kind == "any"
    return False


# 自由格式值里的字符串不许带的字符：分号与换行是「第二条命令」的常见注入载体，
# 控制字符没有正当用途。其余交给游戏校验（写错了会明着报错）。
_RE_UNSAFE_TEXT = re.compile("[;\r\n\x00-\x08\x0b\x0c\x0e-\x1f]")


def _unsafe_text(v):
    """自由格式值里第一个带危险字符的字符串（键也算）；没有返回 None。

    递归要走遍字符串、列表、映射三种容器——漏掉映射，`tooltip_display: {x: "a;b"}`
    这种最常见的形式就整个绕过去了。
    """
    if isinstance(v, str):
        return v if _RE_UNSAFE_TEXT.search(v) else None
    if isinstance(v, dict):
        v = [part for kv in v.items() for part in kv]
    if isinstance(v, list):
        for x in v:
            hit = _unsafe_text(x)
            if hit is not None:
                return hit
    return None


def _component_node(defn: ComponentDef) -> dict:
    """单个结构化组件的 schema 片段（带说明）。"""
    node = {"description": defn.desc}
    if defn.shape == "flag":
        node.update({"type": "boolean", "enum": [True]})
    elif defn.shape == "text":
        node.update(_KIND_SCHEMA["text"])
    elif defn.shape == "scalar":
        node.update(_schema_of(defn.value))
    elif defn.shape == "list":
        if defn.item:
            node.update({"type": "array",
                         "items": _item_schema(defn.item)})
        else:
            node.update(_schema_of(TypeSpec("list", of=defn.value)))
    elif defn.shape == "map":
        node.update(_schema_of(TypeSpec("map", key=defn.key,
                                        value=defn.value)))
    return node


def enchant_key(eid) -> str:
    """附魔 id 统一成带 minecraft: 的写法（MC 回报的键、AI 写的键可能一个带前缀一个不带）。"""
    s = str(eid or "").strip().lower()
    return s if ":" in s else "minecraft:" + s


def json_schema(reg: dict, exclude=()) -> dict:
    """把组件注册表转成 AstrBot 工具参数用的 JSON Schema（精简版）。

    有固定结构的组件逐字段写进 `properties`；值原样交给游戏的那类只在对象说明里
    列出名字 —— 它们的写法没有约束可声明，逐个铺开只会让参数表变大。
    """
    props = {}
    passthrough = []
    for name, defn in reg.items():
        if name in exclude:
            continue                    # 另有专门参数的组件不进这张表（如附魔）
        if _passthrough(defn):
            passthrough.append("%s(%s)" % (name, defn.desc.rstrip("。.")))
        else:
            props[name] = _component_node(defn)
    desc = "键是组件名(不带 minecraft: 前缀)."
    if passthrough:
        desc += "下面这些的值原样交给游戏,按游戏里的写法填:" + ",".join(passthrough)
    return {"type": "object", "description": desc, "properties": props,
            "additionalProperties": True, "minProperties": 1}
