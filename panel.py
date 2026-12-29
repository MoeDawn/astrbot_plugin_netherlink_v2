# -*- coding: utf-8 -*-
"""管理面板的**数据整形层**。

本模块只做一件事：把插件的**运行时状态**整形成能直接 `json_response` 出去的形状。
它**不 import web、不 import 插件实例**，所以能脱离 AstrBot 单测。
⚠️ `logger` 必须走 `astrbot.api`（上架规范要求，不得用内置 `logging`）；
单测环境由 `tests/conftest.py` 装最小桩，本模块因此仍可独立 import。

⚠️ 路由前缀必须是**插件名**：dashboard 拿注册时的 route **原样**与
`/api/v1/plugins/extensions/<插件>/<子路径>` 比对（源码是正则，不是 FastAPI）。
不带前缀的路由**永远匹配不上**，而且不报错——只表现为 404。

⚠️ **本模块不产出 `online_seconds`**：`McConn` 上只有 `ws` / `port` /
`port` 三个字段，**没有连接时间戳**，算出不来。`servers_view` 的
`now` 形参因此**当前未被使用**——保留它是为了不改动既定的调用/测试签名
（面板要显示在线时长，得先在 MC 端上报连接时刻，那是另一件事）。
"""

import re
from datetime import datetime

from astrbot.api import logger


# 🔴 必须与 metadata.yaml 的 `name` 一致（守卫 test_plugin_identity_is_the_same_everywhere）。
ROUTE_PREFIX = "astrbot_plugin_netherlink_v2"


def route(sub: str) -> str:
    """拼一条 API 路由。**全项目只此一处**拼路由，免得前缀写漏。"""
    return "/%s/%s" % (ROUTE_PREFIX, str(sub).lstrip("/"))


def servers_view(conns: dict, display_of, now: float) -> list:
    """在线服务器列表。

    ⚠️ 只列**未关闭**的连接：`_mc_conns` 里可能残留已关闭的条目，
    面板按「在不在线」展示，关掉的一律不算在线。
    ⚠️ `id` **就是 MC 上报的 server-name**（2026-10-07 身份改版后
    `server_id = reported`），不是「配置里的名字」——所以**不再单独回一份
    `reported_name`**：那两列会是同一个值，纯重复。
    ⚠️ `display` 走 `transport.server_display`（`ws_ports` 里按端口配的显示名），
    与身份是两回事。
    ⚠️ `now` 目前未使用，见模块 docstring（没有连接时间戳，算不出在线时长）。
    """
    out = []
    for sid, conn in sorted(conns.items()):
        if getattr(conn, "closed", True):
            continue
        out.append({
            "id": str(sid),
            "display": str(display_of(sid)),
            "port": getattr(conn, "port", 0),
        })
    return out


# ---------------------------------------------------------------------------
# 只读面的整形函数
# ---------------------------------------------------------------------------
#
# 共同的约定（四个函数一致，别各写各的）：
#   · 过滤一律**大小写不敏感**的子串匹配（`query.strip().lower()` 后比）——
#     面板是给人用的，没人会照着大小写去搜；空串/纯空白 = 不过滤。
#   · 排序一律**朴素的字符串序**（`sorted(..., key=str)`），不做「数字感知」的
#     自然序。这里排的是身份键（`qq:123` / `mc:Steve`）与玩家名，没有数值语义；
#     要数字序得先定义「哪一段是数字」，那是另一种东西，不该偷偷塞进来。
#   · **坏条目逐条跳过，绝不抛异常**——面板是只读的观测工具，为一条脏数据整个
#     面白掉，比少显示一条糟糕得多。


def _matches(query: str, fields) -> bool:
    """`query` 是否命中 `fields` 里任意一项（大小写不敏感子串）。"""
    return any(query in str(f or "").lower() for f in fields)


def _norm_query(query) -> str:
    """归一 query 参数：None / 非字符串都当空串。**调用方传进来的还没 strip**。"""
    return str(query or "").strip().lower()


def karma_view(records: dict, query: str = "") -> list:
    """好感记录 → `[{"key", "value"}]`，按 key 排序。

    ⚠️ **值原样输出**（`value`），不转换、不四舍五入、不丢非数字——好感值的权威
    来源是配置项 `karma_records`，而**那一项是允许管理员在 WebUI 手改的**。
    手改出一个非数字时，面板应当把它**显示出来**：静默吞掉会让管理员以为记录
    是好的，替它编一个 0 则更糟（凭空多出一条他从未写过的数字）。
    ⚠️ key 一律 `str()`：JSON 对象的键必须是字符串，而配置项手改出来的键未必是。
    ⚠️ 排序用 `key=str` 而不是直接 `sorted(records)`：键类型不齐（手改出来的）
    时后者会抛 `TypeError`，一条脏数据就能让整个面板白掉。
    """
    q = _norm_query(query)
    out = []
    for key in sorted(records, key=str):
        k = str(key)
        if q and q not in k.lower():
            continue
        out.append({"key": k, "value": records[key]})
    return out


def bindings_view(table: dict, query: str = "") -> list:
    """绑定表 → `[{"player", "qq", "qq_name", "servers", "bound_at", "method"}]`。

    ⚠️ 字段归一化口径**与 `bindings.load` 一致**（缺字段按空值补、`servers` 不是
    列表就当空表）——运行期的 `self.bindings.table` 本来就是 `load` 的产物，两边口径
    不同会让「面板看到的」与「实际生效的」悄悄分叉。
    ⚠️ **非字典的值直接跳过**（`bindings.load` 同样逐条丢弃），不让一条脏数据
    把整张表打成 500。
    ⚠️ 过滤只匹配**身份字段**（player / qq / qq_name / servers）：
    `bound_at` 是时间戳、`method` 是内部枚举，拿它们搜会让「9」「auto」这类
    输入命中一大片，对管理员没有意义。
    """
    q = _norm_query(query)
    out = []
    for player in sorted(table, key=str):
        rec = table[player]
        if not isinstance(rec, dict):
            continue
        servers = rec.get("servers")
        row = {
            "player": str(player),
            "qq": str(rec.get("qq") or "").strip(),
            "qq_name": str(rec.get("qq_name") or ""),
            "servers": [str(s) for s in servers] if isinstance(servers, list) else [],
            "bound_at": str(rec.get("bound_at") or ""),
            "method": str(rec.get("method") or ""),
        }
        if q and not _matches(
            q, [row["player"], row["qq"], row["qq_name"]] + row["servers"]
        ):
            continue
        out.append(row)
    return out


def diagnostics_view(admin_mc, admin_qq, group_names, ws_bindings,
                     online_ports=(), gate_servers=None) -> dict:
    """配置诊断：**解析之后**的四项，用来回答「我配的东西到底被读成了什么」。

    这正是启动日志那条「配置解析结果」的可视化版本——排查配置不生效时，
    先看这里，再看 AI 收到的 system 消息。

    ⚠️ `admin_mc` / `admin_qq` 在插件里是 **set**：`json_response` 序列化不了，
    而且 set 的迭代顺序不确定，面板上会「刷新一次换个序」。这里统一成**排序好的
    列表**。
    ⚠️ `ws_bindings` 原样带过（`[(显示名, port), ...]`）——它已经是
    `_parse_ws_ports` 的产物，重排只会引入新的出错点。
    ⚠️ **第一项是显示名，不是身份**（2026-10-07 改版）：内部身份用的是 MC 端
    上报的 `server-name`，而 `ws_ports` 冒号前那段只是**展示用**的显示名。
    ⚠️ 只报这四项。**不顺手加**别的东西（如「面板是否可用」）：这个形状是面板与
    诊断页的接口，多出来的字段没人消费，却会被当成契约的一部分。

    🔴 **`online_ports` 是第一个例外**（2026-10-17 加）：端口绑定这一行要
    标出「这台现在连上了没」。不靠它的话，管理员得在「端口绑定」与「在线服务器」
    两个节之间来回对号，而两处列名都叫「显示名」。
    ⚠️ `ws_bindings` 的**形状不动**（仍是 `[(显示名, 端口)]`）—— 那是既有契约，
    在线状态走**独立字段**。
    🔴 **`gate_servers` 是第二个例外**（2026-12-29 加，第十九轮）：「踢出未绑定玩家的服务器」
    名单解析之后的样子 `{ports: [显示名(端口), ...], unknown: [认不出的条目, ...]}`——
    配了却不生效的条目只在这里和启动日志里看得到。
    """
    return {
        "admin_mc": sorted(str(x) for x in (admin_mc or ())),
        "admin_qq": sorted(str(x) for x in (admin_qq or ())),
        "group_names": {str(k): str(v) for k, v in dict(group_names or {}).items()},
        "ws_bindings": list(ws_bindings or []),
        # 正在连着的端口号（升序）。
        "online_ports": sorted(int(p) for p in (online_ports or ())),
        # 「踢出未绑定玩家的服务器」名单：解析成 显示名(端口)；认不出的条目单列（都原样带过，是字符串）。
        "gate_servers": {
            "ports": [str(x) for x in ((gate_servers or {}).get("ports") or ())],
            "unknown": [str(x) for x in ((gate_servers or {}).get("unknown") or ())],
        },
    }


def audit_view(records: list, query: str = "") -> list:
    """指令审计记录 → 过滤后的列表（**保持入参顺序**）。

    ⚠️ **不重排**：`audit.read_audit` 给的已经是「新的在前」，那是它承诺的语义；
    整形层再排一次就是第二个真源。
    ⚠️ 过滤只看 `initiator` / `cmd` / `event` 三个字段——它们回答的是管理员会问的
    问题（「谁干的」「干了什么」「成了没有」）。`note` 是自由文本，不参与。
    ⚠️ 非字典条目跳过（`read_audit` 只放 dict 进来，但本函数是公开的整形层，
    别的调用方未必守这条）。
    ⚠️ 返回的是**浅拷贝**：面板只做序列化，但调用方就地改一条不该改到审计数组。
    """
    q = _norm_query(query)
    out = []
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        if q and not _matches(
            q, [rec.get("initiator"), rec.get("cmd"), rec.get("event")]
        ):
            continue
        out.append(dict(rec))
    return out


# 一条指令的结局事件（审计里 `event` 的取值）。`request` 是发出那一条，`action` 是工具结算，都不在此列。
_AUDIT_OUTCOMES = ("success", "failed", "rejected")
# 没有 `id` 的旧记录（2026-12-28 之前写的）按「同发起者 + 同指令 + 同服务器 + 这么多秒内」配对。
_AUDIT_PAIR_WINDOW = 60.0


def _audit_ts(value):
    """审计时间戳 → datetime；认不出来返回 None（配对时退回「只看先后」）。"""
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def merge_audit(records: list) -> list:
    """同一条指令的多条审计记录合成一行（**保持入参顺序**，入参应是新的在前）。

    一条指令在 audit.jsonl 里是两条：发出时 `request`，结束时 `success` / `failed` / `rejected`
    之一。面板一行一条指令——否则每条指令都显示两遍（2026-12-28 用户截图）。
    · 合并行以**结局那条**为准（它的 spent / note 才是对的），放在结局那条的位置；发出时间
      放进 `start_ts`，前端只在悬停里显示；
    · 只有 `request` 没有结局（中途崩溃 / 重启，或结局在读取范围之外）→ 原样保留，`event`
      仍是 `request`，前端显示成「已发出·无结果」；
    · 带 `id` 的按 id 配对（2026-12-28 起 commands.py 给同一条指令的记录同一个 id）；没有 `id`
      的旧记录按「同发起者 + 同指令 + 同服务器、结局在发出之后 `_AUDIT_PAIR_WINDOW` 秒内」配对，
      配不上的原样保留；
    · `action`（工具结算）等其它事件不参与合并。
    ⚠️ 返回的是浅拷贝，不动入参。
    """
    recs = [r for r in (records or []) if isinstance(r, dict)]
    n = len(recs)
    merged_at = {}        # 结局那条的位置 → 合并后的行
    absorbed = set()      # 被合并掉的 request 位置

    def pair(req_i, res_i):
        row = dict(recs[res_i])
        if recs[req_i].get("ts"):
            row["start_ts"] = recs[req_i]["ts"]
        merged_at[res_i] = row
        absorbed.add(req_i)

    # 1) 带 id 的：同 id 里最新的那条结局配那条 request
    by_id = {}
    for i, r in enumerate(recs):
        rid = r.get("id")
        if isinstance(rid, str) and rid:
            by_id.setdefault(rid, []).append(i)
    for idxs in by_id.values():
        req = next((i for i in idxs if recs[i].get("event") == "request"), None)
        res = next((i for i in idxs if recs[i].get("event") in _AUDIT_OUTCOMES), None)
        if req is not None and res is not None:
            pair(req, res)

    # 2) 没有 id 的旧记录：从旧到新扫，结局找最近一条还没配对的、同发起者同指令同服务器的 request
    pending = []         # 还没配对的 request 位置，旧的在前
    for i in range(n - 1, -1, -1):
        r = recs[i]
        if r.get("id"):
            continue
        if r.get("event") == "request":
            pending.append(i)
            continue
        if r.get("event") not in _AUDIT_OUTCOMES:
            continue
        for j in range(len(pending) - 1, -1, -1):
            q = recs[pending[j]]
            if (q.get("initiator"), q.get("cmd"), q.get("server")) != (
                    r.get("initiator"), r.get("cmd"), r.get("server")):
                continue
            t0, t1 = _audit_ts(q.get("ts")), _audit_ts(r.get("ts"))
            if t0 is not None and t1 is not None and not (
                    0.0 <= (t1 - t0).total_seconds() <= _AUDIT_PAIR_WINDOW):
                continue
            pair(pending[j], i)
            del pending[j]
            break

    return [merged_at[i] if i in merged_at else dict(recs[i])
            for i in range(n) if i not in absorbed]


# `list` 指令回执里那一行的判据。
#
# 🔴 这条正则的**每一段都是实测出来的**，不是照直觉写的：
#   · 串本身来自真 Paper 26.3 服务端语言文件
#     `assets/minecraft/lang/en_us.json`：
#         commands.list.players = "There are %s of a max of %s players online: %s"
#     服务端指令反馈固定走 en_us（与客户端语言无关），所以这一段是稳定的。
#   · 实测回执（真 Paper 26.3 + 真本插件，A2 取证）：
#         'There are 0 of a max of 5 players online: \n'
#     ⚠️ **结尾带一个 `\n`**（捕获侧拼出来的），所以**不能锚定 `$`**。
#   · **不匹配行尾的玩家名**：有玩家时名字跟在**同一行**（`", "` 连接）——
#     依据是 `ListPlayersCommand` 的字节码，它把整个列表交给
#     `ComponentUtils.formatList(players, DEFAULT_SEPARATOR)`（`", "`）拼成
#     **一个** Component 再套进那条翻译。所以只取「有几个 / 上限多少」，
#     名字留原始输出给管理员自己看。
#   · 用 `search` 而不是 `match`：真实回执可能带前缀/后缀（ANSI、换行）。
# ⚠️ 末尾那段（玩家名列表）**单独捕获**：它可能为空（没人在线时服务端输出
#    `... online: \n`）。用 `([^\n]*)` 而不是 `(.*)`，避免把后续行也吞进来。
_LIST_LINE_RE = re.compile(
    r"There are (\d+) of a max of (\d+) players online:?[ \t]*([^\n]*)"
)

# 控制台渲染是带 ANSI 色序列的（实测服务端日志里就有 SGR 序列）。
# ⚠️ 目前**捕获路径**（Paper / Fabric / NeoForge 三端的 command_result）拿到的
# 都是纯文本，不带 ANSI——这一段是**保险**，防的是将来某端改成直接转控制台输出。
# 只剥 SGR（`ESC [ ... m`），不碰别的转义序列（剥多了反而会改变有意义的字节）。
_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

# MC 的 § 染色码（服务端给在线玩家上色时会带）。只用于**剥掉**，不解析样式。
_SECTION_CODE_RE = re.compile(r"\u00a7.")


def _split_player_names(tail: str) -> list:
    """把「在线: A, B」后面那一段切成名字列表。

    ⚠️ 分隔符是 `", "`（`ComponentUtils.DEFAULT_SEPARATOR`）。按 `,` 切再 strip
    是安全的：MC 正版 ID 只含 `[A-Za-z0-9_]`，不可能出现逗号。
    ⚠️ 名字里可能带 § 染色码（服务端给在线玩家上色时）——剥掉，否则面板上会
    显示成字面乱码。
    """
    out = []
    for part in str(tail or "").split(","):
        name = _SECTION_CODE_RE.sub("", part).strip()
        if name:
            out.append(name)
    return out


def players_view(output) -> dict:
    """`list` 指令的原始回执 → `{"count", "max", "players"}`。

    🔴 **解析不出来就是 `None`，绝不猜**。在线人数是会被人当**事实**看的数字，
    猜错的代价远高于显示「无法解析」——原始输出就在同一个 payload 里，
    管理员自己能看到那一行。同理，本函数**只认**那个实测见过的模式：
    换一种写法（比如将来服务端改了措辞）会走到 `None`，而不是匹配出半个数字。

    `players`（名字列表）的三种取值，**各有含义，别混**：
      · `None` —— 没解析出那一行，或解析出了但**人数 > 0 而名字段是空的**
        （矛盾 ⇒ 宁可不报，也不谎称「没人在线」）；
      · `[]`   —— 解析成功且确实是 0 人；
      · `[...]` —— 解析出的名字，顺序即服务端给的顺序。

    ⚠️ `output` 为 `None`（服务器没回执）也走这条路，不抛异常。
    """
    text = _ANSI_SGR_RE.sub("", str(output or ""))
    m = _LIST_LINE_RE.search(text)
    if not m:
        return {"count": None, "max": None, "players": None}
    count = int(m.group(1))
    names = _split_player_names(m.group(3))
    if count > 0 and not names:
        # 人数说有人、名字段却空着 —— 自相矛盾，不猜
        return {"count": count, "max": int(m.group(2)), "players": None}
    return {"count": count, "max": int(m.group(2)), "players": names}


# ---------------------------------------------------------------------------
# B3：快捷指令（面板按钮）
# ---------------------------------------------------------------------------
#
# 🔴 安全边界**只此一份**：`nl_panel_api.py` 的 `PanelApi.api_commands` 把它原样放进 GET 的返回体，
# 前端因此没有理由不显示它。
# 依据：AstrBot 的 `dashboard/api/plugins.py` 里，`/plugins/extensions/` 的**每一个**
# 端点都声明了 `auth: AuthContext = Depends(require_plugin_scope)`，而
# `require_plugin_scope = ScopeDependency("plugin")`——面板本身就要登录，
# 所以能从这里点出去的指令等同管理员权限（规范 §5.3）。
# ⚠️ 措辞必须点明它**不是**「绕过好感度的后门」：好感度约束的是 **AI 替人执行指令**
# 时的计价，而这里的按钮是管理员**本人**动手，两条路径不同。
QUICK_COMMAND_SECURITY_NOTE = (
    "安全说明：快捷指令由管理员在面板上直接下发，不经 AI 判断、也不消耗好感度。"
    "面板需要登录（AstrBot 的插件扩展接口统一要求 plugin 权限范围），"
    "所以这等同管理员权限。它不是绕过好感度的后门——"
    "好感度管的是 AI 替人执行指令时的计价，而这里的按钮是管理员本人动手，"
    "与 AI 那条路径无关。"
)


def quick_commands_view(entries) -> list:
    """`quick_commands` 配置项 → `[{"index", "name", "cmd", "server"}]`。

    ⚠️ 入参是 `nl_config._quick_command_entries` 归一后的字符串列表——
    **一条条目一个字符串**（列表形态**不按逗号切**：这里每一条是任意指令文本，
    逗号在指令里有意义；理由与取舍都写在那个函数上）。本模块不重复实现那套
    归一，免得两处漂移。
    配置项形态是 `名称|指令|服务器`，**一条记录塞在一个字符串里**——AstrBot 的
    `type: "list"` 没有对象列表控件，全项目的列表项都是纯字符串（9 项无一例外）。

    🔴 **分隔符是竖线，不是冒号**：MC 指令里到处都是冒号（`minecraft:diamond`、
    NBT 的 `{id:"..."}`），照 `_parse_ws_ports` 那样 `rpartition(":")` 会把一条
    指令劈成两半。代价是**指令里不能含竖线**——这条限制如实写在 schema 的 hint
    里，不假装支持。

    ⚠️ 坏条目**跳过并记 warning，绝不抛异常**（同 `_parse_ws_ports` 的口径）：
    配置来自 WebUI 手填，一条写错不该让整个面板白掉。
    ⚠️ `index` 是**解析后**的位置，不是原始配置项里的位置——坏条目被跳过后位置
    会前移。面板按下标下发（`commands/run`），序号若沿用原始位置，跳过一条就会让
    后面**每一条按钮都指向别人的指令**。
    """
    if isinstance(entries, str):
        # 防御性：契约是列表，但单串传进来时按一条条目处理，而不是逐字符遍历
        entries = [entries]
    out = []
    for raw in entries or ():
        text = str(raw).replace("｜", "|").strip()
        if not text:
            continue
        parts = [p.strip() for p in text.split("|")]
        if len(parts) > 3:
            logger.warning(
                "NetherLink: quick_commands 条目里的竖线过多（竖线是分隔符，"
                "指令里不能含它），已跳过: %r" % (text,)
            )
            continue
        name = parts[0]
        cmd = parts[1] if len(parts) > 1 else ""
        server = parts[2] if len(parts) > 2 else ""
        if not name or not cmd:
            logger.warning(
                "NetherLink: quick_commands 条目缺少名称或指令，已跳过: %r" % (text,)
            )
            continue
        out.append({"index": len(out), "name": name, "cmd": cmd, "server": server})
    return out


# 面板里最多存多少条快捷指令（按钮太多页面没法看，也防止把配置文件撑大）
QUICK_COMMAND_LIMIT = 50
# (字段, 报错时的叫法, 最多几个字)：名字是按钮上的字，指令是一条命令，服务器是一个名字
QUICK_COMMAND_FIELD_LIMITS = (("name", "名字", 40), ("cmd", "指令", 600), ("server", "服务器", 80))


def quick_command_items(items) -> tuple:
    """面板提交的 `[{name, cmd, server}, …]` → `(["名称|指令|服务器", …], 一句错误文案或 None)`。

    面板上「添加 / 删除」之后把**整个列表**送回来（`commands/save`），这里把它拼回配置项的字符串形态——
    配置项的形态不变（`quick_commands` 还是 `名称|指令|服务器` 的列表），面板与手改配置文件两条路
    看到的是同一份数据，`quick_commands_view` 也仍是唯一的解析入口。

    ⚠️ 全部校验通过才动手：一条不合格就整批不收，报错点名第几条、哪个字段。
    ⚠️ 指令开头的斜杠去掉（控制台不需要它）。竖线是分隔符，任何一格都不能有（全角的也算）。
    ⚠️ 服务器段留空时只拼 `名称|指令`——不留一个空的第三段，配置文件里好看，解析结果相同。
    """
    if not isinstance(items, list):
        return [], "请求体必须是 {items: [{name, cmd, server}, …]}"
    if len(items) > QUICK_COMMAND_LIMIT:
        return [], "快捷指令最多 %d 条，现在 %d 条" % (QUICK_COMMAND_LIMIT, len(items))
    out = []
    for no, item in enumerate(items, 1):
        if not isinstance(item, dict):
            return [], "第 %d 条不是 {name, cmd, server} 这样的对象" % no
        parts = []
        for key, label, limit in QUICK_COMMAND_FIELD_LIMITS:
            value = item.get(key, "")
            value = "" if value is None else value
            if not isinstance(value, str):
                return [], "第 %d 条的%s不是文字" % (no, label)
            value = value.replace("｜", "|").strip()
            if "|" in value:
                return [], "第 %d 条的%s里不能有竖线（竖线是配置项里的分隔符）" % (no, label)
            if key == "cmd":
                value = value.lstrip("/")
            if key != "server" and not value:
                return [], "第 %d 条缺%s" % (no, label)
            if len(value) > limit:
                return [], "第 %d 条的%s太长（最多 %d 字）" % (no, label, limit)
            parts.append(value)
        name, cmd, server = parts
        out.append("|".join([name, cmd] + ([server] if server else [])))
    return out, None


# 「发群消息的机器人」在面板里是下拉框（2026-12-29，第十九轮；AstrBot 自己的配置页没有机器人选择器，
# 那里仍是文本框）。第一项留空 = 自动；名单是现在在线的 aiocqhttp 机器人（panel_api._qq_bots）
BOT_AUTO_LABEL = "自动（最后发言的机器人）"
BOT_MISSING_SUFFIX = "（不在线或不存在）"


def bot_choices(bots, current) -> list:
    """下拉框的选项 `[{value, label}]`。

    * 第一项留空 = 自动（配置项留空的语义：最后发言的那个机器人）；
    * 后面是在线的机器人名，去重保序；
    * 当前配置的值不在名单里（机器人没上线 / 名字写错）也列在最后并注明——不然 <select> 选不中任何一项，
      管理员会以为配置被清空了；选别的项才会覆盖它。
    """
    names = list(dict.fromkeys(str(name) for name in (bots or []) if name))
    current = "" if current is None else str(current)
    out = [{"value": "", "label": BOT_AUTO_LABEL}]
    for name in names:
        out.append({"value": name, "label": name})
    if current and current not in names:
        out.append({"value": current, "label": current + BOT_MISSING_SUFFIX})
    return out


def _type_label(value) -> str:
    """参数类型的展示：`["integer", "string"]` → `integer|string`。"""
    if isinstance(value, list):
        return "|".join(str(v) for v in value)
    return str(value or "string")


def first_line(text) -> str:
    """文案的第一句非空行（面板上「用途」那一列）。"""
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def actions_view(specs, registered: dict, enabled: bool, error: str = "",
                 descs: dict = None) -> dict:
    """AI 游戏工具列表 → 面板展示用（只读）。

    工具是代码里声明好的（`mc_tools.tool_specs()`），面板只负责摆出来：名字、
    用途、怎么收费、有没有确认卡、现在有没有注册上。说明文字与价目表在「消息模板」页改。
    `descs` 是 `{工具名: 消息模板页里的描述}`，取第一行当用途——管理员改了说明，这里跟着变。

    🔴 **为什么要把 `error` 也带上**：注册失败时 AI 会说「没有这个工具」，与
    「没开」长得一样 —— 只记一条 ERROR 的话，面板上什么都看不见（2026-10-11 真机教训）。
    """
    registered = registered or {}
    descs = descs or {}
    out = []
    for spec in specs or ():
        schema = getattr(spec, "params", None) or {}
        props = schema.get("properties") or {}
        required = set(schema.get("required") or ())
        params = [{
            "name": str(pname),
            "type": _type_label(pdef.get("type")),
            "required": pname in required,
        } for pname, pdef in props.items() if isinstance(pdef, dict)]
        out.append({
            "name": str(spec.name),
            "label": str(spec.label),
            "desc": first_line(descs.get(spec.name)),
            "pricing": str(spec.pricing),
            "confirm": str(spec.confirm),
            "registered": spec.name in registered,
            "params": params,
        })
    return {
        "enabled": bool(enabled),
        "error": str(error or ""),
        "tools": out,
        "registered": sorted(registered),
    }
