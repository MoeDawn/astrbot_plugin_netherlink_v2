/*
 * netherlink 管理面板（AstrBot 插件视图；页面名与 metadata.yaml 里 view 的 title 一致）。
 *
 * 桥接硬约束（对照 AstrBot v4.30.5 的 plugin_page_bridge.js 与 plugin_page_service.py）：
 *   1. 本文件是**外部 module 文件**：内联脚本无法同步访问桥接对象。
 *   2. apiGet / apiPost 的 endpoint 是**插件内相对路径**（如 "servers"）：不带插件名前缀、
 *      不以 / 开头、不含 query。查询参数走 apiGet 的第二个参数对象。
 *   3. 静态资源一律相对路径；页面里那一行 bridge SDK 由宿主补 token（见 index.html）。
 *
 * 返回体口径：桥接把成功响应解成 data，把 {"status":"error"} 与 HTTP 失败变成 rejected
 * promise，所以每次调用都要 try/catch，并把 error.message 显示给管理员——后端 handler
 * 的报错文案正是靠这条路到达眼前。
 */

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

/** 页面状态。 */
const state = {
  servers: [],
  karma: [],
  karmaQuery: "",
  bindings: [],
  bindingsQuery: "",
  // 诊断与在线玩家失败时要与「拿到了空数据」区分开，所以用 null 表示「没读到」。
  diagnostics: null,
  // 配置页签。dirty 是 {配置项键: true}：控件里的值与已保存的值不同；
  // polling 为真时正在等插件重载，这段时间不许再改也不许再保存。
  config: {
    instance: "",
    groups: [],
    items: [],
    byKey: {},
    dirty: {},
    polling: false,
  },
  players: null,
  audit: [],
  auditQuery: "",
  commands: [],
  // 列表读成功过才允许添加 / 删除：整表保存会把「现在列表里的」原样写回配置，列表都没读到就允许添加，
  // 等于用一条新指令把管理员原有的全部快捷指令冲掉
  commandsLoaded: false,
  commandsLimit: 0,
  prompts: {
    groups: [],
    items: [],
    byId: {},
    group: "",
    query: "",
    drafts: {}, // {id: 还没保存的文本}
  },
};

/* ------------------------------------------------------------------ */
/* DOM 小工具                                                          */
/* ------------------------------------------------------------------ */

function byId(id) {
  return document.getElementById(id);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

function button(label, className, onClick, title) {
  const node = el("button", className, label);
  node.type = "button";
  if (title) {
    node.title = title;
  }
  node.addEventListener("click", onClick);
  return node;
}

/**
 * 写一行状态提示。`kind` 取 "ok" / "error" / "busy" / "warn"，传空串则只清空。
 */
function setMessage(node, text, kind) {
  if (!node) {
    return;
  }
  node.textContent = text || "";
  node.classList.remove("msg--ok", "msg--error", "msg--busy", "msg--warn");
  if (kind) {
    node.classList.add("msg--" + kind);
  }
}

/** 右下角一条会自己消失的通知。写操作的结果除了留在分区里，再弹一条。 */
function toast(text, kind, ms) {
  const box = byId("toasts");
  if (!box) {
    return;
  }
  const node = el("div", "toast toast--" + (kind || "ok"), text);
  node.setAttribute("role", kind === "error" ? "alert" : "status");
  box.appendChild(node);
  window.setTimeout(() => {
    node.remove();
  }, ms || 4000);
}

/** 建一个单元格，内容一律走 textContent（数据来自配置项与玩家，绝不拼 HTML）。 */
function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text === null || text === undefined ? "" : String(text);
  if (className) {
    td.className = className;
  }
  return td;
}

/** 加载中：几行骨架，比一句「读取中」更能说明「在读了，不是坏了」。 */
function skeletonRows(tbody, columns, rows) {
  tbody.replaceChildren();
  for (let i = 0; i < (rows || 3); i += 1) {
    const tr = document.createElement("tr");
    tr.setAttribute("aria-hidden", "true");
    for (let c = 0; c < columns; c += 1) {
      const td = document.createElement("td");
      td.appendChild(el("div", "skeleton skeleton--w" + ((c % 3) + 1)));
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

/** 用一行「没有数据」占满整表，比空 tbody 更能说明「是空的，不是坏了」。 */
function emptyRow(tbody, columns, text, tone) {
  tbody.replaceChildren();
  const tr = document.createElement("tr");
  const td = el("td", "empty" + (tone ? " empty--" + tone : ""), text);
  td.colSpan = columns;
  tr.appendChild(td);
  tbody.appendChild(tr);
  return td;
}

/** 请求进行中把按钮禁掉，免得管理员连点出一串并发写。 */
function setBusy(nodes, busy) {
  for (const node of nodes) {
    if (node) {
      node.disabled = !!busy;
    }
  }
}

/** 从 rejected promise 里取出给人看的一句话。 */
function errorText(error) {
  if (error && error.message) {
    return error.message;
  }
  return String(error);
}

/**
 * 保存被拒的原因。桥接把服务端 `{"status":"error","message":…}` 的 message 原样放进 Error，
 * 而后端的报错**已经带了**「没有保存：」——面板再叠一句就成了「没有保存：没有保存：…」。
 */
function saveErrorText(error) {
  const reason = errorText(error);
  return reason.startsWith("没有保存") ? reason : "没有保存：" + reason;
}

function openDialog(id) {
  const dialog = byId(id);
  if (!dialog) {
    return;
  }
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
}

function closeDialog(id) {
  const dialog = byId(id);
  if (!dialog) {
    return;
  }
  if (typeof dialog.close === "function") {
    dialog.close();
  } else {
    dialog.removeAttribute("open");
  }
}

/* ------------------------------------------------------------------ */
/* 概览                                                                */
/* ------------------------------------------------------------------ */

function renderStats() {
  byId("stat-servers").textContent = String((state.servers || []).length);
  const players = state.players;
  byId("stat-players").textContent =
    players && typeof players.total === "number" ? String(players.total) : "—";
  byId("stat-karma").textContent = String((state.karma || []).length);
  byId("stat-bindings").textContent = String((state.bindings || []).length);
  const modified = state.prompts.items.filter((item) => item.modified).length;
  const node = byId("stat-prompts");
  node.textContent = state.prompts.items.length ? String(modified) : "—";
  node.classList.toggle("stat__value--accent", modified > 0);
}

/* ------------------------------------------------------------------ */
/* 在线服务器                                                          */
/* ------------------------------------------------------------------ */

async function loadServers() {
  const msg = byId("servers-msg");
  const body = byId("servers-body");
  setMessage(msg, "读取中…", "busy");
  skeletonRows(body, 3);
  try {
    state.servers = await bridge.apiGet("servers");
  } catch (error) {
    state.servers = null;
    renderServers();
    setMessage(msg, "读取服务器列表失败：" + errorText(error), "error");
    renderStats();
    return;
  }
  renderServers();
  renderStats();
  const rows = state.servers || [];
  setMessage(msg, rows.length ? "共 " + rows.length + " 台在线。" : "", "ok");
}

function renderServers() {
  const tbody = byId("servers-body");
  const rows = state.servers || [];
  if (state.servers === null) {
    // 「没读到」不等于「没有」：表里说明白，原因在上面那行红字里。
    emptyRow(tbody, 3, "没能读到服务器列表（原因见上面的红字）。", "error");
    return;
  }
  if (!rows.length) {
    emptyRow(tbody, 3, "当前没有 MC 服务器连接。");
    return;
  }
  tbody.replaceChildren();
  for (const row of rows) {
    const tr = document.createElement("tr");
    // `row.id` 就是上报名（身份），显示名另算。
    tr.appendChild(cell(row.id, "mono"));
    tr.appendChild(cell(row.display));
    tr.appendChild(cell(row.port, "mono"));
    tbody.appendChild(tr);
  }
}

/* ------------------------------------------------------------------ */
/* 好感度                                                              */
/* ------------------------------------------------------------------ */

/**
 * 拉取好感记录。
 *
 * `quiet` = 写操作之后的**静默重载**：那一趟不动提示行，否则「已写入 qq:123 → 30」
 * 这类结果会被紧跟着的「共 N 条记录」冲掉。失败仍然照报。
 */
async function loadKarma(quiet) {
  const msg = byId("karma-msg");
  const body = byId("karma-body");
  if (!quiet) {
    setMessage(msg, "读取中…", "busy");
    skeletonRows(body, 3);
  }
  const params = {};
  if (state.karmaQuery) {
    params.q = state.karmaQuery;
  }
  let rows;
  try {
    rows = await bridge.apiGet("karma", params);
  } catch (error) {
    state.karma = null;
    renderKarma();
    setMessage(msg, "读取好感度记录失败：" + errorText(error), "error");
    renderStats();
    return;
  }
  state.karma = rows;
  renderKarma();
  renderStats();
  if (!quiet) {
    setMessage(msg, rows.length ? "共 " + rows.length + " 条记录。" : "", "ok");
  }
}

function renderKarma() {
  const tbody = byId("karma-body");
  const rows = state.karma || [];
  if (state.karma === null) {
    emptyRow(tbody, 3, "没能读到好感度记录（原因见上面的红字）。", "error");
    return;
  }
  if (!rows.length) {
    emptyRow(tbody, 3, state.karmaQuery ? "没有匹配这条过滤条件的记录。" : "没有好感度记录。");
    return;
  }
  tbody.replaceChildren();
  for (const row of rows) {
    tbody.appendChild(karmaRow(row));
  }
}

function karmaRow(row) {
  const tr = document.createElement("tr");
  tr.appendChild(cell(row.key, "mono"));
  // 值原样显示：karma_records 允许管理员手改，手改出非数字时也要看得见。
  tr.appendChild(cell(row.value, "mono"));

  const actions = document.createElement("td");
  actions.className = "col-actions";

  const input = document.createElement("input");
  input.type = "text";
  input.className = "input input--num";
  input.value = row.value === null || row.value === undefined ? "" : String(row.value);
  input.setAttribute("aria-label", "好感值 " + row.key);

  const key = row.key;
  const save = button("保存", "btn", () => {
    saveKarmaValue(key, input.value, [save, remove]);
  });
  const remove = button("删除", "btn btn--danger", () => {
    deleteKarmaValue(key, [save, remove]);
  });

  actions.append(input, save, remove);
  tr.appendChild(actions);
  return tr;
}

/**
 * 写入一条好感值。
 *
 * 值**不在前端做范围校验**：范围由插件的 karma_min / karma_max 决定，前端写死一个
 * 范围会在管理员改了配置之后静默判错。形状像整数就转成数字发过去，否则原样发，
 * 由服务端拒绝并把话说明白。
 */
async function saveKarmaValue(key, rawValue, buttons) {
  const msg = byId("karma-msg");
  const text = String(rawValue === null || rawValue === undefined ? "" : rawValue).trim();
  const value = /^-?\d+$/.test(text) ? Number(text) : text;

  setBusy(buttons, true);
  setMessage(msg, "写入中…", "busy");
  let ok = false;
  let line = "";
  try {
    const result = await bridge.apiPost("karma/set", { key: key, value: value });
    // 三元的分支必须自成一体：`result && result.old === null ? … : result.old`
    // 在 result 为空时会走到 else 分支去解引用 result.old。
    const before =
      result && result.old !== null && result.old !== undefined
        ? result.old
        : "（无记录）";
    const after = result && result.value !== undefined ? result.value : value;
    line = "已写入 " + key + "：" + before + " → " + after;
    ok = true;
  } catch (error) {
    setMessage(msg, "写入失败：" + errorText(error), "error");
    toast("写入失败：" + errorText(error), "error", 6000);
  } finally {
    setBusy(buttons, false);
  }
  // 失败时**不重载**：重载会把刚写上去的报错冲掉，管理员会误以为改成功了。
  if (ok) {
    setMessage(msg, line, "ok");
    toast(line);
    await loadKarma(true);
  }
}

async function deleteKarmaValue(key, buttons) {
  const msg = byId("karma-msg");
  setBusy(buttons, true);
  setMessage(msg, "删除中…", "busy");
  let ok = false;
  try {
    const result = await bridge.apiPost("karma/delete", { key: key });
    // 删一个本来就不存在的键不是错误（删除是幂等的），后端给 deleted:false 的正常响应。
    const text = result && result.message ? result.message : "已处理 " + key;
    setMessage(msg, text, result && result.deleted ? "ok" : "busy");
    if (result && result.deleted) {
      toast(text);
    }
    ok = true;
  } catch (error) {
    setMessage(msg, "删除失败：" + errorText(error), "error");
    toast("删除失败：" + errorText(error), "error", 6000);
  } finally {
    setBusy(buttons, false);
  }
  if (ok) {
    await loadKarma(true);
  }
}

/* ------------------------------------------------------------------ */
/* 账号绑定                                                            */
/* ------------------------------------------------------------------ */

async function loadBindings(quiet) {
  const msg = byId("bindings-msg");
  const body = byId("bindings-body");
  if (!quiet) {
    setMessage(msg, "读取中…", "busy");
    skeletonRows(body, 7);
  }
  const params = {};
  if (state.bindingsQuery) {
    params.q = state.bindingsQuery;
  }
  let rows;
  try {
    rows = await bridge.apiGet("bindings", params);
  } catch (error) {
    state.bindings = null;
    renderBindings();
    setMessage(msg, "读取绑定表失败：" + errorText(error), "error");
    renderStats();
    return;
  }
  state.bindings = rows;
  renderBindings();
  renderStats();
  if (!quiet) {
    setMessage(msg, rows.length ? "共 " + rows.length + " 条绑定。" : "", "ok");
  }
}

function renderBindings() {
  const tbody = byId("bindings-body");
  const rows = state.bindings || [];
  if (state.bindings === null) {
    emptyRow(tbody, 7, "没能读到绑定表（原因见上面的红字）。", "error");
    return;
  }
  if (!rows.length) {
    emptyRow(tbody, 7, "没有绑定记录（也可能只是被过滤条件挡住了）。");
    return;
  }
  tbody.replaceChildren();
  for (const row of rows) {
    tbody.appendChild(bindingRow(row));
  }
}

function bindingRow(row) {
  const tr = document.createElement("tr");
  tr.appendChild(cell(row.player, "mono"));
  tr.appendChild(cell(row.qq, "mono"));
  tr.appendChild(cell(row.qq_name || "—"));
  tr.appendChild(cell((row.servers || []).join("、") || "—", "mono"));
  tr.appendChild(cell(row.bound_at || "—", "mono"));
  // method 是内部枚举（code / manual），原样显示、不翻译——翻译表会与服务端新增的取值静默失配。
  tr.appendChild(cell(row.method || "—", "mono"));

  const actions = document.createElement("td");
  actions.className = "col-actions";
  const player = row.player;
  const remove = button("解绑", "btn btn--danger", () => {
    unbindBinding(player, [remove]);
  });
  actions.appendChild(remove);
  tr.appendChild(actions);
  return tr;
}

/**
 * 改绑：把一个游戏 ID 指到另一个 QQ。
 *
 * 表单校验只做「非空」：QQ 号的位数、纯数字、昵称类型全部由服务端判。
 * 成功后清空表单：留着旧游戏 ID 的话，再点一次就会拿同一个 ID 覆盖一遍。
 */
async function rebindBinding() {
  const msg = byId("bindings-msg");
  const player = byId("bindings-rebind-player").value.trim();
  const qq = byId("bindings-rebind-qq").value.trim();
  const qqName = byId("bindings-rebind-name").value.trim();
  if (!player || !qq) {
    setMessage(msg, "游戏 ID 与 QQ 号都不能为空。", "error");
    return;
  }

  const buttonNode = byId("bindings-rebind-submit");
  setBusy([buttonNode], true);
  setMessage(msg, "改绑中…", "busy");
  let ok = false;
  try {
    const result = await bridge.apiPost("bindings/rebind", {
      player: player,
      qq: qq,
      qq_name: qqName,
    });
    const text = result && result.message ? result.message : "已改绑 " + player;
    setMessage(msg, text, "ok");
    toast(text);
    ok = true;
  } catch (error) {
    setMessage(msg, "改绑失败：" + errorText(error), "error");
  } finally {
    setBusy([buttonNode], false);
  }
  if (ok) {
    byId("bindings-rebind-player").value = "";
    byId("bindings-rebind-qq").value = "";
    byId("bindings-rebind-name").value = "";
    await loadBindings(true);
  }
}

/** 解绑一个游戏 ID。「本来就没绑」是后端给的正常响应（removed: false），别渲染成故障。 */
async function unbindBinding(player, buttons) {
  const msg = byId("bindings-msg");
  setBusy(buttons, true);
  setMessage(msg, "解绑中…", "busy");
  let ok = false;
  try {
    const result = await bridge.apiPost("bindings/unbind", { player: player });
    const text = result && result.message ? result.message : "已处理 " + player;
    setMessage(msg, text, result && result.removed ? "ok" : "busy");
    if (result && result.removed) {
      toast(text);
    }
    ok = true;
  } catch (error) {
    setMessage(msg, "解绑失败：" + errorText(error), "error");
  } finally {
    setBusy(buttons, false);
  }
  if (ok) {
    await loadBindings(true);
  }
}

/* ---------------- 好感迁移：二次确认 ---------------- */

const MIGRATE_DIALOG_ID = "bindings-migrate-dialog";

/** 打开确认对话框。它只负责显示，绝不发任何请求。 */
function openMigrateConfirm() {
  setMessage(byId("bindings-migrate-result"), "", "");
  openDialog(MIGRATE_DIALOG_ID);
}

function closeMigrateConfirm() {
  closeDialog(MIGRATE_DIALOG_ID);
}

/**
 * 🔴 **`bindings/migrate` 的唯一调用点**，而且只挂在确认对话框里的按钮上。
 *
 * 后端刻意不接收 `confirm` 之类的形式参数，拦人的责任整个在前端结构上：
 * 「触发器只开对话框」+「下发请求的函数只被对话框的确认按钮引用」。
 *
 * 失败路径要分清三种结局：迁移成功 / 无可迁移项（幂等，不是错误）/ 真失败。
 */
async function runMigrateConfirm() {
  closeMigrateConfirm();
  const msg = byId("bindings-migrate-result");
  const buttons = [byId("bindings-migrate"), byId("bindings-migrate-confirm")];
  setBusy(buttons, true);
  setMessage(msg, "迁移中…", "busy");
  try {
    // 显式传 {}：这个接口没有任何入参，把 undefined 交给 JSON.stringify 不是稳妥写法。
    const result = await bridge.apiPost("bindings/migrate", {});
    const changes = (result && result.changes) || [];
    if (result && result.migrated) {
      const parts = [];
      for (const change of changes) {
        parts.push(
          change.key + "：" + change.old + " → " + change.value +
            "（并入 " + ((change.removed || []).join("、") || "无") + "）",
        );
      }
      const warnings = (result.warnings || []).join("；");
      const line = (result.message || "迁移完成") + " " + parts.join(" | ") +
        (warnings ? " ⚠️ " + warnings : "");
      setMessage(msg, line, "ok");
      toast(result.message || "迁移完成");
    } else {
      // 幂等的第二次点击走这里——不是错误，所以用中性色。
      setMessage(msg, (result && result.message) || "没有可迁移的记录。", "busy");
    }
  } catch (error) {
    setMessage(msg, "迁移失败：" + errorText(error), "error");
  } finally {
    setBusy(buttons, false);
  }
  // 迁移改的是好感记录（不是绑定表），所以刷新好感那一节。
  await loadKarma(true);
}

/* ------------------------------------------------------------------ */
/* 配置项                                                              */
/* ------------------------------------------------------------------ */

/** 空名单 / 空映射在诊断页上写什么——与启动日志同口径。 */
const DIAGNOSTICS_UNCONFIGURED = "未配置";

async function loadDiagnostics() {
  const msg = byId("diagnostics-msg");
  setMessage(msg, "读取中…", "busy");
  let payload;
  try {
    payload = await bridge.apiGet("diagnostics");
  } catch (error) {
    state.diagnostics = null;
    renderDiagnostics();
    setMessage(msg, "读取解析结果失败：" + errorText(error), "error");
    return;
  }
  // 返回体不是对象时也当成「没读到」，别解引用到 undefined 上还渲染出一副正常样子。
  state.diagnostics = payload && typeof payload === "object" ? payload : null;
  renderDiagnostics();
  setMessage(msg, "", "");
}

function renderDiagnostics() {
  const tbody = byId("diagnostics-body");
  const ports = byId("diagnostics-ports-body");
  const data = state.diagnostics;
  if (!data) {
    emptyRow(tbody, 3, "没能读到配置解析结果（原因见上面的红字）。", "error");
    emptyRow(ports, 3, "没能读到端口绑定（原因见上面的红字）。", "error");
    return;
  }

  tbody.replaceChildren();
  tbody.appendChild(diagnosticsRow(
    "管理员（游戏）",
    diagnosticsList(data.admin_mc),
    "来自配置项 admin_mc，游戏内管理员的唯一来源（匹配不区分大小写）。",
    "admin_mc",
  ));
  tbody.appendChild(diagnosticsRow(
    "管理员（QQ）",
    diagnosticsList(data.admin_qq),
    "来自配置项 admin_qq，作为客观事实随对话上下文告知 AI，不参与任何权限判断。",
    "admin_qq",
  ));
  tbody.appendChild(diagnosticsRow(
    "绑定群",
    diagnosticsGroups(data.group_names),
    "配置项 group_names 的键——只有这些群的消息会与 MC 互通。",
    "group_names",
  ));
  // 「踢出未绑定玩家的服务器」名单解析之后的样子；留空 = 不踢人（灰字，不是错误）
  const gate = data.gate_servers && typeof data.gate_servers === "object" ? data.gate_servers : {};
  const gatePorts = Array.isArray(gate.ports) ? gate.ports : [];
  tbody.appendChild(diagnosticsRow(
    "踢未绑定玩家的服务器",
    diagnosticsGate(gate),
    "来自配置项 binding_gate_servers：一行一个端口或显示名。名单里的服务器未绑定玩家进服会被踢，名单外的只发提示和验证码。只在「启用账号绑定」开启时生效。",
    "binding_gate_servers",
    gatePorts.length === 0,
  ));

  const bindings = data.ws_bindings || [];
  if (!bindings.length) {
    // 留空 = 不监听任何端口，MC 端永远连不上。这一条是**错误级**，与上面的「未配置」不是一个量级。
    emptyRow(ports, 3, "未配置（留空 = 不监听任何端口，启动时会记一条 ERROR）。", "error");
    return;
  }
  const online = new Set(
    (Array.isArray(data.online_ports) ? data.online_ports : []).map(Number),
  );
  ports.replaceChildren();
  for (const pair of bindings) {
    // 每项是 [显示名, 端口]。显示名为空串表示这台没配显示名。
    const name = Array.isArray(pair) ? pair[0] : pair;
    const port = Array.isArray(pair) ? pair[1] : "";
    const tr = document.createElement("tr");
    tr.appendChild(cell(name || "（无显示名，显示为 MC）", "mono"));
    tr.appendChild(cell(port, "mono"));
    const isOnline = online.has(Number(port));
    const badge = el(
      "span",
      "pill " + (isOnline ? "pill--ok" : "pill--off"),
      isOnline ? "在线" : "离线",
    );
    badge.title = isOnline
      ? "这台服务器当前已连上插件"
      : "没有连接。常见原因：MC 端没启动 / 没装插件 / token 或端口填错";
    const stateCell = cell("", "state-cell");
    stateCell.appendChild(badge);
    tr.appendChild(stateCell);
    ports.appendChild(tr);
  }
}

/** 一行诊断结果：已配置 = 绿，未配置 = 灰（不是错误）。
 *  `muted` = 值不是「未配置」但也别标绿（如踢人名单留空的「不踢人」）。 */
function diagnosticsRow(label, value, note, configKey, muted) {
  const tr = document.createElement("tr");
  tr.appendChild(cell(label));
  const unconfigured = value === DIAGNOSTICS_UNCONFIGURED;
  const configured = value && !unconfigured && !muted;
  // 「未配置」要指出**去哪个配置项改**。
  const shown = unconfigured && configKey ? value + " · " + configKey : value;
  const valueCell = cell(shown, "mono " + (configured ? "tone-ok" : "tone-muted"));
  if (configKey) {
    valueCell.title = "配置项 " + configKey;
  }
  tr.appendChild(valueCell);
  tr.appendChild(cell(note, "cell--wrap"));
  return tr;
}

/** 名字名单 → 一行文字。空 = 未配置，否则顿号列举。 */
function diagnosticsList(items) {
  const list = Array.isArray(items) ? items : [];
  if (!list.length) {
    return DIAGNOSTICS_UNCONFIGURED;
  }
  return list.join("、");
}

/** 绑定群映射 → 一行文字。群名等于群号时只显示群号。 */
function diagnosticsGroups(groups) {
  const entries = Object.entries(groups || {});
  if (!entries.length) {
    return DIAGNOSTICS_UNCONFIGURED;
  }
  const parts = [];
  for (const [id, name] of entries) {
    parts.push(name && name !== id ? id + "（" + name + "）" : String(id));
  }
  return parts.join("、");
}

/** 踢人名单 → 一行文字。空 = 不踢人；认不出的条目（服务端已忽略）跟在后面。 */
function diagnosticsGate(gate) {
  const data = gate && typeof gate === "object" ? gate : {};
  const ports = Array.isArray(data.ports) ? data.ports : [];
  const unknown = Array.isArray(data.unknown) ? data.unknown : [];
  let out = ports.length ? ports.join("、") : "不踢人";
  if (unknown.length) {
    out += "（认不出，已忽略：" + unknown.join("、") + "）";
  }
  return out;
}

/* ------------------------------------------------------------------ */
/* 配置项（与解析结果同一个页签）                                      */
/* ------------------------------------------------------------------ */

const CONFIG_SAVE_DIALOG_ID = "config-save-dialog";

// 保存后插件会重载（重载期间接口会断一下）：隔一会儿读一次配置，实例编号变了就是重载完了。
const CONFIG_POLL_FIRST_MS = 1500;
const CONFIG_POLL_STEP_MS = 1000;
const CONFIG_POLL_TRIES = 20;

// 有没保存的改动时，刷新或关页面前让浏览器问一句。面板嵌在 AstrBot 的 iframe 里时浏览器未必会弹，
// 所以保存栏必须常驻可见，不能指望这一句。
if (typeof window.addEventListener === "function") {
  window.addEventListener("beforeunload", (event) => {
    if (!Object.keys(state.config.dirty).length) {
      return;
    }
    event.preventDefault();
    event.returnValue = "";
  });
}

function configDefaultText(item) {
  if (item.type === "bool") {
    return item.default ? "默认开启" : "默认关闭";
  }
  if (item.type === "list") {
    const list = Array.isArray(item.default) ? item.default : [];
    return list.length ? "默认：" + list.join("、") : "默认留空";
  }
  return item.default === "" ? "默认留空" : "默认 " + item.default;
}

/** 把一个值写进控件。 */
function configWrite(item, field, value) {
  if (item.type === "bool") {
    field.checked = !!value;
    return;
  }
  if (item.type === "list") {
    field.value = (Array.isArray(value) ? value : []).join("\n");
    return;
  }
  field.value = value === null || value === undefined ? "" : String(value);
}

/** 控件里的值 → 要发给服务端的 JSON 值。整数项填得不像整数就原样发，由服务端拒绝并说明原因。 */
function configRead(item, field) {
  if (item.type === "bool") {
    return !!field.checked;
  }
  if (item.type === "int") {
    const text = String(field.value).trim();
    return /^[+-]?\d+$/.test(text) ? Number(text) : text;
  }
  if (item.type === "list") {
    return String(field.value).split("\n").map((line) => line.trim()).filter(Boolean);
  }
  return String(field.value);
}

function configSame(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

function applyConfigData(data) {
  const c = state.config;
  const source = data && typeof data === "object" ? data : {};
  c.instance = source.instance || "";
  c.groups = Array.isArray(source.groups) ? source.groups : [];
  c.items = Array.isArray(source.items) ? source.items : [];
  c.byKey = {};
  for (const item of c.items) {
    c.byKey[item.key] = item;
  }
}

/** condition 引用的项**现在**的值（读控件，不读已保存的值）：开关一拨，依赖它的项立刻出现或消失。 */
function configVisible(item) {
  const condition = item.condition || {};
  return Object.keys(condition).every((key) => {
    const other = state.config.byKey[key];
    const now = other && other.field ? configRead(other, other.field) : (other ? other.value : undefined);
    return configSame(now, condition[key]);
  });
}

/** 比对控件与已保存的值：标出改动、按条件显隐、更新保存与撤销按钮。 */
function syncConfig() {
  const c = state.config;
  c.dirty = {};
  for (const item of c.items) {
    const dirty = !configSame(configRead(item, item.field), item.value);
    if (dirty) {
      c.dirty[item.key] = true;
    }
    item.row.classList.toggle("cfg--dirty", dirty);
    item.pill.hidden = !item.edited;
    item.btnReset.hidden = !item.edited && !dirty;
  }
  // 条件可能引用排在后面的项：等每项的值都读过一遍再显隐。
  for (const item of c.items) {
    item.row.hidden = !configVisible(item);
  }
  const count = Object.keys(c.dirty).length;
  // 🔴 保存栏常驻：没改动时置灰，有改动时写明几项。不许改回「有改动才出现」——
  //    按钮藏在长表单最上方，管理员在下面改完根本找不到（2026-12-27 真机）。
  const save = byId("config-save");
  const idle = c.polling || !count;
  save.disabled = idle;
  save.textContent = count ? "保存 " + count + " 项改动…" : "保存改动";
  save.title = count ? "" : "还没有改动";
  byId("config-revert").disabled = idle;
  byId("config-savebar-text").textContent = count
    ? "有 " + count + " 项改动还没保存，点「保存」才会写入。"
    : "没有未保存的改动";
  byId("config-savebar").classList.toggle("cfg-savebar--dirty", count > 0);
}

/**
 * 一项配置的整行。`drafts` 是改过还没保存的值（见 configDrafts）：有就写回控件，别被刷新冲掉。
 */
function configRow(item, drafts) {
  const row = el("div", "cfg");

  const head = el("div", "cfg__head");
  const label = el("div", "cfg__label");
  label.appendChild(el("span", "cfg__name", item.description));
  label.appendChild(el("code", "cfg__key", item.key));
  const pill = el("span", "pill pill--accent", "已改过");
  label.appendChild(pill);
  head.appendChild(label);

  const meta = el("div", "cfg__meta");
  meta.appendChild(el("span", "cfg__default", configDefaultText(item)));
  // 字符串项带 options（服务端给 [{value, label}]，现在只有「发群消息的机器人」）就画成下拉框
  const choices = item.type === "string" && Array.isArray(item.options) ? item.options : null;
  const field = document.createElement(item.type === "list" ? "textarea" : (choices ? "select" : "input"));
  const btnReset = button("恢复默认", "btn", () => {
    configWrite(item, field, item.default);
    syncConfig();
  });
  meta.appendChild(btnReset);
  head.appendChild(meta);
  row.appendChild(head);

  if (item.hint) {
    row.appendChild(el("p", "cfg__hint", item.hint));
  }

  const control = el("div", "cfg__control");
  if (item.type === "bool") {
    field.type = "checkbox";
    field.className = "cfg__checkbox";
    const wrap = el("label", "cfg__check");
    wrap.append(field, el("span", "", "开启"));
    control.appendChild(wrap);
  } else if (item.type === "list") {
    field.className = "input cfg__area";
    field.rows = Math.min(8, Math.max(2, (Array.isArray(item.value) ? item.value.length : 0) + 1));
    field.spellcheck = false;
    control.appendChild(field);
  } else if (choices) {
    field.className = "input cfg__input cfg__select";
    for (const choice of choices) {
      const option = document.createElement("option");
      option.value = choice.value;
      option.textContent = choice.label;
      field.appendChild(option);
    }
    control.appendChild(field);
  } else {
    field.className = "input cfg__input";
    field.type = item.secret ? "password" : (item.type === "int" ? "number" : "text");
    field.autocomplete = "off";
    control.appendChild(field);
    if (item.secret) {
      // Token 之类默认打码；要看一眼再点一下，不把明文一直摆在屏幕上。
      const eye = button("显示", "btn", () => {
        const show = field.type === "password";
        field.type = show ? "text" : "password";
        eye.textContent = show ? "隐藏" : "显示";
      });
      control.appendChild(eye);
    }
  }
  // 刷新 / 重新读取时把改过还没保存的值留在控件里，别把管理员的改动冲掉
  configWrite(item, field, drafts && Object.prototype.hasOwnProperty.call(drafts, item.key)
    ? drafts[item.key] : item.value);
  field.setAttribute("aria-label", item.description);
  row.appendChild(control);

  item.row = row;
  item.field = field;
  item.pill = pill;
  item.btnReset = btnReset;
  field.addEventListener(item.type === "bool" ? "change" : "input", syncConfig);
  return row;
}

/** 表单里改过还没保存的值：{配置项键: 控件里的值}。刷新 / 重新读取时带着重画，改动不会被冲掉。 */
function configDrafts() {
  const drafts = {};
  for (const item of state.config.items) {
    if (item.field) {
      const now = configRead(item, item.field);
      if (!configSame(now, item.value)) {
        drafts[item.key] = now;
      }
    }
  }
  return drafts;
}

/**
 * 按 state.config 重画表单。`drafts`（见 configDrafts）里的项写回控件里的值；不带它就是
 * 以服务器上的现值为准（保存后的重读必须这样：服务器可能把值裁过）。
 */
function renderConfigForm(drafts) {
  const form = byId("config-form");
  const c = state.config;
  form.replaceChildren();
  if (!c.items.length) {
    form.appendChild(el("p", "empty empty--block", "没能读到配置项（原因见上面的红字）。"));
    syncConfig();
    return;
  }
  for (const group of c.groups) {
    const box = el("section", "cfg__group");
    box.appendChild(el("h3", "cfg__group-title", group.title));
    if (group.hint) {
      box.appendChild(el("p", "cfg__group-hint", group.hint));
    }
    const items = el("div", "cfg__items");
    for (const item of c.items) {
      if (item.group === group.name) {
        items.appendChild(configRow(item, drafts));
      }
    }
    box.appendChild(items);
    form.appendChild(box);
  }
  syncConfig();
}

/**
 * 读配置并重画表单。`keepDrafts` 为真时（顶栏「刷新」、「重新读取」）改过还没保存的值留在控件里 ——
 * 刷新不该把管理员正在改的东西冲掉；保存后的重读不带它，要以服务器上的现值为准。
 */
async function loadConfig(quiet, keepDrafts) {
  const msg = byId("config-msg");
  if (!quiet) {
    setMessage(msg, "读取中…", "busy");
  }
  const drafts = keepDrafts ? configDrafts() : {};
  let data;
  try {
    data = await bridge.apiGet("config");
  } catch (error) {
    if (Object.keys(drafts).length && state.config.items.length) {
      // 表单里还有没保存的改动：读失败就别动它，改动比「空状态」金贵
      syncConfig();
      setMessage(msg, "读取配置项失败：" + errorText(error) + "（表单和你没保存的改动都还在）", "error");
      return;
    }
    state.config.items = [];
    state.config.byKey = {};
    renderConfigForm();
    setMessage(msg, "读取配置项失败：" + errorText(error), "error");
    return;
  }
  applyConfigData(data);
  renderConfigForm(drafts);
  if (!quiet) {
    const kept = Object.keys(configDrafts()).length;
    setMessage(msg, kept
      ? "已重新读取服务器上的配置；你有 " + kept + " 项改动还没保存，留在表单里没动。"
      : "", kept ? "busy" : "");
  }
}

function openConfigSaveConfirm() {
  const c = state.config;
  const names = c.items.filter((item) => c.dirty[item.key]).map((item) => item.description);
  byId("config-save-list").textContent = "这次会保存 " + names.length + " 项：" + names.join("、");
  openDialog(CONFIG_SAVE_DIALOG_ID);
}

function closeConfigSaveConfirm() {
  closeDialog(CONFIG_SAVE_DIALOG_ID);
}

/**
 * 🔴 **保存配置的唯一调用点**，只挂在确认对话框里的按钮上（理由同迁移）。
 *
 * 服务端拒收时（类型不对、上下限写反、端口写错）改动留在表单里，原因显示在提示行。
 * 保存成功后插件会重载：那段时间接口会断开，所以隔一会儿读一次，直到实例编号变了
 * （见 waitConfigReload）。
 */
async function runConfigSaveConfirm() {
  closeConfigSaveConfirm();
  const c = state.config;
  const msg = byId("config-msg");
  const buttons = [byId("config-save"), byId("config-revert"), byId("config-save-confirm")];
  const values = {};
  for (const item of c.items) {
    if (c.dirty[item.key]) {
      values[item.key] = configRead(item, item.field);
    }
  }
  setBusy(buttons, true);
  setMessage(msg, "保存中…", "busy");
  try {
    const result = await bridge.apiPost("config/save", { values: values });
    const count = Object.keys(values).length;
    if (result && result.reload === "scheduled") {
      toast("已保存 " + count + " 项配置，等插件重载…");
      await waitConfigReload(result.instance || c.instance);
    } else {
      // 没有改动，或这版 AstrBot 不支持插件自己重载：服务端的 message 说清了下一步。
      const unsupported = !!(result && result.reload === "unsupported");
      setMessage(msg, (result && result.message) || "已保存", unsupported ? "warn" : "busy");
      await loadConfig(true);
    }
  } catch (error) {
    setMessage(msg, saveErrorText(error), "error");
    toast("配置没有保存", "error", 5000);
  } finally {
    setBusy(buttons, false);
    // setBusy 把按钮一律放开：保存与撤销此刻能不能点，要按「有没有没保存的改动」重新算
    syncConfig();
  }
}

/** 等插件按新配置重载：反复读配置，实例编号变了才算完；超时就如实说，不假装成功。 */
async function waitConfigReload(savedInstance) {
  const c = state.config;
  const msg = byId("config-msg");
  c.polling = true;
  syncConfig();
  setMessage(msg, "已保存，插件重载中…", "busy");
  let reloaded = false;
  for (let attempt = 0; attempt < CONFIG_POLL_TRIES; attempt += 1) {
    await new Promise((resolve) => {
      window.setTimeout(resolve, attempt ? CONFIG_POLL_STEP_MS : CONFIG_POLL_FIRST_MS);
    });
    try {
      const data = await bridge.apiGet("config");
      if (data && data.instance && data.instance !== savedInstance) {
        applyConfigData(data);
        reloaded = true;
        break;
      }
    } catch (error) {
      // 插件正在重载，这一下读不到是正常的：接着等。
    }
  }
  c.polling = false;
  renderConfigForm();
  if (reloaded) {
    setMessage(msg, "已生效：插件已按新配置重载", "ok");
    toast("配置已生效");
    await loadDiagnostics();
  } else {
    const seconds = Math.round(
      (CONFIG_POLL_FIRST_MS + CONFIG_POLL_STEP_MS * (CONFIG_POLL_TRIES - 1)) / 1000,
    );
    setMessage(msg, "已保存，但 " + seconds + " 秒内没等到插件重载完成。配置文件已经写入："
      + "请到 AstrBot 的插件页看一眼 NetherLink 的状态与日志。", "warn");
  }
}

/* ------------------------------------------------------------------ */
/* 在线玩家                                                            */
/* ------------------------------------------------------------------ */

/**
 * 一台服务器的 `players` 行 → 「在线人数」那一格的文字 + 一句说明。
 *
 * 🔴 四种状态是四件不同的事，不许压成一句（纯函数，不碰 DOM）：
 *    ok:true 且 count 是数字 → `3 / 20`；ok:true 但 count:null → 无法解析（正常结果）；
 *    ok:false → list 执行失败（别读起来像「取到了 0 人」）；ok:null → 未取到。
 * `count: null` 绝不能渲染成 0：在线人数会被当事实看。
 */
function playersRowSummary(row) {
  const data = row || {};
  const note = data.message || "";
  if (data.ok === false) {
    return { count: "list 执行失败", note: note || "服务器报告这条 list 执行失败。" };
  }
  if (data.ok !== true) {
    return { count: "未取到", note: note || "没有拿到服务器回执。" };
  }
  const count = data.count;
  if (count === null || count === undefined) {
    return {
      count: "无法解析",
      note:
        note +
        "服务器回了话，但回执不是本插件认得的写法（只认实测见过的那一种）——原始回执见下，可据此判断。",
    };
  }
  const max = data.max;
  return {
    count: String(count) + (max === null || max === undefined ? "" : " / " + String(max)),
    note: note,
  };
}

/** 「玩家」那一格：`null` → —（没能解析）；`[]` →（无人在线）；`[...]` → 名字。 */
function playersCellText(row) {
  const list = (row || {}).players;
  if (!Array.isArray(list)) {
    return "—";
  }
  return list.length ? list.join("、") : "（无人在线）";
}

async function loadPlayers() {
  const msg = byId("players-msg");
  // 措辞里点明它会**下发指令**：这不是一次纯读。
  setMessage(msg, "读取中…（面板正在逐台下发一次 list）", "busy");
  let payload;
  try {
    payload = await bridge.apiGet("players");
  } catch (error) {
    state.players = null;
    renderPlayers();
    setMessage(msg, "读取在线玩家失败：" + errorText(error), "error");
    renderStats();
    return;
  }
  state.players = payload && typeof payload === "object" ? payload : null;
  renderPlayers();
  renderStats();
  setMessage(msg, "", "");
}

function renderPlayers() {
  const tbody = byId("players-body");
  const output = byId("players-output");
  const data = state.players;
  if (!data) {
    emptyRow(tbody, 3, "没能读到在线玩家（原因见上面的红字）。", "error");
    output.textContent = "";
    return;
  }
  const servers = Array.isArray(data.servers) ? data.servers : [];
  if (!servers.length) {
    emptyRow(tbody, 3, "当前没有 MC 服务器连接。");
    output.textContent = "";
    return;
  }

  tbody.replaceChildren();
  for (const row of servers) {
    const summary = playersRowSummary(row);
    const tr = document.createElement("tr");
    tr.appendChild(cell(row.display || row.id || "—"));
    tr.appendChild(cell(summary.count, "mono"));
    const names = cell(playersCellText(row));
    names.title = summary.note ? names.textContent + "\n" + summary.note : names.textContent;
    tr.appendChild(names);
    tbody.appendChild(tr);
  }

  // 原始回执永远显示（逐台分段，带上服务器名）：人数解析不出来时它是管理员唯一能据以判断的东西。
  output.textContent = servers
    .map((row) => {
      const head = "[" + (row.display || row.id || "?") + "]";
      return head + "\n" + (row.output || "（服务器没有返回任何输出）");
    })
    .join("\n\n");
}

/* ------------------------------------------------------------------ */
/* 指令审计                                                            */
/* ------------------------------------------------------------------ */

/**
 * 读条数输入框，非法值一律不下发（返回 null）。页面默认值 100 住在 markup 里。
 * 本页总是显式带 limit 参数，所以后端的默认值不会被走到。
 */
function auditLimit() {
  const raw = byId("audit-limit").value.trim();
  if (!/^\d+$/.test(raw)) {
    return null;
  }
  const value = Number(raw);
  if (!(value > 0)) {
    return null;
  }
  return value;
}

async function loadAudit(quiet) {
  const msg = byId("audit-msg");
  const limit = auditLimit();
  if (limit === null) {
    setMessage(msg, "条数必须是正整数（后端对 0 与负数会回退默认值）。", "error");
    return;
  }
  const body = byId("audit-body");
  if (!quiet) {
    setMessage(msg, "读取中…", "busy");
    skeletonRows(body, 8);
  }
  const params = { limit: limit };
  if (state.auditQuery) {
    params.q = state.auditQuery;
  }
  let rows;
  try {
    rows = await bridge.apiGet("audit", params);
  } catch (error) {
    state.audit = null;
    renderAudit();
    setMessage(msg, "读取审计失败：" + errorText(error), "error");
    renderStats();
    return;
  }
  state.audit = rows;
  renderAudit();
  renderStats();
  if (!quiet) {
    // 只说两件确知的事：实际回来几条指令、请求的 limit 是多少；服务端会按自己的上限夹取。
    setMessage(
      msg,
      rows.length
        ? "显示最近 " + rows.length + " 条指令（一条指令一行；本次请求 limit=" + limit +
          "，服务端会按自己的上限夹取，实际可能更少）。"
        : "",
      "ok",
    );
  }
}

function renderAudit() {
  const tbody = byId("audit-body");
  const rows = state.audit || [];
  if (state.audit === null) {
    emptyRow(tbody, 8, "没能读到审计记录（原因见上面的红字）。", "error");
    return;
  }
  if (!rows.length) {
    emptyRow(tbody, 8, "没有审计记录（也可能只是被过滤条件挡住了）。");
    return;
  }
  tbody.replaceChildren();
  for (const row of rows) {
    const tr = document.createElement("tr");
    // 时间戳压短成 MM-DD HH:MM:SS，完整值留在 title 里。合并行的时间是结局那一条的
    // （服务端 panel.merge_audit），发出时间 start_ts 只在悬停里看。
    const ts = cell(shortTime(row.ts), "mono");
    ts.title = row.start_ts
      ? "发出 " + row.start_ts + " → 结束 " + (row.ts || "—")
      : (row.ts || "");
    tr.appendChild(ts);
    // 只有发出、没有结局的（中途崩溃 / 重启）：说清楚，别让人以为还在跑。
    tr.appendChild(cell(row.event === "request" ? "已发出·无结果" : (row.event || "—"),
      "mono " + auditEventClass(row.event)));
    tr.appendChild(cell(row.initiator || "—", "mono"));
    tr.appendChild(cell(row.source || "—", "mono"));
    tr.appendChild(cell(row.server || "—", "mono"));
    // 报价与实扣分两列：成功了才扣，被拒/失败时 spent 是 0 而 quoted 仍在。
    tr.appendChild(cell(auditNumber(row.quoted) + "/" + auditNumber(row.spent), "mono"));
    tr.appendChild(cell(row.cmd || "—", "mono cell--wrap"));
    tr.appendChild(cell(row.note || "", "cell--wrap"));
    tbody.appendChild(tr);
  }
}

/** 审计结局 → 配色 class。四档各有各的颜色；认不出的取值回退到中性色，不猜成 success。 */
function auditEventClass(event) {
  if (event === "success") {
    return "ev ev--ok";
  }
  if (event === "rejected") {
    return "ev ev--warn";
  }
  if (event === "failed") {
    return "ev ev--error";
  }
  return "ev ev--dim";
}

/** ISO 时间戳 → `MM-DD HH:MM:SS`（只用于显示）。认不出来就原样返回，绝不编造时间。 */
function shortTime(value) {
  const text = String(value || "");
  const m = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2}:\d{2})/.exec(text);
  if (!m) {
    return text || "—";
  }
  return m[2] + "-" + m[3] + " " + m[4];
}

/** 审计里的数字字段可能缺失或不是数字，一律原样展示，不编造 0。 */
function auditNumber(value) {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  return String(value);
}

/* ------------------------------------------------------------------ */
/* 快捷指令                                                            */
/* ------------------------------------------------------------------ */

/** 空列表时显示什么——两种原因两句话：配置里没有 ≠ 请求失败。 */
const COMMANDS_EMPTY_CONFIG =
  "还没有快捷指令。在下面填名字、内容、发往的服务器，点「添加」就能加一条。";
const COMMANDS_EMPTY_UNREADABLE =
  "快捷指令列表没能读出来（原因见上面的红字）——这不是配置为空，先别去改 quick_commands。";
/** 「服务器」那一格的说明；读到配置里的服务器名之后接在后面。 */
const COMMANDS_SERVER_HINT =
  "服务器填 AstrBot 配置里 ws_ports 冒号前面的显示名（或那台服的上报名）；留空时只有恰好一台服在线才会发送。";

async function loadCommands() {
  const msg = byId("commands-msg");
  const list = byId("commands-list");
  setMessage(msg, "读取中…", "busy");
  list.replaceChildren(el("div", "skeleton skeleton--w3 skeleton--block"));
  let payload;
  try {
    payload = await bridge.apiGet("commands");
  } catch (error) {
    // 🔴 读失败时把「已读到」清掉：整表保存会把现在列表里的东西原样写回配置，
    //    列表都没读到还让添加，等于用一条新指令冲掉管理员原有的全部快捷指令。
    state.commandsLoaded = false;
    state.commands = [];
    renderCommands(COMMANDS_EMPTY_UNREADABLE);
    setMessage(msg, "读取快捷指令失败：" + errorText(error), "error");
    return;
  }
  state.commandsLoaded = true;
  state.commands = (payload && payload.commands) || [];
  state.commandsLimit = (payload && payload.limit) || 0;
  // 安全说明必须显示：这些指令不经 AI、不扣好感度。原文只有后端一份，前端不自己编。
  const note = byId("commands-security-note");
  note.textContent = (payload && payload.security_note) || "";
  note.hidden = !(payload && payload.security_note);
  const servers = (payload && payload.servers) || [];
  byId("commands-server-hint").textContent = COMMANDS_SERVER_HINT
    + (servers.length ? "现在配置里的服务器：" + servers.join("、") + "。" : "");
  renderCommands();
  setMessage(msg, state.commands.length ? "共 " + state.commands.length + " 条快捷指令。" : "", "ok");
}

function renderCommands(emptyText) {
  const list = byId("commands-list");
  list.replaceChildren();
  const rows = state.commands || [];
  if (!rows.length) {
    list.appendChild(el("p", "empty empty--block", emptyText || COMMANDS_EMPTY_CONFIG));
  }
  for (const item of rows) {
    list.appendChild(commandRow(item));
  }
  syncCommandsAddButton();
}

/** 「添加」什么时候置灰：列表没读出来，或者已经到了服务端给的上限（服务端也会拒，这里先置灰免得白填）。 */
function syncCommandsAddButton() {
  const add = byId("commands-add");
  const rows = state.commands || [];
  const full = state.commandsLimit > 0 && rows.length >= state.commandsLimit;
  add.disabled = !state.commandsLoaded || full;
  add.title = full ? "快捷指令最多 " + state.commandsLimit + " 条，先删几条再加" : "";
}

/** 一行：左边的按钮点了执行，右边的「删除」点两下才真的删。 */
function commandRow(item) {
  const run = button(item.name, "btn cmd-btn", () => {
    runQuickCommand(item, run);
  }, item.server ? item.cmd + "（服务器 " + item.server + "）" : item.cmd);
  const del = button("删除", "btn btn--danger cmd-del", () => {
    deleteQuickCommand(item, del);
  }, "删除这条快捷指令（点两下才会真的删）");
  const row = el("div", "cmd-row");
  row.appendChild(run);
  row.appendChild(del);
  return row;
}

/** 配置项里的那一条 `{name, cmd, server}`——整表保存时送回去的形状。 */
function quickCommandItem(row) {
  return { name: row.name, cmd: row.cmd, server: row.server || "" };
}

/** 添加：三个格子 → 接在现有列表后面 → 整表保存。名字和内容必填，服务器可留空。 */
async function addQuickCommand() {
  const msg = byId("commands-msg");
  const nameField = byId("commands-new-name");
  const cmdField = byId("commands-new-cmd");
  const serverField = byId("commands-new-server");
  const name = nameField.value.trim();
  const cmd = cmdField.value.trim();
  const server = serverField.value.trim();
  if (!state.commandsLoaded) {
    setMessage(msg, "列表还没读出来，先点「重新读取」。", "error");
    return;
  }
  if (!name || !cmd) {
    setMessage(msg, "名字和内容都要填（服务器可以留空）。", "error");
    return;
  }
  const items = (state.commands || []).map(quickCommandItem);
  items.push({ name: name, cmd: cmd, server: server });
  const ok = await saveQuickCommands(items, "已添加「" + name + "」");
  if (ok) {
    nameField.value = "";
    cmdField.value = "";
    serverField.value = "";
  }
}

/**
 * 删除：第一下只是「上膛」（按钮变成「再点一次删除」，4 秒后自动退回），第二下才真的删。
 * 不走对话框：这是轻量操作，两下点击既够防手滑，也不必再接一套 <dialog> 的确认接线。
 * 用 setAttribute 而不是 dataset：两处等价，前者不依赖宿主环境对 dataset 的支持。
 */
async function deleteQuickCommand(item, node) {
  if (node.getAttribute("data-armed") !== "1") {
    node.setAttribute("data-armed", "1");
    node.textContent = "再点一次删除";
    setTimeout(() => { disarmDelete(node); }, 4000);
    return;
  }
  disarmDelete(node);
  const items = (state.commands || []).filter((row) => row.index !== item.index).map(quickCommandItem);
  await saveQuickCommands(items, "已删除「" + item.name + "」");
}

function disarmDelete(node) {
  node.removeAttribute("data-armed");
  node.textContent = "删除";
}

/**
 * 整表保存：把面板上现在的全部快捷指令送给 `commands/save`，以服务端解析后的列表为准重新渲染。
 * 服务端每次请求都现读配置，保存完立刻生效，不用重载插件。
 */
async function saveQuickCommands(items, doneText) {
  const msg = byId("commands-msg");
  const add = byId("commands-add");
  const buttons = [add].concat(byId("commands-list").querySelectorAll("button"));
  setBusy(buttons, true);
  setMessage(msg, "保存中…", "busy");
  try {
    const result = await bridge.apiPost("commands/save", { items: items });
    state.commands = (result && result.commands) || [];
    state.commandsLoaded = true;
    renderCommands();
    // 按钮变了：上一张结果卡说的可能是一条已经删掉的指令
    clearCommandResult();
    setMessage(msg, doneText + "，现在共 " + state.commands.length + " 条。", "ok");
    return true;
  } catch (error) {
    // 服务端的报错已经带了「没有保存：」，不再叠一句
    setMessage(msg, saveErrorText(error), "error");
    return false;
  } finally {
    setBusy(buttons, false);
    syncCommandsAddButton();
  }
}

/**
 * 下发一条快捷指令。`index` 用**服务端解析后的序号**（item.index），不是本数组的下标——
 * 坏条目被跳过后位置会前移，用本地下标会「点第 2 个按钮、跑了第 3 条指令」且不报错。
 */
async function runQuickCommand(item, node) {
  const msg = byId("commands-msg");
  setBusy([node], true);
  // 先清掉上一张结果卡再下发：否则一次失败会留着一张上一次的成功卡。
  clearCommandResult();
  setMessage(msg, "执行中…", "busy");
  try {
    const result = await bridge.apiPost("commands/run", { index: item.index });
    renderCommandResult(result);
    setMessage(msg, "", "");
  } catch (error) {
    // 这条是**请求本身**失败（越界、断网）——与「指令没生效」不同，红色。
    setMessage(msg, "执行失败：" + errorText(error), "error");
  } finally {
    setBusy([node], false);
  }
}

/** 收起并清空执行结果卡。四个结局都从这里重新长出来。 */
function clearCommandResult() {
  const box = byId("commands-output");
  box.hidden = true;
  box.className = "output"; // 连结局配色一起复位
  byId("commands-output-title").textContent = "";
  byId("commands-output-detail").textContent = "";
  const body = byId("commands-output-body");
  body.textContent = "";
  body.hidden = true;
}

/**
 * 把 `commands/run` 的返回体判成**四个互不相同的结局**（纯函数，不碰 DOM）。
 *
 * 把「服务器明确回了失败」渲染成成功，是这个项目第一轮修过的跨端 bug 的形状。
 *    成功：connected=true, ok=true；服务器报失败：connected=true, ok=false；
 *    目标服务器不在线 → 未下发：connected=false, ok=null（server 有值、server_id 空）；
 *    没有回执：connected=false, ok=null。
 */
function commandOutcome(result) {
  const connected = result && result.connected === true;
  const ok = result ? result.ok : null;
  if (connected && ok === true) {
    return { kind: "ok", label: "执行成功", detail: "服务器已执行这条指令。" };
  }
  if (connected && ok === false) {
    return {
      kind: "error",
      label: "服务器报告执行失败",
      detail: "服务器明确回了失败——这条指令没有生效。",
    };
  }
  if (!connected && result && result.server && !result.server_id) {
    return {
      kind: "warn",
      label: "未下发（目标服务器不在线）",
      detail: "配置里的目标服务器当前不在线，指令没有发给任何一台服务器。",
    };
  }
  return {
    kind: "warn",
    label: "没有回执",
    detail: "MC 未连接、在线服务器不止一台（插件拒发），或等待回执超时——无法判断是否生效。",
  };
}

function renderCommandResult(result) {
  const box = byId("commands-output");
  const outcome = commandOutcome(result);

  box.hidden = false;
  box.className = "output output--" + outcome.kind;
  byId("commands-output-title").textContent =
    outcome.label + "：" + ((result && result.name) || "（未命名）");
  const extra = [];
  if (outcome.detail) {
    extra.push(outcome.detail);
  }
  if (result && result.message) {
    extra.push(result.message);
  }
  if (result && result.server_id) {
    extra.push("实际下发到：" + result.server_id);
  }
  if (result && result.cmd) {
    extra.push("指令：" + result.cmd);
  }
  byId("commands-output-detail").textContent = extra.join(" ");
  const output = (result && result.output) || "";
  const body = byId("commands-output-body");
  body.textContent = output || "（服务器没有返回任何输出）";
  body.hidden = !output;
}

/* ------------------------------------------------------------------ */
/* AI 游戏工具（只读）                                                  */
/* ------------------------------------------------------------------ */

async function loadActions() {
  const body = byId("actions-body");
  const errBox = byId("actions-error");
  const warnBox = byId("actions-stale");
  try {
    const data = await bridge.apiGet("actions");
    errBox.hidden = true;
    // 注册错误必须显眼：它的症状是「AI 说没这个工具」，与「没开」长得一样。
    if (data.error) {
      errBox.hidden = false;
      errBox.textContent = "工具没有注册上，AI 调不到它们：" + data.error;
    }
    const tools = data.tools || [];
    const off = tools.filter((t) => !t.registered).map((t) => t.name);
    warnBox.hidden = !off.length;
    if (off.length) {
      warnBox.textContent = data.enabled
        ? "这些工具没有注册上，AI 调不到它们：" + off.join("、") + "。请热重载或重启插件。"
        : "定价工具已关闭（enable_actions = false）：" + off.join("、") +
          " 没有注册，物品、送礼、效果、传送不再有确认卡，也不按价目表收费。";
    }
    renderActions(tools);
  } catch (error) {
    emptyRow(body, 6, "读取失败", "error");
    errBox.hidden = true;
    warnBox.hidden = true;
    setMessage(byId("actions-msg"), errorText(error), "error");
  }
}

function renderActions(rows) {
  const body = byId("actions-body");
  if (!rows.length) {
    emptyRow(body, 6, "没有工具。");
    return;
  }
  body.replaceChildren();
  for (const t of rows) {
    const tr = document.createElement("tr");
    tr.appendChild(cell(t.name || "-", "mono"));
    const use = document.createElement("td");
    use.className = "cell--wrap";
    use.appendChild(el("div", "", t.label || "-"));
    if (t.desc) {
      use.appendChild(el("div", "hint", t.desc));
    }
    tr.appendChild(use);
    tr.appendChild(cell(t.pricing || "-", "cell--wrap"));
    tr.appendChild(cell(t.confirm || "-"));
    tr.appendChild(cell(t.registered ? "已注册" : "未注册"));
    const td = document.createElement("td");
    const params = t.params || [];
    if (!params.length) {
      td.textContent = "-";
    } else {
      for (const p of params) {
        td.appendChild(el(
          "div",
          "mono cell--wrap",
          (p.required ? "* " : "  ") + p.name + " : " + p.type,
        ));
      }
    }
    tr.appendChild(td);
    body.appendChild(tr);
  }
}

/* ------------------------------------------------------------------ */
/* 消息模板（提示词与文案）                                            */
/* ------------------------------------------------------------------ */

const PROMPTS_INTRO = "提示词与消息模板都在这里改，保存后下一轮对话即生效；系统提示词不受影响。物品价目表在「价目表」分组里。";

function applyPromptItems(items, groups) {
  const p = state.prompts;
  p.items = Array.isArray(items) ? items : [];
  p.byId = {};
  for (const item of p.items) {
    p.byId[item.id] = item;
  }
  if (Array.isArray(groups) && groups.length) {
    p.groups = groups;
  }
  if (p.group && !p.groups.some((g) => g.name === p.group)) {
    p.group = "";
  }
}

async function loadPrompts() {
  const msg = byId("prompts-msg");
  setMessage(msg, "读取中…", "busy");
  let data;
  try {
    data = await bridge.apiGet("prompts");
  } catch (error) {
    state.prompts.items = [];
    state.prompts.byId = {};
    renderPrompts();
    setMessage(msg, "读取消息模板失败：" + errorText(error), "error");
    return;
  }
  applyPromptItems((data && data.items) || [], (data && data.groups) || []);
  byId("prompts-intro").textContent = PROMPTS_INTRO +
    (data && data.path ? "（文件：" + data.path + "）" : "");
  renderPrompts();
  setMessage(msg, "", "");
}

/** 当前该显示哪些条目：有搜索词就跨分组搜，否则按选中的分组。 */
function visiblePromptItems() {
  const p = state.prompts;
  const query = p.query.trim().toLowerCase();
  if (query) {
    return p.items.filter((item) =>
      (item.title + " " + item.id + " " + item.desc + " " + item.group).toLowerCase().includes(query)
    );
  }
  if (p.group) {
    return p.items.filter((item) => item.group === p.group);
  }
  return p.items;
}

function renderPrompts() {
  renderPromptGroups();
  renderStats();

  const list = byId("prompts-list");
  list.replaceChildren();
  const items = visiblePromptItems();
  if (!state.prompts.items.length) {
    list.appendChild(el("p", "empty empty--block", "没能读到消息模板（原因见上面的红字）。"));
    return;
  }
  if (!items.length) {
    list.appendChild(el("p", "empty empty--block", "没有匹配这条搜索词的条目。"));
    return;
  }
  for (const item of items) {
    list.appendChild(promptCard(item));
  }
}

function renderPromptGroups() {
  const nav = byId("prompts-groups");
  nav.replaceChildren();
  const p = state.prompts;
  const modifiedOf = (list) => list.filter((item) => item.modified).length;
  nav.appendChild(groupButton("", "全部", p.items.length, modifiedOf(p.items), ""));
  for (const group of p.groups) {
    const inGroup = p.items.filter((item) => item.group === group.name);
    nav.appendChild(groupButton(
      group.name, group.name, inGroup.length, modifiedOf(inGroup), group.desc || "",
    ));
  }
}

function groupButton(name, label, count, modified, desc) {
  const node = el("button", "groupnav__item" +
    (state.prompts.group === name ? " is-active" : ""));
  node.type = "button";
  node.title = desc;
  node.appendChild(el("span", "groupnav__label", label));
  const meta = el("span", "groupnav__meta");
  meta.appendChild(el("span", "groupnav__count", String(count)));
  if (modified) {
    meta.appendChild(el("span", "pill pill--accent", "改 " + modified));
  }
  node.appendChild(meta);
  node.addEventListener("click", () => {
    state.prompts.group = name;
    state.prompts.query = "";
    byId("prompts-query").value = "";
    renderPrompts();
  });
  return node;
}

function promptCard(item) {
  const p = state.prompts;
  const draft = p.drafts[item.id];
  const shown = draft === undefined ? item.value : draft;

  const card = el("article", "entry" + (item.modified ? " entry--modified" : ""));

  const head = el("div", "entry__head");
  const heading = el("div", "entry__heading");
  heading.appendChild(el("h3", "entry__title", item.title));
  const sub = el("div", "entry__sub");
  sub.appendChild(el("code", "entry__id", item.id));
  sub.appendChild(el("span", "pill", item.kind === "prompt" ? "提示词" : "消息模板"));
  const pillModified = el("span", "pill pill--accent", "已修改");
  pillModified.hidden = !item.modified;
  sub.appendChild(pillModified);
  const pillUnsaved = el("span", "pill pill--warn", "未保存");
  sub.appendChild(pillUnsaved);
  heading.appendChild(sub);
  head.appendChild(heading);
  head.appendChild(el("div", "entry__group", item.group));
  card.appendChild(head);

  card.appendChild(el("p", "entry__desc", item.desc || ""));

  if (item.placeholders && item.placeholders.length) {
    const chips = el("div", "chips");
    for (const ph of item.placeholders) {
      const required = (item.required || []).includes(ph);
      const chip = button(ph, "chip chip--ph" + (required ? " chip--req" : ""), () => {
        insertAtCursor(editor, ph);
      }, required ? "必须保留（点击插入）" : "点击插入");
      chips.appendChild(chip);
    }
    card.appendChild(chips);
  }

  const lines = String(shown).split("\n").length;
  const editor = document.createElement("textarea");
  editor.className = "input entry__editor";
  editor.spellcheck = false;
  editor.setAttribute("aria-label", item.title);
  editor.rows = Math.min(16, Math.max(3, lines + 1));
  editor.value = String(shown);

  const msg = el("p", "msg entry__msg");
  msg.setAttribute("role", "status");

  const actions = el("div", "entry__actions");
  const left = el("div", "entry__group-btns");
  const btnPreview = button("预览", "btn", () => {
    previewPrompt(item);
  });
  const btnReset = button("恢复默认", "btn", () => {
    resetPrompt(item, [btnReset]);
  });
  btnReset.hidden = !item.modified;
  left.append(btnPreview, btnReset);
  const right = el("div", "entry__group-btns");
  const btnRevert = button("撤销更改", "btn", () => {
    delete p.drafts[item.id];
    renderPrompts();
  });
  const btnSave = button("保存", "btn btn--primary", () => {
    savePrompt(item, [btnSave, btnRevert], msg);
  });
  right.append(btnRevert, btnSave);
  actions.append(left, right);

  card.append(editor, msg, actions);

  const sync = () => {
    const dirty = editor.value !== item.value;
    pillUnsaved.hidden = !dirty;
    btnRevert.hidden = !dirty;
    btnSave.hidden = !dirty;
    if (dirty) {
      p.drafts[item.id] = editor.value;
    } else {
      delete p.drafts[item.id];
    }
  };
  editor.addEventListener("input", sync);
  sync();
  return card;
}

function insertAtCursor(field, text) {
  const start = field.selectionStart === undefined ? field.value.length : field.selectionStart;
  const end = field.selectionEnd === undefined ? field.value.length : field.selectionEnd;
  field.value = field.value.slice(0, start) + text + field.value.slice(end);
  const pos = start + text.length;
  if (field.setSelectionRange) {
    field.setSelectionRange(pos, pos);
  }
  field.dispatchEvent(new Event("input"));
}

/** 保存一条文案。后端校验不过时回一句人话，草稿留着让管理员接着改。 */
async function savePrompt(item, buttons, msg) {
  const text = state.prompts.drafts[item.id];
  setBusy(buttons, true);
  setMessage(msg, "保存中…", "busy");
  try {
    const result = await bridge.apiPost("prompts/save", { id: item.id, text: text });
    item.value = (result && result.value) || text;
    item.modified = !!(result && result.modified);
    delete state.prompts.drafts[item.id];
    const line = "已保存：" + item.title + "，下一轮对话即生效";
    setMessage(byId("prompts-msg"), line, "ok");
    toast(line);
    renderPrompts();
  } catch (error) {
    setMessage(msg, saveErrorText(error), "error");
    toast("没有保存：" + item.title, "error", 5000);
  } finally {
    setBusy(buttons, false);
  }
}

async function resetPrompt(item, buttons) {
  const title = item.title;
  setBusy(buttons, true);
  try {
    const result = await bridge.apiPost("prompts/reset", { id: item.id });
    applyPromptItems((result && result.items) || [], []);
    delete state.prompts.drafts[item.id];
    setMessage(byId("prompts-msg"), "已恢复默认：" + title, "ok");
    toast("已恢复默认：" + title);
    renderPrompts();
  } catch (error) {
    setMessage(byId("prompts-msg"), "恢复失败：" + errorText(error), "error");
  } finally {
    setBusy(buttons, false);
  }
}

/* ------------------------------------------------------------------ */
/* 预览：带颜色的部分按游戏里的效果显示                                  */
/* ------------------------------------------------------------------ */

/** Minecraft 的 16 个颜色名 → 色值（与游戏里一致）。 */
const MC_COLORS = {
  black: "#000000", dark_blue: "#0000aa", dark_green: "#00aa00", dark_aqua: "#00aaaa",
  dark_red: "#aa0000", dark_purple: "#aa00aa", gold: "#ffaa00", gray: "#aaaaaa",
  dark_gray: "#555555", blue: "#5555ff", green: "#55ff55", aqua: "#55ffff",
  red: "#ff5555", light_purple: "#ff55ff", yellow: "#ffff55", white: "#ffffff",
};
/** § 码 → 颜色名（大小写都算）。 */
const MC_SECTION_COLORS = {
  0: "black", 1: "dark_blue", 2: "dark_green", 3: "dark_aqua", 4: "dark_red", 5: "dark_purple",
  6: "gold", 7: "gray", 8: "dark_gray", 9: "blue", a: "green", b: "aqua", c: "red",
  d: "light_purple", e: "yellow", f: "white",
};
/** § 码 → 样式（类名是 mc- 加上这个名字）。 */
const MC_SECTION_STYLES = { k: "obfuscated", l: "bold", m: "strike", n: "underline", o: "italic" };
/** tellraw 组件上的事件 → 标签里怎么说。认不出的动作原样显示动作名。 */
const MC_EVENT_LABELS = {
  click: {
    copy_to_clipboard: "复制到剪贴板", run_command: "执行指令", suggest_command: "填进输入框",
    open_url: "打开链接", change_page: "翻页",
  },
  hover: { show_text: "悬停显示文字", show_item: "悬停显示物品", show_entity: "悬停显示实体" },
};

/**
 * 把一段带 Minecraft § 码的文本拆成 [{text, color, styles}]（纯函数，不碰 DOM）。
 *
 * 规矩与游戏里一致：§0–9、§a–f 换颜色并把加粗 / 斜体这些样式清掉；§k–§o 加样式；§r 全部清掉；
 * §x§R§R§G§G§B§B 是 RGB 色。认不出的 §（比如 §z、或孤零零一个 § 结尾）原样留在正文里，
 * 不吞字——游戏里它就是一个普通字符。
 */
function parseSection(text) {
  const runs = [];
  let color = "";
  let styles = [];
  let buf = "";
  const flush = () => {
    if (buf) {
      runs.push({ text: buf, color: color, styles: styles });
      buf = "";
      styles = styles.slice();
    }
  };
  for (let i = 0; i < text.length; i += 1) {
    if (text[i] !== "§" || i + 1 >= text.length) {
      buf += text[i];
      continue;
    }
    const code = text[i + 1].toLowerCase();
    if (code === "x") {
      // §x§R§R§G§G§B§B：六个「§ + 十六进制位」，从 §x 后面那一位开始读
      let hex = "";
      let j = i + 2;
      for (let k = 0; k < 6; k += 1) {
        if (j + 1 < text.length && text[j] === "§" && /[0-9a-f]/i.test(text[j + 1])) {
          hex += text[j + 1].toLowerCase();
          j += 2;
        } else {
          hex = "";
          break;
        }
      }
      if (hex) {
        flush();
        color = "#" + hex;
        styles = [];
        i = j - 1;
        continue;
      }
    } else if (MC_SECTION_COLORS[code]) {
      flush();
      color = MC_SECTION_COLORS[code];
      styles = [];
      i += 1;
      continue;
    } else if (MC_SECTION_STYLES[code]) {
      flush();
      styles.push(MC_SECTION_STYLES[code]);
      i += 1;
      continue;
    } else if (code === "r") {
      flush();
      color = "";
      styles = [];
      i += 1;
      continue;
    }
    buf += "§";
  }
  flush();
  return runs;
}

/** tellraw 的 JSON 数组才按组件显示：以 [ 开头、能解析、而且是数组；否则返回 null（当普通文本）。 */
function parseTellraw(text) {
  const s = String(text || "").trim();
  if (!s.startsWith("[")) {
    return null;
  }
  let doc;
  try {
    doc = JSON.parse(s);
  } catch (error) {
    return null;
  }
  return Array.isArray(doc) ? doc : null;
}

/** 组件里的 color：16 个颜色名或 #RRGGBB 才认，别的一律当没写（不把随手的字符串塞进 style）。 */
function mcColor(raw) {
  if (typeof raw !== "string") {
    return "";
  }
  const lower = raw.toLowerCase();
  // hasOwnProperty：表是普通对象，"constructor" 这种值不能顺着原型链摸到函数上去
  if (Object.prototype.hasOwnProperty.call(MC_COLORS, lower)) {
    return lower;
  }
  return /^#[0-9a-f]{6}$/.test(lower) ? lower : "";
}

/** 一段文字做成 span：颜色与样式只从上面几张表里来，正文一律 textContent。 */
function mcSpan(text, color, styles) {
  const node = document.createElement("span");
  if (color) {
    if (color.startsWith("#")) {
      node.style.color = color;
    } else {
      node.classList.add("mc-" + color);
    }
  }
  for (const style of styles || []) {
    node.classList.add("mc-" + style);
  }
  node.textContent = text;
  return node;
}

function mcEventTag(kind, event) {
  const table = MC_EVENT_LABELS[kind] || {};
  const action = (event && event.action) || "";
  const label = Object.prototype.hasOwnProperty.call(table, action) ? table[action] : action;
  let detail = "";
  if (!event) {
    return null;
  }
  if (kind === "click") {
    if (typeof event.value === "string") {
      detail = "「" + event.value + "」";
    } else if (typeof event.url === "string") {
      detail = "「" + event.url + "」";
    }
  } else if (action === "show_text" && typeof event.value === "string") {
    detail = "「" + event.value + "」";
  }
  return el("span", "mc-ev", (kind === "click" ? "点击：" : "悬停：") + label + detail);
}

/** 一批 tellraw 组件 → 节点：每个组件一个 span（extra 里的接在它里面，继承颜色），事件与说明跟在后面。 */
function tellrawNodes(list) {
  const out = [];
  for (const node of list || []) {
    if (typeof node === "string") {
      out.push(mcSpan(node, "", []));
      continue;
    }
    if (!node || typeof node !== "object") {
      continue;
    }
    const styles = [];
    for (const [key, name] of [["bold", "bold"], ["italic", "italic"], ["underlined", "underline"],
      ["strikethrough", "strike"], ["obfuscated", "obfuscated"]]) {
      if (node[key]) {
        styles.push(name);
      }
    }
    const span = mcSpan(node.text === undefined ? "" : String(node.text), mcColor(node.color), styles);
    for (const child of tellrawNodes(node.extra)) {
      span.appendChild(child);
    }
    out.push(span);
    for (const [kind, key] of [["click", "click_event"], ["hover", "hover_event"]]) {
      if (node[key]) {
        out.push(mcEventTag(kind, node[key]));
      }
    }
    // 只给游戏内私聊看的句子：踢出界面是纯文本，不显示它
    if (node._tellraw_only) {
      out.push(el("span", "mc-note", "（仅游戏内显示，踢出界面没有这句）"));
    }
  }
  return out;
}

/** 被踢出时看到的纯文本：与插件 nl_prompt._bind_hint_plain_text 同一条规矩（只拼顶层 text，跳过 _tellraw_only）。 */
function tellrawPlainText(list) {
  let out = "";
  for (const node of list || []) {
    if (!node || typeof node !== "object" || node._tellraw_only) {
      continue;
    }
    if (typeof node.text === "string") {
      out += node.text;
    }
  }
  return out;
}

/**
 * 预览文本 → {styled, nodes}。styled 为假表示没有颜色可显示（或认不出），调用方照旧显示纯文本。
 */
function buildPreview(text) {
  const doc = parseTellraw(text);
  if (doc) {
    return {
      styled: true,
      nodes: [el("span", "mc-cap", "游戏内（tellraw）看到的：")].concat(
        tellrawNodes(doc),
        [el("span", "", "\n"), el("span", "mc-cap", "被踢出时看到的（纯文本）："), mcSpan(tellrawPlainText(doc), "", [])],
      ),
    };
  }
  const runs = parseSection(String(text || ""));
  if (!runs.some((run) => run.color || run.styles.length)) {
    return { styled: false, nodes: [] };
  }
  return { styled: true, nodes: runs.map((run) => mcSpan(run.text, run.color, run.styles)) };
}

async function previewPrompt(item) {
  const draft = state.prompts.drafts[item.id];
  const body = draft === undefined ? { id: item.id } : { id: item.id, text: draft };
  const out = byId("prompt-preview-body");
  const hint = byId("prompt-preview-hint");
  const rawBox = byId("prompt-preview-raw-box");
  byId("prompt-preview-title").textContent = "预览 · " + item.title;
  out.textContent = "渲染中…";
  out.classList.remove("preview--game");
  hint.hidden = true;
  rawBox.hidden = true;
  openDialog("prompt-preview-dialog");
  try {
    const result = await bridge.apiPost("prompts/preview", body);
    const text = (result && result.text) || "（空）";
    const built = buildPreview(text);
    if (built.styled) {
      // 带颜色的放在深色底上看：游戏里聊天的底就是深色的，白字、暗色字都按实际效果看
      out.replaceChildren(...built.nodes);
      byId("prompt-preview-raw").textContent = text;
    } else {
      out.textContent = text;
    }
    out.classList.toggle("preview--game", built.styled);
    hint.hidden = !built.styled;
    rawBox.hidden = !built.styled;
  } catch (error) {
    out.textContent = "预览失败：" + errorText(error);
  }
}

const PROMPTS_RESET_DIALOG_ID = "prompts-reset-dialog";

function openPromptsResetConfirm() {
  openDialog(PROMPTS_RESET_DIALOG_ID);
}

function closePromptsResetConfirm() {
  closeDialog(PROMPTS_RESET_DIALOG_ID);
}

/** 🔴 **「全部恢复默认」的唯一调用点**，只挂在确认对话框里的按钮上（理由同迁移）。 */
async function runPromptsResetConfirm() {
  closePromptsResetConfirm();
  const msg = byId("prompts-msg");
  const buttons = [byId("prompts-reset-all"), byId("prompts-reset-confirm")];
  setBusy(buttons, true);
  setMessage(msg, "恢复中…", "busy");
  try {
    const result = await bridge.apiPost("prompts/reset", {});
    applyPromptItems((result && result.items) || [], []);
    state.prompts.drafts = {};
    setMessage(msg, (result && result.message) || "已全部恢复默认", "ok");
    toast("消息模板已全部恢复默认");
    renderPrompts();
  } catch (error) {
    setMessage(msg, "恢复失败：" + errorText(error), "error");
  } finally {
    setBusy(buttons, false);
  }
}

/* ------------------------------------------------------------------ */
/* 分区切换                                                            */
/* ------------------------------------------------------------------ */

function showSection(name) {
  for (const tab of byId("tabs").querySelectorAll(".tab")) {
    const active = tab.dataset.target === name;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  }
  for (const panel of document.querySelectorAll(".panel")) {
    panel.hidden = panel.id !== "section-" + name;
  }
}

/* ------------------------------------------------------------------ */
/* 事件绑定与启动                                                      */
/* ------------------------------------------------------------------ */

function bindSearch(queryId, stateKey, load) {
  byId(queryId).addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      state[stateKey] = byId(queryId).value.trim();
      load();
    }
  });
}

/**
 * 四个二次确认的接线——「确认不可绕过」的全部落点：
 *   触发器只开对话框；下发请求的函数只被对话框里的确认按钮引用。
 */
function bindConfirmControls() {
  byId("bindings-migrate").addEventListener("click", openMigrateConfirm);
  byId("bindings-migrate-cancel").addEventListener("click", closeMigrateConfirm);
  byId("bindings-migrate-confirm").addEventListener("click", runMigrateConfirm);

  byId("prompts-reset-all").addEventListener("click", openPromptsResetConfirm);
  byId("prompts-reset-cancel").addEventListener("click", closePromptsResetConfirm);
  byId("prompts-reset-confirm").addEventListener("click", runPromptsResetConfirm);

  byId("config-save").addEventListener("click", openConfigSaveConfirm);
  byId("config-save-cancel").addEventListener("click", closeConfigSaveConfirm);
  byId("config-save-confirm").addEventListener("click", runConfigSaveConfirm);
}

function bindEvents() {
  for (const tab of byId("tabs").querySelectorAll(".tab")) {
    tab.addEventListener("click", () => {
      showSection(tab.dataset.target);
    });
  }
  for (const stat of document.querySelectorAll(".stat")) {
    stat.addEventListener("click", () => {
      showSection(stat.dataset.goto);
    });
  }

  byId("refresh").addEventListener("click", refreshAll);

  byId("karma-search").addEventListener("click", () => {
    state.karmaQuery = byId("karma-query").value.trim();
    loadKarma();
  });
  bindSearch("karma-query", "karmaQuery", loadKarma);
  byId("karma-reload").addEventListener("click", () => {
    byId("karma-query").value = "";
    state.karmaQuery = "";
    loadKarma();
  });
  byId("karma-set").addEventListener("click", () => {
    const key = byId("karma-new-key").value.trim();
    const value = byId("karma-new-value").value.trim();
    if (!key) {
      setMessage(byId("karma-msg"), "身份键不能为空。", "error");
      return;
    }
    saveKarmaValue(key, value, [byId("karma-set")]);
    byId("karma-new-key").value = "";
    byId("karma-new-value").value = "";
  });

  byId("bindings-search").addEventListener("click", () => {
    state.bindingsQuery = byId("bindings-query").value.trim();
    loadBindings();
  });
  bindSearch("bindings-query", "bindingsQuery", loadBindings);
  byId("bindings-reload").addEventListener("click", () => {
    byId("bindings-query").value = "";
    state.bindingsQuery = "";
    loadBindings();
  });
  byId("bindings-rebind-submit").addEventListener("click", rebindBinding);

  byId("audit-search").addEventListener("click", () => {
    state.auditQuery = byId("audit-query").value.trim();
    loadAudit();
  });
  bindSearch("audit-query", "auditQuery", loadAudit);
  byId("audit-limit").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      loadAudit();
    }
  });
  byId("audit-reload").addEventListener("click", () => {
    byId("audit-query").value = "";
    state.auditQuery = "";
    loadAudit();
  });

  byId("actions-reload").addEventListener("click", loadActions);

  byId("config-reload").addEventListener("click", () => {
    if (!state.config.polling) {
      loadConfig(false, true);   // 改过还没保存的项留着
    }
  });
  byId("config-revert").addEventListener("click", () => {
    for (const item of state.config.items) {
      configWrite(item, item.field, item.value);
    }
    syncConfig();
  });

  byId("prompts-query").addEventListener("input", () => {
    state.prompts.query = byId("prompts-query").value;
    renderPrompts();
  });
  byId("prompts-reload").addEventListener("click", loadPrompts);
  byId("prompt-preview-close").addEventListener("click", () => {
    closeDialog("prompt-preview-dialog");
  });

  byId("commands-reload").addEventListener("click", loadCommands);
  byId("commands-add").addEventListener("click", addQuickCommand);
  for (const id of ["commands-new-name", "commands-new-cmd", "commands-new-server"]) {
    byId(id).addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        addQuickCommand();
      }
    });
  }

  bindConfirmControls();
}

async function refreshAll() {
  await Promise.all([
    loadServers(),
    loadKarma(),
    loadBindings(),
    loadDiagnostics(),
    loadConfig(true, true),
    loadPlayers(),
    loadAudit(),
    loadCommands(),
    loadActions(),
    loadPrompts(),
  ]);
}

/** 顶栏与标题跟着桥接给的上下文走（主题与配色令牌由桥接自己维护，这里不碰）。 */
function applyContext(ctx) {
  const context = ctx || {};
  const badge = byId("ctx-badge");
  badge.textContent = context.displayName || context.pluginName || "NetherLink";
  badge.title = [context.pluginName, context.pageTitle, context.locale]
    .filter(Boolean)
    .join(" / ");
  if (context.pageTitle) {
    document.title = context.pageTitle;
  }
  byId("page-sub").textContent =
    "服务器 " + location.host + " · 身份与好感数据来自本插件运行期状态";
}

function showFatal(detail) {
  const app = document.querySelector(".app");
  app.prepend(el("div", "alert alert--error",
    "面板打不开：" + detail + " 请从 AstrBot WebUI 的插件页打开本面板。"));
  byId("page-sub").textContent = "桥接不可用";
}

async function boot() {
  if (!bridge) {
    showFatal("桥接对象缺席。");
    return;
  }

  let ctx = {};
  try {
    ctx = (await bridge.ready()) || {};
  } catch (error) {
    // bridge 就绪失败不该让整页白掉：下面的 apiGet 会各自报错，管理员至少看得到界面。
    ctx = {};
  }
  applyContext(ctx);
  if (typeof bridge.onContext === "function") {
    bridge.onContext(applyContext);
  }

  bindEvents();
  await refreshAll();
}

boot();
