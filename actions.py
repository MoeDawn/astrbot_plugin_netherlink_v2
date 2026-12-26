# -*- coding: utf-8 -*-
"""结构化动作层：目录加载 + 参数校验 + 命令渲染。

设计见 `docs/superpowers/specs/2026-10-10-structured-actions-and-local-menu-design.md` §2。

**为什么存在**：AI 直接生成格式严格的成品命令时频繁出错（模型没有 MC 26.3 的
训练数据，见 CLAUDE.md 坑 13）。本模块把「命令文本的生成」从 AI 移出 ——
AI 只填参数，模板 + 校验保证格式。

⚠️ 本模块**故意不 import astrbot、不碰网络**：纯函数 + 一次文件读，
便于脱离框架单测（与 `panel.py` 同一取法）。`logger` 由调用方注入或忽略。

## 安全边界（🔴 改动前必读）

参数值会被拼进**以控制台身份执行**的命令字符串。若放任 `;`、换行等字符进入，
就是**命令注入**（等价于拿到服务器 OP）。所以：

* 每种参数类型有**自己的校验规则**，字符集按 **MC 命令解析器的未加引号字符集**
  （`StringReader.readUnquotedString`：字母数字与 `_.+-`）来定 —— 这样拼出来的
  命令**永远不需要加引号**，也就不存在「引号里逃逸」这条路径。
* ⚠️ **不用「加引号包起来」来兜底**：引号内部的转义规则是另一套（`\\` / `\"`），
  多一条路径就多一个出错的地方。宁可严格拒绝。
* 校验是 **fail-closed**：不认识的值一律抛 `ActionError`，绝不「尽量拼一个」。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

try:
    from . import item_components as IC
except ImportError:  # 作为顶层模块加载（测试 / 单文件运行）
    import item_components as IC

# ---------------------------------------------------------------------------
# 参数类型
# ---------------------------------------------------------------------------

# ⚠️ **按 MC 命令解析器的未加引号字符集**（`StringReader.readUnquotedString`）：
#    字母数字与 `_ . + -`。用这个集合的额外好处是**永远不必加引号**。
#    长度上限 16 来自 `StringUtil.isValidName`（`name.length() > 16` 即非法）。
#    注意它比正版账号的 `[A-Za-z0-9_]` 宽（含 `. + -`），少数离线服会用。
_RE_PLAYER = re.compile(r"^[A-Za-z0-9_.+-]{1,16}$")

# 坐标值：绝对数（含负数/小数）、相对 `~`、局部 `^` 都允许，其余一律拒绝。
# 🔴 **安全关键**：这个值会直接拼进以控制台身份执行的 `tp` 命令，
#    所以用的是**白名单**（与 `_RE_PLAYER` 同一思路）—— 分号（分隔命令）、
#    空格、换行、`@`、`$` 全被挡在外面。
#    允许 `~5` / `^1.5` / `-12.5` / `~` / `100`。
_RE_COORD = re.compile(r"^(?:[~^]-?\d{0,10}(?:\.\d{1,6})?|-?\d{1,10}(?:\.\d{1,6})?)$")


# 物品 ID：`namespace:path` 或裸 `path`（裸的按 minecraft: 归一）。
# namespace 与 path 的字符集来自 `Identifier`（`isValidNamespace` / `isValidPath`）。
_RE_NS = re.compile(r"^[a-z0-9_.-]+$")
_RE_PATH = re.compile(r"^[a-z0-9/._-]+$")

# 模板里允许出现的占位符名（防「模板写了个不存在的字段」静默不替换）。
_RE_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass
class PendingAction:
    """一条「等玩家点确认」的请求。

    MC 端渲染卡片时把 `token` **捕获进点击回调的闭包**，点击后回报
    `action_result{token}`；这里按 token 找回整条请求（含要执行的 steps）。
    """

    token: int
    action_name: str
    values: dict
    player: str
    server_id: str
    cost: int
    cmd: str
    deadline: float
    # 这次动作对好感的**带符号**变化：普通动作是 -cost，送礼（`model: param`）是
    # 玩家该加的值。`actions.handle_action_result` 用它，不再写死 `-cost`。
    karma_delta: int = 0
    # 发起这次动作的会话（`event.unified_msg_origin`）。玩家点确认后要把结果
    # **写回这个会话** —— 否则 AI 的历史里永远停在「已发卡，等你点」，
    # 下次聊天它会说没收到确认（2026-10-16 真机）。
    origin_umo: str = ""
    # 动作的人类可读名（`label`），写回通知时点名是哪个动作用。
    # 取**快照**而不是事后查目录 —— 目录可能已经被改过。
    action_label: str = ""


# 确认卡 token 的起点。
#
# ⚠️ 历史：早先确认卡与本地菜单**共用一个 trigger 计分板**，靠数值区间分流
# （菜单码 < 10000 / 确认卡 >= 10000），所以这里必须从 10000 起。
# 2026-10-11 起**菜单与确认卡都改走 Paper 的点击回调**（`ClickEvent.callback`，
# 真人验证可用），计分板整体退役 —— 但 token 起点**保持不变**：已有的
# `_pending_actions` 键空间与测试都按它写，没有理由动。
TOKEN_BASE = 10000


# MC 端认识的原子操作 —— **唯一真源**。
# ⚠️ 加一个 op 必须**同时**改 Java 的 `runSteps` / `applyStep`，否则真机上
#    那一步会被当成「未知的步骤类型」静默失败，而本地测试全绿。
#    守卫 `test_step_ops_match_the_mc_side` 钉住两边一致。
STEP_OPS = ("check", "clear", "give", "modify", "command")


def new_token(counter: int) -> int:
    """下一个 token。

    ⚠️ **单调递增、绝不复用**：复用（或随机）都可能让「上一张过期卡的旧 token」
    撞上「新卡」—— 玩家点旧按钮就执行了新请求。递增从根上避免这件事，
    而且可复现（好写测试）。

    起点见 `TOKEN_BASE`。
    """
    return max(int(counter), TOKEN_BASE - 1) + 1


def prune_pending(pending: dict, now: float) -> dict:
    """丢掉已过期的待确认项。返回**新**字典（不改原对象，便于调用方判断变化）。"""
    return {k: v for k, v in pending.items() if v.deadline > now}


def take_pending(pending: dict, player: str, token, now: float):
    """取走**属于该玩家**的待确认项（取走即删除，防重复点击）。

    返回 `(PendingAction | None, 可读的原因)`。

    ⚠️ **必须校验玩家**：卡是私聊发的，但 token 是个整数、可被猜到或传抄。
    只认「发起者本人」能显著缩小面（MC 端的触发词守卫是另一层，不能替代这里）。
    """
    try:
        tk = int(token)
    except (TypeError, ValueError):
        return None, "确认码无效"
    item = pending.get(tk)
    if item is None:
        return None, "确认已失效，请重新发起请求"
    if item.player != player:
        # ⚠️ 别人的确认不当自己的用；也**不删**它（那是他的，还没过期）
        return None, "这不是你的确认请求"
    if item.deadline <= now:
        pending.pop(tk, None)
        return None, "确认已过期，请重新发起请求"
    pending.pop(tk, None)
    return item, ""


class ActionError(Exception):
    """参数或目录有问题。**调用方应当把 str(e) 原样回给 AI**，让它改参数重试。"""


# 组件注册表只读、随插件分发。惰性加载：只在真正校验组件时才读盘，
# 免得每次 import actions 都碰文件（单测里也少一次 I/O）。
_REGISTRY = None


def component_registry():
    """惰性加载随插件分发的注册表。加载失败抛 ActionError。"""
    global _REGISTRY
    if _REGISTRY is None:
        import os
        # 🔴 路径必须基于 __file__：用相对路径会取决于 cwd，
        #    AstrBot 的 cwd 不是插件目录（真机上会静默找不到表）。
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "item_components.yaml")
        try:
            _REGISTRY = IC.load_registry(path)
        except Exception as e:
            raise ActionError("组件注册表不可用：%s" % e)
    return _REGISTRY


@dataclass
class Action:
    """一条动作目录条目。"""

    name: str                      # 工具名，如 give_item
    label: str = ""                # 给人看的名字
    desc: str = ""                 # 注入工具描述
    params: dict = field(default_factory=dict)
    template: str = ""             # 命令模板，`{参数名}` 占位
    karma: dict = field(default_factory=dict)
    confirm: bool = False          # 是否需要确认卡
    done: str = ""                 # 完成播报模板
    apply: list = field(default_factory=list)   # 展开成 steps 的规则（spec §10）
    card: dict = field(default_factory=dict)    # 卡片版式（由 MC 渲染）
    # `done` 播报里 `{items}` 从哪些参数取物品（默认只取 `item`）。
    # `swap_items` 要设成 `[gain]` —— 播报该说「获得」的那侧，不是他上交的。
    done_items_from: list = field(default_factory=lambda: ["item"])
    # 顶层 `pricing_common` 的文本(version 6 起):通用计价框架(L/I/R/超标三档/
    # 折扣),构建工具描述时拼在本动作 pricing_rules 之后 —— 改一处即全部动作生效.
    pricing_common: str = ""
    # 条件模板(version 9):`{参数名: 另一条模板}`。点名的参数**有值**时整条换用
    # 那条模板，否则用 `template`。`teleport_to` 靠它表达「留空 = 同维度传送,
    # 填了 dimension = 跨维度」—— 一条模板写不出两种形状(`execute in  run tp` 是
    # 语法错误)，所以只能在渲染时二选一。
    template_when: dict = field(default_factory=dict)

    @property
    def pricing_rules(self) -> str:
        """给 AI 看的报价规则（注入工具描述）。表内物品用不到它。"""
        return str(self.karma.get("pricing_rules") or "")

    @property
    def karma_table(self) -> dict:
        t = self.karma.get("table")
        return t if isinstance(t, dict) else {}


# ---------------------------------------------------------------------------
# 目录加载
# ---------------------------------------------------------------------------

def doc_version(doc) -> int:
    """读目录的 `version`（缺失/非法按 0，代表「比任何默认都旧」）。"""
    if not isinstance(doc, dict):
        return 0
    try:
        return int(doc.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def load_actions_doc(path):
    """读 YAML 并返回 `(doc, version)`。**文件不存在返回 (None, 0)**。"""
    import os
    if not path or not os.path.isfile(path):
        return None, 0
    import yaml
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = yaml.safe_load(f)
    except Exception as e:
        raise ActionError("动作目录 %s 读不出来：%s" % (path, e)) from e
    return doc, doc_version(doc)


def parse_actions(doc) -> list:
    """把已解析的 YAML 文档整形成 `[Action]`。**坏目录一律抛 `ActionError`。**

    ⚠️ **不静默跳过坏条目**：一条动作配错了却安静地不注册，症状是「AI 说没有
    这个工具」——与「压根没写这条」长得一样，无从排查。宁可启动就报。
    """
    if not isinstance(doc, dict):
        raise ActionError("动作目录的顶层必须是映射，实际是 %s" % type(doc).__name__)
    raw = doc.get("actions")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ActionError("actions 必须是列表，实际是 %s" % type(raw).__name__)

    out = []
    # 顶层通用计价框架(version 6):所有动作共用,构建工具描述时拼接
    _common = str(doc.get("pricing_common") or "").strip()
    seen = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ActionError("第 %d 条动作不是映射" % (i + 1))
        name = str(item.get("name") or "").strip()
        if not name:
            raise ActionError("第 %d 条动作缺 name" % (i + 1))
        if not re.match(r"^[a-z][a-z0-9_]*$", name):
            # 工具名要能当函数名用，也避免与既有工具（mc_command/mc_karma）撞
            raise ActionError("动作名 %r 非法：只允许小写字母、数字、下划线，且以字母开头" % name)
        if name in seen:
            raise ActionError("动作名 %r 重复" % name)
        seen.add(name)

        # ⚠️ **不能用 `or {}`**：空列表/空串同样是 falsy，`params: []` 会被
        #    静默转成 `{}` 而不报错 —— 实测被守卫抓出来过。
        params = item.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ActionError("动作 %r 的 params 必须是映射" % name)
        # ⚠️ `template` 与 `apply` **二选一**：
        #   · 老形态：`template` + 一条命令（AstrBot 拼好整串，MC 只执行）
        #   · 新形态：`apply` 展开成多步（check/clear/give，MC 按序执行）
        #   两者都没有 ⇒ 这条动作什么也不做，属于配置错误。
        template = str(item.get("template") or "")
        # ⚠️ `apply` **显式写成空列表** 与「压根没写」含义不同：
        #    · 没写 + 没 template ⇒ 配置错误（什么都不做）
        #    · 显式 `apply: []` + 没 template ⇒ **合法**：「只改好感、不动游戏」
        #      （`refuse_gift` 就是这类 —— 拒收，物品留在玩家背包）
        apply_rules = item.get("apply")
        if not template and apply_rules is None:
            raise ActionError("动作 %r 既没有 template 也没有 apply" % name)
        apply_rules = apply_rules or []

        # 模板里的占位符必须都在 params 里（否则渲染出字面量 `{x}` 发给玩家）
        for ph in _RE_PLACEHOLDER.findall(template):
            if ph not in params:
                raise ActionError(
                    "动作 %r 的模板用了占位符 {%s}，但 params 里没有这一项" % (name, ph)
                )

        karma = item.get("karma") or {}
        if not isinstance(karma, dict):
            raise ActionError("动作 %r 的 karma 必须是映射" % name)
        # ⚠️ **不写 karma 是合法的**，等同于 `model: none`（免费）。
        #    要求每条动作都显式写 karma 只会让目录啰嗦，不增加安全感。
        model = str(karma.get("model") or "none")
        if model not in ("table_then_ai", "fixed", "none", "param",
                         "signed_price"):
            raise ActionError(
                "动作 %r 的 karma.model 只支持 table_then_ai / fixed / none / "
                "param / signed_price，实际 %r" % (name, model)
            )
        if model == "fixed" and not isinstance(karma.get("cost"), int):
            raise ActionError("动作 %r 的 karma.model=fixed 时必须给整数 cost" % name)
        if model == "param":
            pname = str(karma.get("param") or "")
            if pname not in params:
                raise ActionError(
                    "动作 %r 的 karma.model=param 必须指向一个已声明的参数，实际 %r"
                    % (name, pname))
        if model == "signed_price":
            pname = str(karma.get("param") or "price")
            if pname not in params:
                raise ActionError(
                    "动作 %r 的 karma.model=signed_price 指向参数 %r，"
                    "但 params 里没有它" % (name, pname))
            table = karma.get("table") or {}
            if not isinstance(table, dict):
                raise ActionError("动作 %r 的 karma.table 必须是映射" % name)
            for iid, price in table.items():
                # 表价在解析期就查，坏目录启动即红 —— 运行时再 int() 会把
                # 3.9 静默截成 3，AI / 玩家都看不见。
                if isinstance(price, bool) or not isinstance(price, int):
                    raise ActionError(
                        "动作 %r 的 karma.table[%r] 必须是整数，实际 %r"
                        % (name, iid, price))
                if price < 0:
                    raise ActionError(
                        "动作 %r 的 karma.table[%r] 不能是负数" % (name, iid))

        # 🔴 **apply 的引用在**解析期**就查** —— 坏目录要在启动时报，
        #    不能等玩家请求了才炸（那症状是「AI 说没这个能力」，与「压根没写」
        #    长得一样，无从排查）。与 params 的占位符校验同一口径。
        if apply_rules:
            if not isinstance(apply_rules, list):
                raise ActionError("动作 %r 的 apply 必须是列表" % name)
            for k, rule in enumerate(apply_rules):
                if not isinstance(rule, dict):
                    raise ActionError("动作 %r 的 apply 第 %d 条不是映射" % (name, k + 1))
                op = str(rule.get("op") or "")
                if op not in STEP_OPS:
                    raise ActionError(
                        "动作 %r 的 apply 第 %d 条 op 只能是 %s，实际 %r"
                        % (name, k + 1, "/".join(STEP_OPS), op))
                # 🔴 `command` 步**无法预校验**（命令成不成只有跑了才知道），
                #    所以它必须**独占** —— 与任何别的步骤共存都会在
                #    「前面扣了材料、它失败」时留下半成品。
                if op == "command" and len(apply_rules) != 1:
                    raise ActionError(
                        "动作 %r 含 command 步骤，它必须独占（不能与别的步骤共存）："
                        "command 无法预校验，混着用会留下半成品状态" % name)
                src = str(rule.get("from") or "")
                if src not in params:
                    raise ActionError(
                        "动作 %r 的 apply 第 %d 条 from=%r，但 params 里没有这一项"
                        % (name, k + 1, src))
                cf = str(rule.get("count_from") or "")
                if cf and cf not in params:
                    raise ActionError(
                        "动作 %r 的 apply 第 %d 条 count_from=%r，但 params 里没有这一项"
                        % (name, k + 1, cf))

        # 条件模板(version 9)：`{参数名: 另一条模板}`。校验两件事 ——
        #   ① 点名的参数必须已声明(否则那个条件永远不成立,是静默死配置)
        #   ② 模板里的占位符必须都在 params 里(与主模板同一口径)
        template_when = item.get("template_when")
        if template_when is None:
            template_when = {}
        if not isinstance(template_when, dict):
            raise ActionError("动作 %r 的 template_when 必须是映射" % name)
        if template_when and not template:
            raise ActionError(
                "动作 %r 写了 template_when 但没有 template（没有可回退的默认模板）" % name)
        for cond_key, cond_tpl in template_when.items():
            ck = str(cond_key)
            if ck not in params:
                raise ActionError(
                    "动作 %r 的 template_when 指向参数 %r，但 params 里没有这一项" % (name, ck))
            if not isinstance(cond_tpl, str) or not cond_tpl.strip():
                raise ActionError(
                    "动作 %r 的 template_when[%s] 必须是非空模板串" % (name, ck))
            for ph in _RE_PLACEHOLDER.findall(cond_tpl):
                if ph not in params:
                    raise ActionError(
                        "动作 %r 的 template_when[%s] 用了占位符 {%s}，但 params 里没有这一项"
                        % (name, ck, ph))

        if item.get("confirm") and not (item.get("apply")):
            # ⚠️ 需要确认却没有 apply ⇒ 玩家点确认后无事可做（静默空转）。
            #    这类「配了但没生效」正是本项目最怕的失败模式，宁可启动就报。
            raise ActionError("动作 %r 声明了 confirm 但没有 apply（点确认后无事可做）" % name)

        out.append(Action(
            name=name,
            label=str(item.get("label") or name),
            desc=str(item.get("desc") or ""),
            params=params,
            template=template,
            karma=karma,
            confirm=bool(item.get("confirm", False)),
            done=str(item.get("done") or ""),
            apply=item.get("apply") or [],
            card=item.get("card") or {},
            done_items_from=item.get("done_items_from") or ["item"],
            pricing_common=_common,
            template_when=template_when,
        ))
    return out


def load_actions(path) -> list:
    """读 YAML 文件并解析。**文件不存在返回空列表**（不是错误）。

    ⚠️ 用 `yaml.safe_load`：**绝不用 `yaml.load`**（能构造任意 Python 对象，
    而这份文件是可编辑的）。
    """
    doc, _v = load_actions_doc(path)
    if doc is None:
        return []
    return parse_actions(doc)


# 动作目录解析缓存：按 (mtime_ns, size) 失效。
# 旧实现每次结算/播报都重新读盘 + YAML 解析，动作路径是热路径。
_ACTIONS_CACHE: dict = {}


def load_actions_cached(path) -> list:
    """读动作目录，带文件戳缓存；文件改了自动失效。"""
    import os
    key = str(path)
    try:
        st = os.stat(key)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        _ACTIONS_CACHE.pop(key, None)
        return []
    cached = _ACTIONS_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    acts = load_actions(key)
    _ACTIONS_CACHE[key] = (stamp, acts)
    return acts


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------

# 组件块内部的字符集。**允许**的东西：
#   字母数字 _ . / : - = , { } [ ] ( ) " ' 空格 以及中文（名字/lore 里会有）
# **禁止**：`;` 与换行 —— 它们是「第二条命令」的常见注入载体。
# 注意：这里做的是**粗筛**，真正的语法校验靠 MC 的 `createItemStack`
# （造不出来就拒绝），以及 MC 自己的组件解析器（实测拼错会**响亮报错**）。
# ⚠️ 必须是 **raw 字符串**：普通字符串里 `\[` `\]` `\-` `\uXXXX` 都是非法转义（`re` 认它们，Python 字面量不认 → DeprecationWarning）。
# ⚠ 分段拼：raw 段放制表转义，普通段放引号。
#   普通字符串里 `\[` `\]` `\-` 是非法转义（`re` 认，Python 字面量不认 → DeprecationWarning）。
# ⚠ `-` 必须在字符集**首位**，否则会被当成区间端点（`\[-A-Za-z]` 会被读成「从 [ 到 A」）。引号用普通段拼，别放进 raw 段尾。
# ⚠ 字符集里 `-` 必须在**首位**，否则会被读成区间端点。
#   逗号在列（组件的多项分隔符）；引号用普通段拼，别放在 raw 段尾。
# ⚠ **禁止集**，不是允许集。
#   允许集我反复写错（漏逗号、`-` 位置、引号收尾），而禁止集小且明确：
#   分号与换行是「第二条命令」的注入载体；C0 控制字符一律不要。
#   其余内容交给 MC 的 `createItemStack` —— 实测拼错会**响亮报错**
#   （`Unknown item component` / `Not a list` / `Failed to parse`）。
_RE_COMPONENTS_BAD = re.compile(
    "[;\r\n\x00-\x08\x0b\x0c\x0e-\x1f]"
)


def normalize_components(value) -> str:
    """校验 `components` 字符串（组件块**内部**语法，不带外层方括号）。

    真 26.3 实测两种写法都合法，但结果天差地别：

        custom_name={text:"龙鳞",color:"gold"}      ✅ 显示「龙鳞」金色
        custom_name='{"text":"X"}'                  ❌ **静默**变成字面量

    ⇒ 提示词里一律给**组件对象**形式的示例（见 docs/mc-26.3-spec.md 铁律 1）。

    ⚠️ **本函数不做语法解析** —— 组件的语法很复杂（映射/列表/组件对象嵌套）。
        真正的校验有两道：
          ① MC 的组件解析器：拼错会**响亮报错**（实测：`Unknown item component`
             / `Not a list` / `Expected '='`），**不静默**
          ② MC 端 `createItemStack` 试造一次：造不出来就拒绝
        这里只挡住**最危险的一类**：分号与换行（可能透传成第二条命令）。
    """
    s = str(value or "").strip()
    if not s:
        raise ActionError("components 不能为空（要么别传这个参数，要么给内容）")
    if len(s) > 512:
        raise ActionError("components 太长（%d > 512）" % len(s))
    m = _RE_COMPONENTS_BAD.search(s)
    if m:
        raise ActionError(
            "components 里有不允许的字符 %r —— 分号与换行一律禁止"
            "（那是命令注入的载体），控制字符也不行" % (m.group(),)
        )
    return s


def normalize_player(value) -> str:
    """校验并归一玩家名。非法则抛 `ActionError`。"""
    s = str(value or "").strip()
    if not _RE_PLAYER.match(s):
        raise ActionError(
            "玩家名 %r 非法：只允许 1-16 个字母/数字/下划线/点/加号/减号"
            "（与 MC 命令解析器一致，多了会拼出可注入的命令）" % s
        )
    return s


def normalize_coord(value) -> str:
    """校验并归一坐标分量（`x` / `y` / `z` 各调一次）。非法就抛。

    支持绝对数、`~` 相对、`^` 局部 —— 都是原版 `tp` 的合法写法。
    """
    s = str(value if value is not None else "").strip()
    if not _RE_COORD.match(s):
        raise ActionError(
            "坐标 %r 非法：只允许数字（可带小数与负号），或 `~` / `^` 开头的"
            "相对/局部坐标。别的字符一律不行 —— 它会拼进以控制台身份执行的命令"
            % s
        )
    return s


def normalize_item_id(value) -> str:
    """校验并归一物品 ID：接受 `name` 或 `ns:name`，返回**带命名空间**的形式。"""
    s = str(value or "").strip().lower()
    if not s:
        raise ActionError("物品 ID 不能为空")
    if s.count(":") > 1:
        raise ActionError("物品 ID %r 非法：冒号只允许一个" % s)
    if ":" in s:
        ns, path = s.split(":", 1)
    else:
        ns, path = "minecraft", s
    if not _RE_NS.match(ns):
        raise ActionError("物品 ID %r 的命名空间非法" % s)
    if not _RE_PATH.match(path):
        raise ActionError("物品 ID %r 的路径非法（只允许小写字母/数字/下划线/点/斜杠/减号）" % s)
    return "%s:%s" % (ns, path)


def normalize_bool(value) -> str:
    """校验布尔并返回**小写字面量字符串** `"true"` / `"false"`。

    🔴 **必须返回字符串，不能返回 Python 的 bool**：
    `render_command` 拿 `str(v)` 拼进模板，而 `str(True)` 是 `"True"` ——
    Brigadier 的 `StringReader.readBoolean` 只认小写 `true` / `false`
    （已读 brigadier-1.3.11 源码确认），`True` 会让**整条命令**报
    `readerInvalidBool` ⇒ 效果永远加不上，而且玩家只看得到一条语法错误。

    ⚠️ 宽进：`yes` / `1` / `on` 都收（AI 可能这么写），但出口只有两个小写字面量。
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return "true"
    if s in ("false", "0", "no", "off"):
        return "false"
    raise ActionError("需要一个布尔值(true/false)，实际是 %r" % (value,))


def normalize_duration(value, lo: Optional[int] = None,
                       hi: Optional[int] = None):
    """校验时长：正整数，或字面量 `infinite`（表示永久）。

    🔴 **为什么必须单独一个类型**（2026-10-16 加 `apply_effect`）：MC 的
    `effect give` 时长槽同时接受秒数与 `infinite`，而 `infinite` 与数字是
    **两种语义**（永久 vs N 秒），不能折叠成一个数字。

    ⚠️ **两个消费者都要认它**：`_coerce`（校验）与 `build_parameters`
    （JSON Schema）。只改一处 ⇒ 参数永远过不了校验，动作整个不能用
    —— `slot_list` 2026-10-11 就是这么坏了一整轮。
    """
    if isinstance(value, bool) or value is None:
        raise ActionError("需要秒数或 infinite，实际是 %r" % (value,))
    if isinstance(value, str) and value.strip().lower() == "infinite":
        return "infinite"
    return normalize_int(value, lo, hi)


def normalize_int(value, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    """校验整数并夹范围。**不做「尽量转」**：`"3.7"` / `"abc"` 一律拒绝。"""
    if isinstance(value, bool) or value is None:
        raise ActionError("需要一个整数，实际是 %r" % (value,))
    if isinstance(value, int):
        n = value
    elif isinstance(value, str) and re.match(r"^-?\d+$", value.strip()):
        n = int(value.strip())
    else:
        raise ActionError("需要一个整数，实际是 %r" % (value,))
    if lo is not None and n < lo:
        raise ActionError("数值 %d 小于下限 %d" % (n, lo))
    if hi is not None and n > hi:
        raise ActionError("数值 %d 大于上限 %d" % (n, hi))
    return n


def validate_params(action: Action, raw: dict) -> dict:
    """按目录声明校验并归一参数，返回**可直接用于渲染**的字典。

    🔴 规则：
      · 未在 params 里声明的键**直接拒绝**（防 AI 塞多余字段绕过模板）
      · required 缺失 → 报错；optional 缺失 → 用 default，没 default 就不放进结果
      · 每种 type 走自己的归一函数

    抛 `ActionError` 时消息是**给 AI 看的**（要能据此改参数重试），所以写具体。
    """
    if not isinstance(raw, dict):
        raise ActionError("参数必须是一个对象，实际是 %s" % type(raw).__name__)
    out = {}
    unknown = [k for k in raw if k not in action.params]
    if unknown:
        raise ActionError(
            "动作 %r 不认识这些参数：%s（可用：%s）"
            % (action.name, ", ".join(sorted(unknown)), ", ".join(sorted(action.params)))
        )
    for pname, spec in action.params.items():
        if not isinstance(spec, dict):
            raise ActionError("动作 %r 的参数 %s 声明不是映射" % (action.name, pname))
        has = pname in raw and raw[pname] not in (None, "")
        if not has:
            # ⚠️ **有 default 就不算必填**：`required: true` + `default` 一起写
            #    是自相矛盾的声明（既有默认值又强制给），按 default 走，
            #    否则 `count: {required: true, default: 1}` 这种写法永远报缺参。
            if "default" in spec:
                # 🔴 **default 也要过 `_coerce`**（2026-10-16 真机前抓到）：
                #    YAML 里的 `true` 是 Python `bool`，直接塞进结果后
                #    `render_command` 拿 `str(v)` 拼模板 ⇒ `"True"`（大写 T），
                #    而 Brigadier 的 readBoolean 只认小写 ⇒ **整条命令报
                #    readerInvalidBool**，效果永远加不上（静默）。
                #    `int` 的 default 同理（"600" 与 600 混用会出别的问题）。
                out[pname] = _coerce(spec, spec["default"], pname)
            elif spec.get("required"):
                raise ActionError("动作 %r 缺少必填参数 %s" % (action.name, pname))
            continue
        out[pname] = _coerce(spec, raw[pname], pname)
    if action.name == "trade_item":
        take = out.get("take") or []
        keep = out.get("keep") or []
        items = out.get("items") or []
        if not take and not keep:
            raise ActionError("take 与 keep 至少要填一个:"
                              "交出东西用 take,改已有装备用 keep;"
                              "凭空给新物品请用 fill_item")
        # 🔴 槽位冲突（2026-10-20 最终审查）：MC 预校验逐条独立看，
        #    两组同槽会都看到原数量、都通过；执行时第一组清掉物品，
        #    第二组失败 ⇒ 交易中止但物品已扣。必须在参数层直接拒绝。
        take_slots = [entry["slot"] for entry in take]
        keep_slots = [entry["slot"] for entry in keep]
        for pname, slots in (("take", take_slots), ("keep", keep_slots)):
            dup = sorted({s for s in slots if slots.count(s) > 1})
            if dup:
                raise ActionError(
                    "%s 里槽位重复：%s。同一格只能出现一次，"
                    "请把数量合并到 count" % (pname, "、".join(dup)))
        both = sorted(set(take_slots) & set(keep_slots))
        if both:
            raise ActionError(
                "take 与 keep 不能填同一个槽位：%s" % "、".join(both))
        all_slots = take_slots + keep_slots
        if "weapon.mainhand" in all_slots:
            hotbars = sorted({s for s in all_slots if s.startswith("hotbar.")})
            if hotbars:
                raise ActionError(
                    "take/keep 里同时出现 weapon.mainhand 与 %s："
                    "先用 inspect_items 查清，weapon.mainhand 与 hotbar.N "
                    "是同一格，只能选一个写法" % "、".join(hotbars))
        # components 只作用于 keep；给了组件却没有 keep 时，take 的 clear
        # 照样执行 ⇒ 玩家失去物品，而 AI 以为改过了（静默故障）。
        if out.get("components") and not keep:
            raise ActionError(
                "components 只能配合 keep 使用：没有 keep 时不要填 "
                "components（凭空给带组件的物品请写进 items 的 components）")
        if int(out.get("price") or 0) > 0:
            if not take:
                raise ActionError("price 为正数只用于收礼：必须填 take，"
                                  "keep 与 items 都不能填")
            if keep or items:
                raise ActionError("price 为正数只用于收礼："
                                  "keep 与 items 都不能填")
        if keep and not out.get("components"):
            raise ActionError("填了 keep 就必须给 components："
                              "说清要改哪几项")
        # keep 是「改已有装备」，不是批量消耗：数量一律 1。
        for entry in keep:
            entry["count"] = 1
    if action.name == "fill_item":
        if int(out.get("price") or 0) > 0:
            raise ActionError("fill_item 的 price 只能是负数（消耗）；"
                              "玩家白得好感只有 trade_item 的收礼形态")
    return out


def _validate_components_ir(value):
    """校验组件 IR。ComponentError 的消息本就给 AI 看，包成 ActionError。"""
    try:
        return IC.validate_components(component_registry(), value,
                                      scope="pending")
    except IC.ComponentError as e:
        raise ActionError(str(e))


def _coerce(spec: dict, value, pname: str):
    """把单个参数值按类型归一。"""
    t = str(spec.get("type") or "str")
    if t == "player":
        return normalize_player(value)
    if t == "item_id":
        return normalize_item_id(value)
    if t == "int":
        return normalize_int(value, spec.get("min"), spec.get("max"))
    if t == "item_list":
        # 只做**校验**（坏条目立刻报），返回值仍是原串 —— 展开成条目在
        # `expand_item_list` 里做（那时才知道要不要带显示名）。
        expand_item_list(value)
        return str(value).strip()
    if t == "slot_list":
        # 🔴 2026-10-11：这一支原先**漏了** —— `modify_item` 的 `targets`
        #    永远过不了校验，导致该动作从上线起就 100% 不可用。
        #    真机日志里 AI 试了 7 种形状全被拒（其中一种是**对的**），
        #    因为报错说的是「类型不受支持」，它只能去猜数组/字典。
        #    只做**校验**（坏槽位立刻报，报错里列出可用槽位），
        #    返回值仍是原串 —— 展开成条目在 `expand_slot_list` 里做。
        expand_slot_list(value)
        return str(value).strip()
    if t == "duration":
        return normalize_duration(value, spec.get("min"), spec.get("max"))
    if t == "bool":
        return normalize_bool(value)
    if t == "coord":
        return normalize_coord(value)
    if t == "components":
        return normalize_components(value)
    if t == "str":
        s = str(value)
        mx = spec.get("max_len")
        if isinstance(mx, int) and len(s) > mx:
            raise ActionError("参数 %s 太长（%d > %d）" % (pname, len(s), mx))
        return s
    if t == "items":
        if not isinstance(value, list) or not value:
            raise ActionError("items 必须是非空数组")
        out = []
        for i, raw in enumerate(value, 1):
            if not isinstance(raw, dict):
                raise ActionError("items 第 %d 项必须是对象" % i)
            bad = [k for k in raw if k not in
                   ("id", "count", "display_name", "components")]
            if bad:
                raise ActionError("items 第 %d 项不认识字段 %s"
                                  % (i, ", ".join(sorted(bad))))
            iid = normalize_item_id(raw.get("id"))
            raw_name = raw.get("display_name")
            if raw_name is not None and not isinstance(raw_name, str):
                raise ActionError("items 第 %d 项的 display_name 必须是字符串" % i)
            name = (raw_name or "").strip()
            if not name:
                raise ActionError("items 第 %d 项缺少 display_name" % i)
            if len(name) > 24:
                raise ActionError("items 第 %d 项的 display_name 太长" % i)
            cnt = normalize_int(raw.get("count", 1), 1, 6400)
            entry = {"id": iid, "count": cnt, "name": name}
            if "components" in raw:
                comps = raw["components"]
                # 空对象 / 非对象 / 不认识的组件都要在发卡前报出来，
                # 不能因为 falsy 就静默丢弃。校验后仍存原样（渲染在 Task 6）。
                _validate_components_ir(comps)
                entry["components_ir"] = comps
            out.append(entry)
        return out
    if t == "slot_targets":
        if not isinstance(value, list) or not value:
            raise ActionError("%s 必须是非空数组" % pname)
        out = []
        for i, raw in enumerate(value, 1):
            if not isinstance(raw, dict):
                raise ActionError("%s 第 %d 项必须是对象" % (pname, i))
            bad = [k for k in raw if k not in ("slot", "count", "display_name")]
            if bad:
                raise ActionError("%s 第 %d 项不认识字段 %s"
                                  % (pname, i, ", ".join(sorted(bad))))
            slot = str(raw.get("slot") or "").strip()
            if slot not in _SLOTS:
                raise ActionError("%s 第 %d 项的 slot %r 不认识。可用：%s"
                                  % (pname, i, slot,
                                     "、".join(sorted(_SLOTS))))
            try:
                cnt = normalize_int(raw.get("count", 1), 1, 6400)
            except ActionError as e:
                raise ActionError("%s 第 %d 项的 count 无效：%s"
                                  % (pname, i, e))
            raw_name = raw.get("display_name")
            if raw_name is not None and not isinstance(raw_name, str):
                raise ActionError(
                    "%s 第 %d 项的 display_name 必须是字符串" % (pname, i))
            name = (raw_name or "").strip()
            if len(name) > 24:
                raise ActionError("%s 第 %d 项的 display_name 太长"
                                  % (pname, i))
            entry = {"slot": slot, "count": cnt}
            if name:
                entry["name"] = name
            out.append(entry)
        return out
    if t == "components_ir":
        return _validate_components_ir(value)
    raise ActionError("参数 %s 的类型 %r 不受支持" % (pname, t))


# ---------------------------------------------------------------------------
# 展开成 MC 可执行的 steps + 卡片数据（spec §10）
# ---------------------------------------------------------------------------
#
# 🔴 **为什么由 AstrBot 展开、而不是 MC 端读模板**：
#    MC 端只认识 `check` / `clear` / `give` 三种原子操作，**不认识动作名**。
#    动作定义（这条动作要做什么）只有 AstrBot 一份 —— 加新动作**不用改 MC**，
#    也不存在「两处模板必然漂移」那个坑。
#
# 🔴 **`check` 必须排在所有 `clear` 之前**：
#    实测（Paper 26.3 + 真玩家）`clear <玩家> 钻石 5` 在玩家只有 2 个时
#    **会清光 2 个**（不是原子失败）。所以「够不够」必须**先一次性问清**，
#    全通过才开始扣 —— 否则会出现「扣了一半、后面缺料」的半成品状态。

# 允许寻址的槽位（`modify` 的 targets 与 `item_list` 的槽位寻址共用）。
# **故意不含 `contents`** 这类范围槽 —— 那是多格，语义不清；也不含末影箱等
# 需要在别的容器上操作的槽。
_SLOTS = frozenset(
    ["weapon.mainhand", "weapon.offhand", "armor.head", "armor.chest",
     "armor.legs", "armor.feet"]
    + ["hotbar.%d" % i for i in range(9)]
    + ["inventory.%d" % i for i in range(9, 36)]
)

# 供 AI 查询槽位用的原版指令（MC 26.3）。**AI 没有 26.3 的训练数据**，
# 不能让它自己编 —— 所以写进工具描述，让它照着跑。
SLOT_QUERY_HINT = (
    "想知道玩家身上/背包里到底是什么，先**查**，别猜：\n"
    "  · 手上与身上的装备：data get entity <玩家ID> equipment\n"
    "  · 背包某几格：data get entity <玩家ID> Inventory[{Slot:5b}]（只列了 Slot 5 的那格）\n"
    "  · 交互过的方块（末影箱等）：查不到，别猜\n"
    "⚠️ 26.3 的 `/data get` 读**列表/映射**时会省略元素（约 4 个以上就写成 ...），"
    "所以**逐个槽位查**，不要指望一次读出整背包。"
)


def expand_item_list(raw_value) -> list:
    """把 `id*数量=显示名; id*数量=显示名` 解析成 `[{id, count, name}]`。

    格式（用户 2026-10-10 指定）：
      `minecraft:emerald*8=绿宝石原矿; minecraft:echo_shard*2=回响碎片`

    - 条目用 `;` 分隔
    - 每条：`id [*数量] [=显示名] [|组件]`；数量省略 = 1
    - `|` 之后是**组件块内部**语法（不带外层方括号），见 `normalize_components`
    - **任一坏条目 ⇒ 整体抛错**（fail-closed，与其它参数同口径）

    ⚠️ `|` 只做「切出组件段」，组件内容仍交给 `normalize_components` 校验
    （分号与换行在那里被挡下）。
    """
    s = str(raw_value or "").strip()
    if not s:
        raise ActionError("物品列表不能为空")
    out = []
    for part in s.split(";"):
        piece = part.strip()
        if not piece:
            continue
        comps = ""
        if "|" in piece:
            piece, comps = piece.split("|", 1)
            comps = normalize_components(comps.strip())
        name = ""
        if "=" in piece:
            piece, name = piece.split("=", 1)
            name = name.strip()
            if len(name) > 24:
                raise ActionError("显示名太长（%d > 24）：%r" % (len(name), name))
        count = 1
        if "*" in piece:
            piece, cnt = piece.rsplit("*", 1)
            cnt = cnt.strip()
            if not re.match(r"^\d+$", cnt):
                raise ActionError("数量必须是整数：%r" % cnt)
            count = int(cnt)
            if count < 1:
                raise ActionError("数量必须 >= 1：%d" % count)
        # 🔴 **槽位寻址**（2026-10-12 用户要求）：条目可以写成
        #    `weapon.mainhand=旧剑` —— 表示「他身上那一格的东西」。
        #    **为什么需要**：LLM **读不到**玩家物品的组件，只能看到名字；
        #    而它凭对话猜的组件写进 `pay` 后，按组件匹配必然失败
        #    （「升级我手上这把剑」实测必挂）。用槽位寻址就由**服务器**
        #    去读那一格真实的物品，不用猜。
        key = piece.strip()
        if key in _SLOTS:
            entry = {"slot": key, "count": count, "name": name}
        else:
            entry = {
                "id": normalize_item_id(key),
                "count": count,
                "name": name,
            }
        if comps:
            entry["components"] = comps
        out.append(entry)
    if not out:
        raise ActionError("物品列表解析后是空的：%r" % s)
    return out


def expand_slot_list(raw_value) -> list:
    """把 `槽位=显示名; 槽位=显示名` 解析成 `[(slot, name)]`。

    用于 `modify_item` 的批量改（「给身上全套装备改名」）：
        `armor.head=神级头盔; armor.chest=神级胸甲`
    显示名可省（`armor.head`）。槽位必须**在已知清单里** —— fail-closed。
    """
    s = str(raw_value or "").strip()
    if not s:
        raise ActionError("槽位列表不能为空")
    out = []
    for part in s.split(";"):
        piece = part.strip()
        if not piece:
            continue
        name = ""
        if "=" in piece:
            piece, name = piece.split("=", 1)
            name = name.strip()
            if len(name) > 24:
                raise ActionError("显示名太长（%d > 24）：%r" % (len(name), name))
        slot = piece.strip()
        if slot not in _SLOTS:
            raise ActionError(
                "槽位 %r 不认识。可用：%s" % (slot, "、".join(sorted(_SLOTS))))
        out.append((slot, name))
    if not out:
        raise ActionError("槽位列表解析后是空的：%r" % s)
    return out


# 允许 modify 的槽位。**故意不含 `contents` 这类范围槽**（那是多格，
# `setItem` 语义不清），也不含末影箱等需要在别的容器上操作的槽。
def expand_steps(action: "Action", values: dict) -> list:
    """按 `action.apply` 把动作展开成 MC 可执行的步骤列表。

    每步形如 `{"op": "check"|"clear"|"give", "item": ..., "count": ...,
    "name": ...}`。`name` 只用于 MC 端「材料不足」的私聊文案。

    `apply` 里的 `from` 指向某个**参数名**，其值可以是：
      · `item_list`（解析成多条，每样一条 step）
      · `item_id`（单条）
    """
    rules = action.apply
    if not isinstance(rules, list):
        raise ActionError("动作 %r 的 apply 不是列表" % action.name)
    if not rules:
        # ⚠️ **空 apply 是合法的**：只改好感、不动游戏（`refuse_gift`）。
        #    parse_actions 已经区分过「没写」与「显式空」了。
        return []
    steps = []
    checks = []
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise ActionError("动作 %r 的第 %d 条 apply 不是映射" % (action.name, i + 1))
        op = str(rule.get("op") or "")
        if op not in STEP_OPS:
            raise ActionError(
                "动作 %r 的 apply 里 op 只能是 %s，实际 %r"
                % (action.name, "/".join(STEP_OPS), op))
        src = str(rule.get("from") or "")
        spec = action.params.get(src)
        if spec is None:
            raise ActionError("动作 %r 的 apply 指向了不存在的参数 %r" % (action.name, src))
        val = values.get(src)
        if val in (None, ""):
            continue
        typ = str(spec.get("type") or "str")

        # ---- command：不引用参数，展开成**动作自己的 template** ----
        # 🔴 **为什么必须有这个 op**：`template` 与 `confirm` 共存在旧写法下会
        #    **静默失灵** —— `apply` 默认成空列表 ⇒ steps 为空 ⇒
        #    `actions.offer_action_confirm` 走「空 steps 立即结算」的分支，
        #    命令永远不执行。有了这个 op，模板才走得进确认卡那条路。
        #    `from` 必须指向**某个已声明参数**（规则统一的形状），
        #    约定填 `player`；真正的文本来自 `template`。
        if op == "command":
            steps.append({"op": "command", "cmd": render_command(action, values)})
            continue

        # ---- slot_targets：`take`（check/clear）与 `keep`（modify） ----
        # 🔴 按**当前规则自己的 op** 分派，不向前扫描 `apply`：扫描会让
        #    「第一条引用该参数的规则」吞掉后续规则（check 被替换成 modify、
        #    第二条 modify 的 components_from 被静默丢弃），且步骤生成位置
        #    也不再看 apply 顺序。modify 必须放在下面通用的 `op == "modify"`
        #    分支之前，否则 `keep` 会掉进「只能引用 slot_list」的报错里。
        if typ == "slot_targets" and op == "modify":
            comps_from = str(rule.get("components_from") or "")
            if not comps_from:
                raise ActionError(
                    "动作 %r 的 modify 没有 components_from" % action.name)
            if comps_from not in action.params:
                raise ActionError(
                    "动作 %r 的 modify 里 components_from 指向了不存在的参数 %r"
                    % (action.name, comps_from))
            ir = values.get(comps_from) or {}
            for it in val:
                try:
                    raw = IC.render_components(
                        component_registry(), ir, scope=it["slot"])
                except IC.ComponentError as e:
                    raise ActionError(str(e))
                step = {"op": "modify", "slot": it["slot"], "raw": raw}
                if it.get("name"):
                    step["name"] = it["name"]
                steps.append(step)
            continue
        if typ == "slot_targets":
            for it in val:
                step = {"op": op, "slot": it["slot"], "count": it["count"]}
                if it.get("name"):
                    step["name"] = it["name"]
                (checks if op == "check" else steps).append(step)
            continue
        # ---- items：每个条目自带组件，按物品 ID 裸名做作用域 ----
        if typ == "items":
            for it in val:
                step = {"op": op, "item": it["id"], "count": it["count"],
                        "name": it["name"]}
                if it.get("components_ir"):
                    step["components"] = IC.render_components(
                        component_registry(), it["components_ir"],
                        scope=it["id"].split(":")[-1])
                (checks if op == "check" else steps).append(step)
            continue
        # ---- modify：`from` 指向 slot_list（`槽位=显示名`），组件来自另一个参数 ----
        if op == "modify":
            if typ != "slot_list":
                raise ActionError(
                    "动作 %r 的 modify 步骤只能引用 slot_list 参数，实际 %r"
                    % (action.name, typ))
            comps_from = str(rule.get("components_from") or "")
            comps = ""
            if comps_from:
                if comps_from not in action.params:
                    raise ActionError(
                        "动作 %r 的 modify 里 components_from 指向了不存在的参数 %r"
                        % (action.name, comps_from))
                comps = str(values.get(comps_from) or "")
            for slot, name in expand_slot_list(val):
                st = {"op": "modify", "slot": slot, "raw": comps}
                if name:
                    st["name"] = name
                steps.append(st)
            continue
        if typ == "item_list":
            items = expand_item_list(val)
        elif typ == "item_id":
            # 数量可能来自另一个参数（`give_item` 的 item 与 count 是分开的两个参数）
            cnt_from = str(rule.get("count_from") or "")
            if cnt_from:
                if cnt_from not in action.params:
                    raise ActionError(
                        "动作 %r 的 apply 里 count_from 指向了不存在的参数 %r"
                        % (action.name, cnt_from)
                    )
                try:
                    cnt = int(values.get(cnt_from) or 1)
                except (TypeError, ValueError):
                    raise ActionError(
                        "动作 %r 的 %s 不是整数，无法当数量" % (action.name, cnt_from)
                    )
            else:
                try:
                    cnt = int(rule.get("count") or 1)
                except (TypeError, ValueError):
                    raise ActionError(
                        "动作 %r 的 apply 里 count 必须是整数" % action.name
                    )
            entry = {"id": str(val), "count": cnt, "name": ""}
            # 组件来自另一个参数（`give_item` 的 item 与 components 是分开的）
            cf2 = str(rule.get("components_from") or "")
            if cf2:
                if cf2 not in action.params:
                    raise ActionError(
                        "动作 %r 的 apply 里 components_from 指向了不存在的参数 %r"
                        % (action.name, cf2))
                comps2 = str(values.get(cf2) or "").strip()
                if comps2:
                    entry["components"] = comps2
            items = [entry]
        elif typ == "slot_list":
            # 只有 modify 用得上；别的 op 引用它是配置错误
            raise ActionError(
                "动作 %r 的 %s 步骤引用了 slot_list 参数，但只有 modify 能用它"
                % (action.name, op))
        else:
            raise ActionError(
                "动作 %r 的 apply 只能引用 item_list / item_id（或 modify 用 "
                "slot_list），实际是 %r" % (action.name, typ)
            )
        for it in items:
            if "slot" in it:
                # 槽位寻址的条目：**只给槽位**，物品由 MC 端去读
                step = {"op": op, "slot": it["slot"], "count": it["count"]}
                if it.get("name"):
                    step["name"] = it["name"]
                (checks if op == "check" else steps).append(step)
                continue
            step = {"op": op, "item": it["id"], "count": it["count"]}
            if it.get("name"):
                step["name"] = it["name"]
            if it.get("components"):
                step["components"] = it["components"]
            # ⚠️ 所有 check 收进前面的桶，保证「全查完才扣」
            (checks if op == "check" else steps).append(step)
    return checks + steps


# 原版效果 ID → 中文名。**只影响显示**，不动注入命令的 `{effect}`。
# 40 个原版效果，取自 26.3 的 `net/minecraft/world/effect/MobEffects.java`
# （全部 register 名，逐个核对过）。
_EFFECT_NAMES = {
    "speed": "速度", "slowness": "缓慢", "haste": "急迫",
    "mining_fatigue": "挖掘疲劳", "strength": "力量",
    "instant_health": "瞬间治疗", "instant_damage": "瞬间伤害",
    "jump_boost": "跳跃提升", "nausea": "反胃", "regeneration": "生命恢复",
    "resistance": "抗性提升", "fire_resistance": "抗火",
    "water_breathing": "水下呼吸", "invisibility": "隐身",
    "blindness": "失明", "night_vision": "夜视", "hunger": "饥饿",
    "weakness": "虚弱", "poison": "中毒", "wither": "凋零",
    "health_boost": "生命提升", "absorption": "伤害吸收",
    "saturation": "饱和", "glowing": "发光", "levitation": "飘浮",
    "luck": "幸运", "unluck": "霉运", "slow_falling": "缓降",
    "conduit_power": "潮涌能量", "dolphins_grace": "海豚的恩惠",
    "bad_omen": "不祥之兆", "hero_of_the_village": "村庄英雄",
    "darkness": "黑暗", "trial_omen": "试炼之兆", "raid_omen": "袭击之兆",
    "wind_charged": "蓄风", "weaving": "织网", "oozing": "渗浆",
    "infested": "寄生", "breath_of_the_nautilus": "鹦鹉螺之息",
}


def effect_display_name(effect_id) -> str:
    """效果 ID → 中文名。认不出来（如模组效果）就原样返回。

    ⚠️ 只有 `minecraft:` 命名空间走表；别的命名空间一律原样 ——
    模组效果的中文名插件无从知道，显示原文 ID 至少是**确定**的。
    """
    key = str(effect_id or "").strip()
    if not key:
        return ""
    if ":" in key:
        ns, path = key.split(":", 1)
        if ns != "minecraft":
            return key
        key = path
    return _EFFECT_NAMES.get(key, str(effect_id))


def action_display_name(action, values: dict) -> str:
    """这次动作该显示的中文名（卡片行与 `done` 的 `{display_name}` 共用）。

    优先级：
      ① `display_name` 参数（AI 给的词）
      ② `fallback_display_name` 参数（AI 给的兜底中文名）
      ③ `effect` 参数查内置效果表（只 `apply_effect` 有）
      ④ 空串

    ⚠️ 这是**动作级**的名字，不是某个物品的名字 —— 物品名另有一条
    「物品自己的 `custom_name` 优先」的链，那在 MC 端（只有它能读物品）。
    """
    if action is None:
        return ""
    for k in ("display_name", "fallback_display_name"):
        v = str((values or {}).get(k) or "").strip()
        if v:
            return v
    eff = str((values or {}).get("effect") or "").strip()
    if eff:
        return effect_display_name(eff)
    return ""


def render_done_items(action: "Action", values: dict) -> str:
    """把动作**产出**的物品渲染成一行显示名，供 `done` 播报的 `{items}` 用。

    🔴 **为什么需要它**：原先 `done` 模板只有 `{item}`，那给的是**物品 ID**
    （`minecraft:iron_ingot`）—— 2026-10-11 用户报「公屏播报显示的是物品 id
    而不是显示名」。显示名的来源按优先级：

      1. `display_name` 参数（单物品动作才有，如 give_item）
      2. 物品条目自带的显示名（`item_list` 的 `=显示名` 段）
      3. 物品 ID（兜底）

    ⚠️ 只取**产出**那侧 —— 取哪些参数由 `Action.done_items_from` 决定
    （`swap_items` 设成 `[gain]`，因为 `pay` 是玩家上交的，
    不该出现在「获得」播报里）。
    """
    entries = render_done_item_entries(action, values)
    return " ".join("⌜%s⌝ ×%d" % (e["name"], e["count"]) for e in entries)


def render_done_item_entries(action: "Action", values: dict) -> list:
    """同上的**结构化**版本：`[{id, count, name, components?}]`。

    `render_done_items` 只是把它拼成字符串。拆出来是因为**播报要带 hover**
    （用户 2026-10-11：「同意确认卡片之后发的那条公告也把提到的物品用蓝色
    字体显示，同时添加 hover 显示 show_item 详细信息」）——
    那样 MC 端需要拿到 `id` 与 `components`，光有一行文字办不到。
    """
    out = []
    for pname in (action.done_items_from or ["item"]):
        spec = action.params.get(pname)
        if spec is None:
            continue
        val = values.get(pname)
        if val in (None, ""):
            continue
        ptype = str(spec.get("type") or "")
        if ptype == "item_list":
            shared = str(values.get("display_name") or "").strip()
            for it in expand_item_list(val):
                # ⚠️ 条目可能是**槽位寻址**（只有 `slot`，没有 `id`）——
                #    播报拿不到物品 ID（那是服务器才知道的），用显示名兜底。
                key = it.get("id") or it.get("slot") or "?"
                e = {"count": it["count"], "name": it.get("name") or shared or key}
                if it.get("id"):
                    e["id"] = it["id"]
                if it.get("slot"):
                    e["slot"] = it["slot"]
                if it.get("components"):
                    e["components"] = it["components"]
                out.append(e)
        elif ptype == "slot_list":
            # 🔴 2026-10-16 补：原先这里**没有 slot_list 分支** ⇒ `modify_item`
            #    的 `done_items_from: [targets]` 拿不到任何条目，`{items}` 渲染成
            #    空串（公屏成了「花费 3 好感修改了物品」，改的是哪件完全没说）。
            #    槽位寻址的条目**只有 slot**（物品由 MC 端去读），所以 name 用
            #    AI 填的显示名；MC 端拿 `slot` 去读真实那件造 hover。
            for slot, nm in expand_slot_list(val):
                e = {"count": 1, "name": nm or slot, "slot": slot}
                out.append(e)
        elif ptype == "item_id":
            # 数量可能来自另一个参数（同 expand_steps 的 count_from）
            cnt = 1
            for rule in action.apply:
                if (isinstance(rule, dict) and rule.get("from") == pname
                        and rule.get("count_from")):
                    try:
                        cnt = int(values.get(rule["count_from"]) or 1)
                    except (TypeError, ValueError):
                        cnt = 1
                    break
            name = str(values.get("display_name") or "").strip() or str(val)
            e = {"id": str(val), "count": cnt, "name": name}
            comps = _components_param_for(action, pname, values)
            if comps:
                e["components"] = comps
            out.append(e)
        elif ptype == "slot_targets":
            # take（上交）与 keep（改）都说清是哪一格、几件；
            # 条目没有物品 ID（物品由 MC 端按 slot 去读），名字用 AI 填的。
            for it in val:
                out.append({"count": it["count"],
                            "name": it.get("name") or it["slot"],
                            "slot": it["slot"]})
        elif ptype == "items":
            for it in val:
                e = {"id": it["id"], "count": it["count"],
                     "name": it["name"]}
                if it.get("components_ir"):
                    e["components"] = IC.render_components(
                        component_registry(), it["components_ir"],
                        scope=it["id"].split(":")[-1])
                out.append(e)
    return out


def _components_param_for(action: "Action", pname: str, values: dict) -> str:
    """`apply` 里为这个参数声明的 `components_from` 指向哪个参数 —— 取它的值。

    卡片把组件一并交给 MC 端，它据此造**带完整组件的 hover**
    （与玩家在物品栏里悬停所见一致）。

    找不到就返回空串 —— 那种情况卡片只显示裸物品，
    由 MC 端自己想办法（`modify_item` 的 `slot_list` 就是如此：
    它从玩家真实物品上读，见 build_card 里的 `slots`）。
    """
    for rule in action.apply:
        if (isinstance(rule, dict) and rule.get("from") == pname
                and rule.get("components_from")):
            return str(values.get(rule["components_from"]) or "").strip()
    return ""


def build_card(action: "Action", values: dict, cost: int) -> dict:
    """产出给 MC 端渲染卡片的**数据**（不是 tellraw JSON）。

    MC 端用 Adventure 构造可点击组件 —— 它能把 token 捕获进闭包，
    所以**不需要计分板**（见 spec §10.5）。
    """
    spec = action.card if isinstance(action.card, dict) else {}
    title = str(spec.get("title") or action.label or action.name)
    lines = []

    # 🔴 `display_name` 是**物品的显示名**，不是一条独立信息 ——
    #    2026-10-11 真机截图：收下礼物卡片出现了
    #      `[minecraft:diamond] ×2` 紧跟一行 `display_name: 钻石`。
    #    正确做法是拿它当物品的显示名 ⇒ 卡片显示 `[钻石] ×2`。
    #    MC 端已经是这个优先级（`it["name"]` 非空就用它），这边只是没喂。
    #
    # 🔴 2026-10-16：AI 说的中文名有**两档**，必须分开发 ——
    #    · `display_name`：AI 给**新物品**起的名字，优先级**最高**
    #      （`give_item` 凭空造的那件，物品自己还没有 custom_name）
    #    · `fallback_display_name`：**只在物品自己没有 custom_name 时**才用
    #    两者合成一个字段的话，MC 端的链会变成「AI 兜底名 > custom_name」——
    #    改了名的剑会显示「钻石剑」而不是真名「龙鳞」，与用户规格相反。
    explicit_name = str(values.get("display_name") or "").strip()
    fallback_name = str(values.get("fallback_display_name") or "").strip()
    # 卡片上的**非物品**文本（`apply_effect` 的效果名）用合起来的那份 ——
    # 那里没有「物品自己的名字」这一层，谁给的名字都一样。
    shared_name = action_display_name(action, values)

    # 物品类参数：按声明顺序，每个 item_list / item_id 出一行
    for pname, pspec in action.params.items():
        val = values.get(pname)
        if val in (None, ""):
            continue
        ptype = str(pspec.get("type") or "")
        if ptype == "slot_list":
            # 改哪几个槽位（`modify_item` 的 targets）。
            # 🔴 **出两行**（用户 2026-10-12）：改东西时卡片只写一句
            #    「修改物品 + 显示名」看不出改前改后。现在：
            #      · 「当前」—— MC 端按 `slot` 去读玩家**真实**那件
            #        （改的是他身上那件，组件只有服务器知道）
            #      · 「改成」—— 同一件为基底 + LLM 给的组件
            #        （MC 端走 `buildMergedItem`，与真正执行时**同口径**）
            #    两行都是普通 `items` 条目 ⇒ 自动带 `show_item` 悬停。
            #    ⚠️ 条目的 `slot` 是新的取值路径：MC 端据此取基底物品
            #      （有 `components` 就再套上去）。
            pairs = expand_slot_list(val)

            def _slot_entry(s, n):
                e = {"slot": s, "name": n or ""}
                if fallback_name:
                    e["fallback_display_name"] = fallback_name
                return e

            lines.append({
                "label": str(spec.get("current_label") or "当前"),
                "items": [_slot_entry(s, n) for s, n in pairs],
            })
            comps = _components_param_for(action, pname, values)
            if comps:
                lines.append({
                    "label": str(spec.get("modified_label") or "改成"),
                    "items": [dict(_slot_entry(s, n), components=comps) for s, n in pairs],
                })
            continue
        if ptype == "slot_targets":
            if pname == "keep":
                # 「当前 / 改成」两行（与 slot_list 的 modify_item 同口径）：
                # 当前行只给 slot，MC 端去读玩家真实那件（组件只有服务器知道）；
                # 改成行是同一件为基底 + LLM 给的组件。
                lines.append({
                    "label": str(spec.get("current_label") or "当前"),
                    "card_label": pname,
                    "items": [{"slot": it["slot"],
                               "name": it.get("name") or ""}
                              for it in val],
                })
                ir = values.get("components") or {}
                mod_items = []
                for it in val:
                    try:
                        raw = IC.render_components(
                            component_registry(), ir, scope=it["slot"])
                    except IC.ComponentError as e:
                        # 与 expand_steps 同口径：校验失败就在发卡前报
                        # ActionError，别把 ComponentError 漏给调用方。
                        raise ActionError(str(e))
                    mod_items.append({"slot": it["slot"],
                                      "name": it.get("name") or "",
                                      "components": raw})
                lines.append({
                    "label": str(spec.get("modified_label") or "改成"),
                    "card_label": pname,
                    "items": mod_items,
                })
            else:
                lines.append({
                    "label": str(spec.get(pname + "_label")
                                 or pspec.get("label") or pname),
                    "card_label": pname,
                    "items": [{"slot": it["slot"],
                               "name": it.get("name") or "",
                               "count": it["count"]} for it in val],
                })
            continue
        if ptype == "items":
            entries = []
            for it in val:
                e = {"id": it["id"], "count": it["count"],
                     "name": it["name"]}
                # 组件一并给 MC 端，卡片据此造**带完整组件的 hover**。
                # 漏了它，玩家悬停看到的是裸物品，与到手的不是同一件。
                if it.get("components_ir"):
                    e["components"] = IC.render_components(
                        component_registry(), it["components_ir"],
                        scope=it["id"].split(":")[-1])
                entries.append(e)
            lines.append({
                "label": str(spec.get(pname + "_label")
                             or pspec.get("label") or pname),
                "card_label": pname, "items": entries})
            continue
        if ptype == "item_list":
            items = expand_item_list(val)
            # 条目的 `=显示名` 优先；没写的回退共用 `display_name`
            for it in items:
                if not it.get("name") and explicit_name:
                    it["name"] = explicit_name
                if fallback_name:
                    it["fallback_display_name"] = fallback_name
        elif ptype == "item_id":
            # 数量参数（若 apply 里声明了 count_from）—— 卡片要显示真实数量
            cnt = 1
            for rule in action.apply:
                if (isinstance(rule, dict) and rule.get("from") == pname
                        and rule.get("count_from")):
                    try:
                        cnt = int(values.get(rule["count_from"]) or 1)
                    except (TypeError, ValueError):
                        cnt = 1
                    break
            entry = {"id": str(val), "count": cnt, "name": explicit_name}
            # `fallback_display_name` 单独发：MC 端**只在物品没有 custom_name
            # 时**才用它（规格：有 custom_name 就用 custom_name）。
            if fallback_name:
                entry["fallback_display_name"] = fallback_name
            # 🔴 组件一并给 MC 端 —— 它用 `ItemStack.asHoverEvent()` 造 hover，
            #    于是玩家悬停看到的是**带名字/附魔的那件**，不是裸物品。
            #    （改前只给了 id ⇒ hover 是普通版本，玩家只能从下面的
            #      component 文本栏看出「其实有名字」，用户 2026-10-11 报的正是这个）
            comps = _components_param_for(action, pname, values)
            if comps:
                entry["components"] = comps
            items = [entry]
        else:
            continue
        lines.append({
            # 标签可用 card.<参数名>_label 覆盖，否则用参数名
            "label": str(spec.get(pname + "_label") or pspec.get("label") or pname),
            "items": items,
        })

    # 非物品参数里显眼的也带上（如改名动作的 custom_name）
    # ⚠️ **`display_name` 除外**：它已经当物品显示名用掉了，再加一行就是重复
    # ⚠️ **`components` 也不再出行**（用户 2026-10-11）：hover 现在能看全，
    #    再拿一排 `改成: custom_name={...}` 的原始组件文本是噪声。
    # ⚠️ 标量类型都出一行（`str` / `coord` / `dimension` / `player`）——
    #    2026-10-11 加传送动作时发现：只认 `str` 会让 `coord` 与 `target`
    #    都不显示，**确认卡是空的**。`player` 排除的是主接收者（那是卡片的
    #    沉默前提，不是要确认的信息），`target` 这种**另一个**玩家要显示。
    # 🔴 **数字类（int / duration）只有显式标了 `show_on_card` 才上卡**
    #    （2026-10-16 加 apply_effect 时引入）。不能「凡是 int 都上卡」——
    #    那会让 `modify_item` 忽然多出一行 `cost: 3`（它是内部参数，不是
    #    玩家要看的信息），也会把 `swap_items` 的 cost 重复一遍。
    for pname, pspec in action.params.items():
        ptype = str(pspec.get("type") or "")
        if pname == "player" or pname in (
                "display_name", "fallback_display_name", "components"):
            continue
        numeric = ptype in ("int", "duration")
        if numeric:
            if not pspec.get("show_on_card"):
                continue
        elif ptype == "bool":
            # 布尔**默认不上卡**（`hide_particles` 的 true/false 对玩家没意义），
            # 要上卡得显式标 `show_on_card: true`。
            if not pspec.get("show_on_card"):
                continue
        elif ptype not in ("str", "coord", "dimension", "player"):
            continue
        val = values.get(pname)
        # 🔴 **数字要如实出行，0 也算**：`amplifier` 的 0 就是「等级 I」，
        #    把它当空值跳过，卡片上就只剩「持续」没有「等级」，玩家看不出
        #    给的是几级。字符串仍按老口径跳过空串。
        if numeric:
            if val in (None, ""):
                continue
        elif not val:
            continue
        # 🔴 `apply_effect` 的 `effect` 参数**要显示中文名**（2026-10-16）：
        #    否则卡片上是一行 `效果: minecraft:night_vision`，玩家看不懂。
        #    名字来源：AI 给的 `display_name` / `fallback_display_name` 优先，
        #    没给就查内置效果表；表里没有（模组效果）才回落原文 ID。
        #    ⚠️ 这里**不要**再自己调 `effect_display_name` —— 变异验证抓到过：
        #    `shared_name` 已含同一层回落，那样写是**死代码**，守卫分辨不出真假。
        # 标签口径与物品那两支**必须一致**：`card.<参数名>_label` 优先，
        # 其次参数自己的 label，最后才是参数名。
        text = str(val)
        if pname == "effect" and shared_name:
            text = shared_name
        lines.append({
            "label": str(spec.get(pname + "_label") or pspec.get("label") or pname),
            "text": text,
        })

    out = {"title": title, "lines": lines}
    if cost:
        out["cost_value"] = cost
    # 🔴 **按钮 hover 里的 `{cost}` 必须在这里替换掉** —— 2026-10-11 真机暴露：
    #    原样发下去，MC 端只是照字面渲染，玩家看到的是 `{cost}` 这四个字符。
    #    （MC 端不做占位符替换 —— 它不认识卡片里的模板语法。）
    #
    # 🔴 **按实际好感变化选文案**（2026-10-20 用户要求）：收礼是 cost == 0
    #    但 delta = +1/+2，不能显示「无消耗」—— 玩家点完好感确实变了。
    #    所以这里按 delta 的符号分支，而不是只看 cost。
    #    静态配置表达不了三种文案，只能在这里合成。
    delta = None
    try:
        delta = resolve_karma_delta(action, values, cost)
    except ActionError:
        delta = None
    for k in ("confirm_hover", "cancel_hover"):
        if not spec.get(k):
            continue
        tpl = str(spec[k])
        text = tpl.replace("{cost}", str(cost))
        if k == "confirm_hover":
            if delta is not None and delta > 0:
                text = "同意,好感+%d" % delta
            elif delta == 0 and "{cost}" in tpl:
                # 真免费时才说「无消耗」。
                text = text.replace("扣除 0 好感", "无消耗")
        out[k] = text
    return out


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def render_command(action: Action, values: dict, extra: Optional[dict] = None) -> str:
    """按模板渲染出**可下发的指令**（不带前导斜杠，与既有 `cmd` 帧一致）。

    ⚠️ 用**显式替换**而不是 `str.format` —— 与 `main.py` 的 `_fill_placeholders`
    同一课：模板里合法地会含花括号（如未来要插 NBT），`format` 会把它当占位符
    并抛 `KeyError`，然后被兜底成**原样返回**。
    """
    vals = dict(values)
    if extra:
        vals.update(extra)
    text = action.template or ""
    # 条件模板(version 9):点名的参数有值 ⇒ 整条换用它的模板。
    # ⚠️ 判据放在**渲染之前** —— 换晚了会把 `{dimension}` 替换进主模板(主模板
    #    里根本没有这个占位符)，于是 `execute in the_nether run tp` 前面还挂着
    #    一条没被替换掉的 `tp {player} ...`，静默发出两条命令。
    for _ck, _ctpl in (getattr(action, "template_when", None) or {}).items():
        if vals.get(_ck) not in (None, ""):
            text = str(_ctpl)
            break
    if not text:
        # 新形态（apply 展开成 steps）没有模板命令 —— 这不是错误。
        # 调用方（actions.run_action_tool）把空 cmd 当「无需回执的命令」处理。
        return ""
    for k, v in vals.items():
        text = text.replace("{" + str(k) + "}", str(v))
    left = _RE_PLACEHOLDER.findall(text)
    if left:
        # 不该发生（parse_actions 已查过），但渲染前再兜一道——
        # 漏替换的字面量会原样发给玩家，属于静默故障。
        raise ActionError("动作 %r 渲染后仍残留占位符：%s" % (action.name, ", ".join(left)))
    return text


def _signed_price(action: "Action", values: dict) -> int:
    """`signed_price` 的**带符号**价格：正 = 收礼，负 = 消耗。

    只有 `param`（默认 `price`）没填时才查表；**填了就以它为准**（用户
    2026-10-19 裁定）。绝不默认成 0 —— 那等于免费。

    ⚠️ 不用 `ai_cost`：两个新工具的价格参数叫 `price`，而
    `run_action_tool` 传进来的是 `raw_params.get("cost")`，永远是 None。
    """
    pname = str(action.karma.get("param") or "price")
    raw = values.get(pname)
    if raw not in (None, ""):
        v = normalize_int(raw)          # bool / 3.7 / "abc" 一律拒绝
        if v > 0:
            # 收礼只允许 1~2（与 param 模型 schema 的好感语义一致）。
            if v > 2:
                raise ActionError(
                    "参数 %s 的收礼好感只能是 1 或 2，实际 %d" % (pname, v))
            return v
        if v < 0:
            # 消耗上限用既有 normalize_int 口径；max_cost 没写 = 无上限。
            return -normalize_int(-v, 0,
                                  action.karma.get("max_cost"))
        return 0

    items = values.get("items") or []
    # 带组件的物品不是「裸物品」：不能按表价兜底（改名/附魔会有额外价值）。
    # 带 keep 同理：那是在改玩家已有的装备，表里只有裸物品价，
    # 按表价收会少收钱 —— 必须让 AI 自己报价。
    if (len(items) == 1
            and not items[0].get("components_ir")
            and not values.get("keep")
            and items[0].get("id") in action.karma_table):
        price = normalize_int(
            action.karma_table[items[0]["id"]], 0)
        count = normalize_int(items[0].get("count", 1), 1, 6400)
        # 表价乘数量同样受 max_cost 约束（与 Task 7 的 price 口径一致）。
        return -normalize_int(price * count, 0,
                              action.karma.get("max_cost"))
    raise ActionError(
        "需要你按本工具说明报价：把价格写进 %s，消耗时取负数" % pname)


def resolve_karma(action: Action, values: dict, ai_cost=None) -> int:
    """算出这次该扣多少好感。

    两段式（用户 2026-10-10 定案）：
      · `table_then_ai`：**表里有就用表**（忽略 AI 报价）；表里没有则要 AI 报价
      · `fixed`：写死的值
      · `none`：免费
      · `signed_price`：`price` 为正 = 收礼（不产生消耗，且只允许 1~2），
        为负 = 消耗 `abs(price)`（不超过 `max_cost`）；缺 `price` 时单件表内
        物品按表价 × 数量。**填了 `price` 就优先用它，不查表。**

    ⚠️ 表内物品**忽略 AI 报价**是刻意的：否则 AI 报 0 就白拿。表外才信它。
    """
    model = str(action.karma.get("model") or "none")
    if model == "none":
        return 0
    if model == "param":
        # 它不产生「消耗」，只产生带符号的好感变化 —— 见 resolve_karma_delta。
        return 0
    if model == "signed_price":
        v = _signed_price(action, values)
        return abs(v) if v < 0 else 0
    if model == "fixed":
        n = action.karma.get("cost")
        return n if isinstance(n, int) else 0
    # table_then_ai
    table = action.karma_table
    # 用哪个参数查表：目录里可指定（默认 item）
    key_field = str(action.karma.get("table_key") or "item")
    key = values.get(key_field)
    if key is not None and str(key) in table:
        v = table[str(key)]
        return v if isinstance(v, int) else 0
    if ai_cost is None:
        raise ActionError(
            "物品 %r 不在价目表里，需要你按本工具的说明报一个 cost" % (key,)
        )
    return normalize_int(ai_cost, 0, action.karma.get("max_cost"))

def resolve_karma_delta(action: "Action", values: dict, cost: int) -> int:
    """这次动作对好感的**带符号**变化量。

    · 普通动作：**扣** `cost` ⇒ 返回 `-cost`
    · `karma.model: param`（送礼）：**加**玩家参数里的值 ⇒ 返回 `+delta`
    · `karma.model: signed_price`：参数有值就原样返回（带符号），
      没值就用 `-cost`（表价）

    ⚠️ 与 `resolve_karma` 分开：那个管「这次要收多少」（永远非负），
    这个管「好感往哪边动」。合成一个会让 `param` 那套被迫返回负数，
    而 schema 里 `delta` 的 min/max 是按**玩家语义**写的（加 1~2）。
    """
    model = str(action.karma.get("model") or "none")
    if model == "signed_price":
        # 与 resolve_karma 共用同一份解析：两处各写一遍 int(raw) 迟早漂移。
        return _signed_price(action, values)
    if model != "param":
        return -int(cost)
    pname = str(action.karma.get("param") or "")
    if pname not in values:
        raise ActionError(
            "动作 %r 的 karma.model=param 指向参数 %r，但这次没给值"
            % (action.name, pname))
    try:
        return int(values[pname])
    except (TypeError, ValueError):
        raise ActionError(
            "动作 %r 的参数 %s 不是整数，无法当好感变化量" % (action.name, pname))
