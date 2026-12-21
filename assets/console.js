"use strict";
const el = (id) => document.getElementById(id);
const h = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const paths = {
  home: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  cpu: "M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
  tools: "M4 5h16v14H4z M4 10h16 M9 10v9",
  network: "M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M2 12h20M12 2c-6 5-6 15 0 20 6-5 6-15 0-20",
  agent: "M4 7h16v13H4z M12 3v4 M8 12v2m8-2v2 M1 11v5m22-5v5",
  log: "M4 3h16v18H4zM8 8h8m-8 4h8m-8 4h5",
  shield: "M21 5 12 2 3 5v6q0 7 9 11 9-4 9-11z M8 12l3 3 5-6",
  git: "M6 3v12m0 0a3 3 0 1 0 0 6 3 3 0 1 0 0-6m3 3q9 0 9-9m0-6a3 3 0 1 0 0 6 3 3 0 1 0 0-6",
  folder: "M3 5h7l2 3h9v12H3z M3 11h18",
  file: "M5 2h9l5 5v15H5z M14 2v6h5 M9 13h6 M9 17h4",
  terminal: "m4 6 6 6-6 6 M13 18h8",
  alert: "M12 8v5m0 4v.1 M3 20 12 3l9 17z",
  report: "M5 4h14v16H5z M9 9h6 M9 13h6 M9 17h3",
  monitor: "M2 4h20v13H2z M12 17v4m-5 0h10",
  search: "M21 21l-5-5 M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0",
  help: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M9 9a3 3 0 1 1 4 3l-1 2m0 3v.1",
  refresh: "M3 11a9 9 0 0 1 15-5l3 3m0-6v6h-6M21 13a9 9 0 0 1-15 5l-3-3m0 6v-6h6",
  menu: "M3 6h18M3 12h18M3 18h18",
  down: "m6 9 6 6 6-6",
  right: "m9 5 7 7-7 7",
  left: "m15 5-7 7 7 7",
  close: "M6 6l12 12 M6 18 18 6",
};
const ico = (k) => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="' + paths[k] + '"/></svg>';
const words = {
  gate: "工具拦截规则",
  classify: "仓库分类",
  scan: "发现 Git 仓库",
  launch: "启动客户端",
  enroll: "注册 Agent",
  unenroll: "注销 Agent",
  resources: "资源查询",
  plan: "任务预检",
  probe: "网络检测",
  requested: "已请求",
  returned: "已返回",
  tool: "客户端操作",
  ok: "成功",
  failed: "失败",
  denied: "已拒绝",
  timeout: "超时",
  partial: "部分完成",
  started: "待核对",
  reconcile: "核对异常",
  register: "登记工作区",
  disable: "停用工作区",
  permit: "添加工具",
  revoke: "撤销工具",
  read: "读取文件",
  put: "写入文件",
  run: "运行工具",
  context: "查看范围",
  report: "主动上报",
  broker: "受控入口",
  policy: "策略管理",
  reported: "主动上报",
  observed: "外层观测",
  created: "新建",
  deleted: "删除",
  modified: "修改",
  build: "构建",
  install: "安装",
  config: "配置",
  artifact: "产物",
  process: "进程",
  network: "网络",
  publish: "发布",
  verify: "核验",
  file: "文件",
  other: "其他",
  unknown: "未知",
  main: "主仓库",
  worktree: "关联工作树",
  submodule: "子模块",
  bare: "裸仓库",
  separate: "分离目录",
  untested: "未检测",
  unavailable: "不可用",
  http_error: "服务错误",
  tunnel: "隧道",
  loopback: "回环",
  interface: "网络接口",
  active: "已连接",
  inactive: "未连接",
  up: "已启用",
  down: "未启用",
  operator: "本机管理",
  system: "系统",
  discovery: "仓库发现",
};
const w = (k) => (Object.hasOwn(words, k) ? words[k] : k);
const fmt = (n) =>
  n == null
    ? "—"
    : n >= 1e12
      ? (n / 1e12).toFixed(2) + " TB"
      : n >= 1e9
        ? (n / 1e9).toFixed(1) + " GB"
        : n >= 1e6
          ? (n / 1e6).toFixed(1) + " MB"
          : n >= 1e3
            ? (n / 1e3).toFixed(1) + " KB"
            : n + " B";
const date = (s, full = false) =>
  s
    ? new Date(s).toLocaleString(
        "zh-CN",
        full ? { hour12: false } : { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" },
      )
    : "—";
const badge = (s, c = "") => '<span class="tag ' + c + '">' + h(s) + "</span>";
const tile = (i, c = "") => '<i class="tile ' + c + '">' + ico(i) + "</i>";
const line = (k, v) => '<div class="line"><span>' + h(k) + "</span><strong>" + h(v) + "</strong></div>";
const empty = (s) => '<div class="empty">' + h(s) + "</div>";
const panel = (content, pad = false) =>
  '<section class="panel' + (pad ? " pad" : "") + '">' + content + "</section>";
const go = (v, t = "查看全部") =>
  '<button class="go" data-view="' + v + '">' + h(t) + ico("right") + "</button>";
const bar = (title, more = "") => '<div class="bar"><h2>' + h(title) + "</h2>" + more + "</div>";
const action = (a, t, c = "") =>
  '<button class="btn ' + c + '" data-action="' + a + '">' + h(t) + "</button>";
const cell = (t, sub = "") =>
  '<div class="cell"><b>' + h(t) + "</b>" + (sub ? "<small>" + h(sub) + "</small>" : "") + "</div>";
const code = (s) => "<code>" + h(s || "—") + "</code>";
const fail = (e) => ["failed", "timeout", "denied", "partial"].includes(e.status);
const result = (e) =>
  badge(
    w(e.status),
    e.status === "partial" || e.status === "started"
      ? "amber"
      : fail(e)
        ? "red"
        : ["requested", "returned"].includes(e.status)
          ? "blue"
          : "",
  );
const table = (head, rows, cls = "", hide = [], mobile = []) => {
  const row = (arr, tag) =>
    arr
      .map(
        (v, i) =>
          "<" +
          tag +
          ' class="' +
          (hide.includes(i) ? "hide" : mobile.includes(i) ? "smhide" : "") +
          '">' +
          v +
          "</" +
          tag +
          ">",
      )
      .join("");
  return rows.length
    ? '<table class="' +
        cls +
        '"><thead><tr>' +
        row(head.map(h), "th") +
        "</tr></thead><tbody>" +
        rows.map((r) => "<tr>" + row(r, "td") + "</tr>").join("") +
        "</tbody></table>"
    : empty("这个范围内没有记录");
};
const meter = (n, c = "") =>
  '<div class="meter ' +
  c +
  '"><span style="width:' +
  Math.min(100, Math.max(0, n)).toFixed(2) +
  '%"></span></div>';
const search = (text, value = "") =>
  '<label class="search">' +
  ico("search") +
  '<input type="search" id="q" aria-label="' +
  h(text) +
  '" placeholder="' +
  h(text) +
  '" value="' +
  h(value) +
  '"></label>';
const select = (id, title, values, selected) =>
  '<select id="' +
  id +
  '" aria-label="' +
  h(title) +
  '"><option value="">' +
  h(title) +
  "</option>" +
  [...new Set(values)]
    .sort()
    .map(
      (k) =>
        '<option value="' + h(k) + '" ' + (selected === k ? "selected" : "") + ">" + h(w(k)) + "</option>",
    )
    .join("") +
  "</select>";
const state = JSON.parse(el("data").textContent),
  live = !!state.live;
let auth = "",
  D,
  R,
  N,
  A,
  P,
  events,
  files,
  tools,
  active,
  installed,
  summary;
let view = state.page || "home",
  page = 0,
  filter = {},
  projectPage = null,
  projectSeq = 0;
const groups = [
  [
    "机器系统",
    [
      ["resources", "计算与存储", "cpu"],
      ["tools", "工具与环境", "terminal"],
      ["network", "网络连接", "network"],
    ],
  ],
  [
    "Agent",
    [
      ["agents", "接入管理", "agent"],
      ["events", "执行记录", "log"],
    ],
  ],
  ["项目", [["projects", "项目空间", "git"]]],
];
const home = ["home", "总览", "home"],
  pages = [home, ["files", "文件与产物", "file"], ...groups.flatMap((g) => g[1])];
function notice(text, bad = false) {
  el("notice").textContent = text;
  el("notice").className = bad ? "error" : "";
}
function show(title, html) {
  el("title").textContent = title;
  el("body").innerHTML = html;
  el("detail").showModal();
}
async function api(path, payload = {}) {
  const res = await fetch("/" + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: "Bearer " + auth },
    body: JSON.stringify(payload),
    credentials: "omit",
    cache: "no-store",
  });
  if (!res.ok) throw new Error("request failed");
  return res.json();
}
function setData(data) {
  D = data;
  R = D.resources;
  N = R.network;
  A = D.agents;
  P = D.projects;
  summary = P.scan || {};
  active = A.filter((x) => x.registered);
  installed = A.filter((x) => x.installed);
  tools = R.tools.filter((x) => x.found);
  const open = new Set(D.pending.map((x) => x.run));
  events = D.events.filter((e) => e.status !== "started" || open.has(e.run));
  files = events.flatMap((e) => {
    const d = e.detail,
      changes = [...(d.changes || [])];
    if (d.path && d.change && e.status === "ok") changes.push(d);
    for (const path of d.paths || []) changes.push({ path, change: "reported" });
    return changes.map((f) => ({ ...e, f }));
  });
  projectPage = { ...P, rows: P.rows.slice(0, pageSize), limit: pageSize };
}
function nav() {
  const counts = {
    agents: active.length,
    projects: P.categories.user,
    policy: D.spaces.filter((x) => x.enabled).length,
  };
  const entry = ([k, t, i]) =>
    '<button class="nav" data-view="' +
    k +
    '">' +
    ico(i) +
    h(t) +
    (counts[k] != null ? "<b>" + counts[k] + "</b>" : "") +
    "</button>";
  el("nav").innerHTML =
    entry(home) +
    groups
      .map(
        ([name, links], i) =>
          '<button class="navGroup" data-group="' +
          i +
          '" aria-expanded="true" aria-controls="group' +
          i +
          '">' +
          h(name) +
          ico("down") +
          '</button><div id="group' +
          i +
          '">' +
          links.map(entry).join("") +
          "</div>",
      )
      .join("");
  el("device").innerHTML =
    '<div class="identity">' +
    ico("monitor") +
    "<div><p>" +
    h(platform()) +
    "</p><small>AgentOS " +
    h(R.environment.runtime) +
    " · " +
    (live ? "本机控制台" : "离线快照") +
    "</small></div></div>";
  el("stamp").textContent = (live ? "更新于 " : "快照于 ") + date(D.sampled_at * 1000);
  el("integrity").innerHTML =
    ico("shield") + h(D.integrity.entries) + " 条事件 · " + (live ? "校验记录" : "本地记录");
  el("foot").textContent =
    (live
      ? "仅本机连接"
      : P.count > P.rows.length
        ? "离线快照仅显示前 " + P.rows.length + " 个项目"
        : "离线浏览") +
    "  ·  " +
    events.length +
    " 条近期记录  ·  " +
    D.pending.length +
    " 条待核对";
}
function platform() {
  return (
    (D.system === "macos" ? "macOS" : D.system === "linux" ? "Linux" : D.system) +
    " " +
    R.environment.os_version
  );
}
const clientName = (id) => A.find((v) => v.id === id)?.name || w(id);
const label = (e) =>
  e.op === "launch"
    ? (e.detail.version_only ? "检查客户端 · " : "启动客户端 · ") + clientName(e.agent)
    : e.op === "report"
      ? w(e.detail.effect) + " · " + w(e.detail.label)
      : e.detail.path || [w(e.op), e.detail.tool || e.detail.client].filter(Boolean).join(" · ");
const eventIcon = (e) =>
  ({ observed: "tools", reported: "report", policy: "shield", broker: "terminal" })[e.kind] || "log";
function metric(target, icon, t, v, sub, tone, denom) {
  return (
    '<button class="metric" data-view="' +
    target +
    '"><div class="caption">' +
    h(t) +
    tile(icon, tone) +
    "</div><strong>" +
    h(v) +
    (denom != null ? "<em>/ " + h(denom) + "</em>" : "") +
    "</strong><small>" +
    h(sub) +
    "</small></button>"
  );
}
function eventItems(n) {
  return (
    '<div class="items">' +
    (events
      .slice(0, n)
      .map(
        (e) =>
          '<button class="item" data-event="' +
          e.seq +
          '">' +
          tile(
            eventIcon(e),
            fail(e) ? "amber" : e.kind === "policy" ? "violet" : e.kind === "observed" ? "blue" : "",
          ) +
          '<div class="copy"><b>' +
          h(label(e)) +
          "</b><small>" +
          h(w(e.space)) +
          " · " +
          h(clientName(e.agent)) +
          "</small></div>" +
          result(e) +
          "<time>" +
          date(e.ts) +
          "</time></button>",
      )
      .join("") || empty("暂无执行记录")) +
    "</div>"
  );
}
function drive(d) {
  const pct = d.total_bytes ? 100 - (100 * d.free_bytes) / d.total_bytes : 0;
  return (
    '<div class="gauge">' +
    line(d.mount === "/" ? "系统盘" : d.mount?.split("/").pop() || "数据盘", fmt(d.free_bytes) + " 可用") +
    meter(pct) +
    "<small>已用 " +
    fmt(d.total_bytes - d.free_bytes) +
    " / " +
    fmt(d.total_bytes) +
    " · " +
    h(d.type.toUpperCase()) +
    "</small></div>"
  );
}
function machine() {
  const stat = (t, n) => "<div><small>" + h(t) + "</small><b>" + h(n) + "</b></div>";
  return (
    '<div class="smallStats">' +
    stat("逻辑处理器", D.cpu_count + " 核") +
    stat("物理内存", fmt(R.memory.total_bytes)) +
    stat("1 分钟负载", D.load[0].toFixed(2)) +
    "</div>" +
    R.drives.slice(0, 2).map(drive).join("") +
    '<div class="band">' +
    line("可用工具", tools.length + " / " + R.tools.length) +
    line("默认网络", N.interfaces.find((i) => i.default)?.name || "未识别") +
    "</div>"
  );
}
function overview() {
  const enabled = D.spaces.filter((p) => p.enabled).length;
  const cards =
    metric(
      "agents",
      "agent",
      "已注册 Agent",
      active.length,
      installed.length + " 个本机客户端",
      "",
      A.length,
    ) +
    metric(
      "projects",
      "git",
      "用户项目",
      P.scan ? P.categories.user : "—",
      P.scan ? "按 Git 仓库归组" : "尚未建立索引",
      "blue",
    ) +
    metric(
      "projects",
      "folder",
      "已启用工作区",
      enabled,
      D.spaces.filter((p) => p.enabled && p.write.length).length + " 个允许写入",
      "violet",
    ) +
    metric(
      "tools",
      "terminal",
      "可用工具",
      tools.length,
      R.tools.length - tools.length + " 个暂未找到",
      "amber",
      R.tools.length,
    );
  const agentRows = A.map(
    (a) =>
      '<button class="item" data-view="agents"><span class="dot' +
      (a.registered ? "" : " off") +
      '"></span><div class="copy"><b>' +
      h(a.name) +
      '</b></div><span class="smhide">' +
      code(a.path) +
      "</span>" +
      badge(a.registered ? "已注册" : a.installed ? "未注册" : "未安装", a.registered ? "" : "gray") +
      "</button>",
  ).join("");
  const ok = N.targets.filter((t) => t.status === "ok").length;
  const network = N.targets
    .map(
      (t) =>
        '<button class="item" data-view="network"><span class="dot ' +
        (t.status === "ok" ? "" : t.status === "untested" ? "off" : "warn") +
        '"></span><div class="copy"><b>' +
        h(t.id) +
        "</b></div><small>" +
        h(t.ms == null ? "" : t.ms + " ms") +
        "</small>" +
        badge(
          t.status === "ok" ? "正常" : t.http ? "HTTP " + t.http : w(t.status),
          t.status === "ok" ? "" : "amber",
        ) +
        "</button>",
    )
    .join("");
  return (
    '<div class="metrics">' +
    cards +
    '</div><div class="split">' +
    panel(bar("最近操作", go("events")) + eventItems(5)) +
    panel(bar("机器状态", go("resources", "查看资源")) + machine(), true) +
    '</div><div class="split">' +
    panel(bar("Agent 接入", go("agents", "管理接入")) + '<div class="items">' + agentRows + "</div>") +
    panel(
      bar("网络检测", go("network", ok + " / " + N.targets.length + " 正常")) +
        '<div class="items">' +
        (network || empty("尚未设置检测目标")) +
        "</div>",
    ) +
    "</div>"
  );
}
const pageSize = 12,
  opened = new Set();
const matchText = (v, q) =>
  String(v || "")
    .toLowerCase()
    .includes((q || "").trim().toLowerCase());
const projectName = (r) => r.path.split("/").pop() || r.path;
function pager(total, start, limit) {
  if (total <= limit) return "";
  return (
    '<div class="pager"><span>共 ' +
    total +
    ' 条</span><button class="iconbtn" aria-label="上一页" data-action="prev" ' +
    (!start ? "disabled" : "") +
    ">" +
    ico("left") +
    "</button>" +
    (1 + Math.floor(start / limit)) +
    " / " +
    Math.ceil(total / limit) +
    '<button class="iconbtn" aria-label="下一页" data-action="next" ' +
    (start + limit >= total ? "disabled" : "") +
    ">" +
    ico("right") +
    "</button></div>"
  );
}
function checkoutHtml(c) {
  const s = c.workspace,
    recent = s ? events.filter((e) => e.space === s.id) : [],
    artifacts = s ? files.filter((e) => e.space === s.id) : [];
  const title = c.kind === "main" ? "主工作树" : c.kind === "worktree" ? "关联工作树" : w(c.kind);
  return (
    '<section class="checkout"><div class="row">' +
    badge(title, c.kind === "worktree" ? "blue" : "") +
    "<b>" +
    h(c.path.split("/").pop()) +
    "</b>" +
    badge(s ? (s.enabled ? "已接入" : "已停用") : "仅发现", "gray") +
    "</div><p>" +
    code(c.path) +
    "</p>" +
    (s
      ? "<p>工作区　" +
        h(s.id) +
        "　·　" +
        (s.read ? "允许读取" : "未授权文件读取") +
        "　·　" +
        (s.write.length ? "可写 " + h(s.write.join("、")) : "未授权写入") +
        "</p><p>Agent　" +
        h(s.agents.map(clientName).join("、") || "无") +
        "　·　固定工具　" +
        h(s.tools.join("、") || "无") +
        '</p><div class="links"><button class="go" data-scoped="events" data-space="' +
        h(s.id) +
        '">近期操作 ' +
        recent.length +
        ico("right") +
        '</button><button class="go" data-scoped="files" data-space="' +
        h(s.id) +
        '">文件与产物 ' +
        artifacts.length +
        ico("right") +
        "</button></div>"
      : "<p>已发现这个目录，尚未授予 Agent 访问权限。</p>") +
    "</section>"
  );
}
function projectList(data) {
  const rows = data.rows;
  const cards = rows
    .map((r) => {
      const enrolled = r.checkouts.filter((c) => c.workspace?.enabled).length;
      return (
        '<details class="project" data-repo="' +
        h(r.group) +
        '" ' +
        (opened.has(r.group) ? "open" : "") +
        "><summary>" +
        ico("right") +
        tile("git", r.checkouts.length > 1 ? "" : "gray") +
        cell(projectName(r), r.path) +
        '<small class="smhide">' +
        enrolled +
        " 个工作区已接入</small>" +
        badge(
          r.checkouts.length + (r.kind === "bare" ? " 个目录" : " 棵工作树"),
          r.checkouts.length > 1 ? "" : "gray",
        ) +
        '</summary><div class="branches">' +
        r.checkouts.map(checkoutHtml).join("") +
        "</div></details>"
      );
    })
    .join("");
  return (
    (cards || empty(P.scan ? "没有匹配的项目" : "尚未建立项目索引")) +
    pager(data.count, data.offset, data.limit)
  );
}
function projectsView() {
  const scan = P.scan;
  return panel(
    '<div class="actions">' +
      search("按仓库名称或工作树路径搜索", filter.q) +
      action("reset", "重置") +
      (live ? action("scan", scan ? "重新扫描" : "扫描本机", "fill") : "") +
      '</div><div id="list">' +
      projectList(projectPage) +
      '</div><div class="metadata">' +
      (scan
        ? "用户项目 " +
          P.categories.user +
          " 个　·　已排除工具和临时仓库　·　上次扫描 " +
          date(scan.at, true) +
          "　·　" +
          scan.inaccessible +
          " 个位置不可读"
        : "尚未扫描") +
      "</div>",
  );
}
async function loadProjects() {
  const n = ++projectSeq,
    q = filter.q || "";
  const limit = pageSize,
    offset = page * limit;
  if (live) {
    const next = await api("projects", { view: "user", query: q, offset, limit });
    if (n !== projectSeq) return;
    projectPage = next;
  } else {
    const rows = P.rows.filter((r) => r.checkouts.some((c) => matchText(c.path, q)));
    projectPage = { rows: rows.slice(offset, offset + limit), offset, limit, count: rows.length };
  }
  if (n === projectSeq && view === "projects") el("list").innerHTML = projectList(projectPage);
}
function recordList() {
  const listing = view === "files" ? files : events;
  const rows = listing.filter(
    (e) =>
      (!filter.agent || e.agent === filter.agent) &&
      (!filter.space || e.space === filter.space) &&
      (!filter.kind || e.kind === filter.kind) &&
      (!filter.status || e.status === filter.status) &&
      matchText(
        [label(e), e.space, e.agent, e.task, e.detail.reason, e.f?.path, w(e.op)].join(" "),
        filter.q,
      ),
  );
  const group = view === "files";
  page = Math.min(page, Math.max(0, Math.ceil(rows.length / pageSize) - 1));
  const offset = page * pageSize;
  const tableRows = rows
    .slice(offset, offset + pageSize)
    .map((e) => [
      '<button data-event="' +
        e.seq +
        '">' +
        h(group ? e.f.path : label(e)) +
        "</button><small>" +
        h(group ? w(e.f.change) : clientName(e.agent)) +
        "</small>",
      cell(w(e.space), w(e.task)),
      h(w(e.kind)),
      date(e.ts, true),
      result(e),
    ]);
  return (
    table([group ? "路径" : "操作", "工作区与任务", "来源", "时间", "状态"], tableRows, "events", [2], [3]) +
    pager(rows.length, offset, pageSize)
  );
}
function recordView() {
  return panel(
    '<div class="actions">' +
      search("查找操作、任务、文件", filter.q) +
      select(
        "agent",
        "全部 Agent",
        events.map((e) => e.agent),
        filter.agent,
      ) +
      select(
        "space",
        "全部工作区",
        [...D.spaces.map((s) => s.id), ...events.map((e) => e.space)],
        filter.space,
      ) +
      select(
        "kind",
        "所有来源",
        events.map((e) => e.kind),
        filter.kind,
      ) +
      select(
        "status",
        "所有结果",
        events.map((e) => e.status),
        filter.status,
      ) +
      action("reset", "重置") +
      '</div><div id="list">' +
      recordList() +
      '</div><div class="metadata">仅显示近期已记录的操作。外层观测和主动上报不等于受控执行。</div>',
  );
}
let debounce;
document.addEventListener(
  "toggle",
  (ev) => {
    const key = ev.target.dataset?.repo;
    if (key) ev.target.open ? opened.add(key) : opened.delete(key);
  },
  true,
);
document.addEventListener("input", (ev) => {
  if (!["events", "files", "projects"].includes(view)) return;
  const key = ev.target.id;
  if (!["agent", "space", "kind", "q", "status"].includes(key)) return;
  filter[key] = ev.target.value;
  page = 0;
  if (view === "projects") {
    clearTimeout(debounce);
    debounce = setTimeout(() => loadProjects().catch(() => notice("索引查询失败。", true)), 120);
  } else el("list").innerHTML = recordList();
});

function content() {
  if (view === "home") return overview();
  if (view === "resources")
    return (
      '<div class="pair">' +
      panel(bar("系统资源") + machine(), true) +
      panel(
        bar("运行环境") +
          line("平台", platform()) +
          line("架构", D.arch) +
          line("空闲内存", fmt(R.memory.free_bytes)) +
          line("执行适配", D.backend) +
          line("平均负载 · 1 / 5 / 15 分钟", D.load.map((x) => x.toFixed(2)).join(" / ")),
        true,
      ) +
      "</div>" +
      panel(
        bar("本机磁盘") +
          table(
            ["挂载点", "格式", "总容量", "可用"],
            R.drives.map((d) => [code(d.mount), h(d.type), fmt(d.total_bytes), fmt(d.free_bytes)]),
          ),
      )
    );
  if (view === "tools")
    return (
      panel(
        bar("环境配置") +
          '<div class="badgebar">' +
          R.environment.present.map((t) => badge(t)).join("") +
          '</div><p class="note">只展示已设置的变量名和工具搜索目录。</p>' +
          R.environment.paths.map((p) => code(p)).join("　"),
        true,
      ) +
      panel(
        bar("工具目录", badge(tools.length + " 个可用")) +
          table(
            ["名称", "命令入口", "版本", "状态"],
            R.tools.map((t) => [
              h(t.name),
              code(t.path),
              h(t.package_version || "—"),
              badge(t.found ? "可用" : "未找到", t.found ? "" : "gray"),
            ]),
            "",
            [],
            [2],
          ),
      )
    );
  if (view === "network")
    return (
      panel(
        bar("连通性检测") +
          table(
            ["目标", "响应", "用时", "检测时间"],
            N.targets.map((t) => [
              h(t.id),
              badge(t.http || w(t.status), t.status === "ok" ? "" : "amber"),
              t.ms == null ? "—" : t.ms + " ms",
              date(t.at, true),
            ]),
            "",
            [],
            [3],
          ),
      ) +
      panel(
        bar("网络与代理") +
          line("隧道接口", N.tunnel_interfaces) +
          line("系统代理模式", N.system_proxy_modes.join(", ") || "未检测到") +
          line("代理变量", N.proxy_environment.join(", ") || "未检测到") +
          '<p class="note">隧道接口仅表示系统存在相关设备。主机连通性与受控进程权限分开判断。</p>',
        true,
      ) +
      panel(
        bar("网络接口") +
          table(
            ["名称", "类型", "状态", "默认路由"],
            N.interfaces.map((i) => [
              code(i.name),
              h(w(i.type)),
              h(w(i.state)),
              i.default ? badge("默认") : "—",
            ]),
          ),
      )
    );
  if (view === "agents") {
    const detail = A.map((a) => {
      const control =
        live && a.installed
          ? '<button class="btn ' +
            (a.registered ? "" : "fill") +
            '" data-client="' +
            h(a.id) +
            '">' +
            (a.registered ? "注销" : "注册") +
            "</button>"
          : badge(a.installed ? "快照" : "未安装", "gray");
      return [
        cell(a.name, a.id),
        code(a.path),
        badge(a.registered ? "已注册" : a.installed ? "已注销" : "未安装", a.registered ? "" : "gray"),
        cell(
          a.last_hook ? date(a.last_hook, true) : "暂无回执",
          a.gated_workspaces ? a.gated_workspaces + " 个工作区有规则" : "仅观测",
        ),
        control,
      ];
    });
    return (
      panel(
        bar("本机客户端", badge(active.length + " 个已注册")) +
          table(["客户端", "安装位置", "注册状态", "最近工具回执", "管理"], detail, "", [1], [2]),
      ) +
      '<div class="pair">' +
      panel(
        bar("如何接入") +
          '<p class="note">注册后仍需配置原生 Hook 或扩展。已注册的客户端首次在授权目录内上报工具事件后，表格会显示回执时间。注销后停止接收新事件，已有记录保留。</p><pre>agentos-runtime integration codex</pre>',
        true,
      ) +
      panel(
        bar("观测范围", go("events", "查看事件")) +
          '<p class="note">原生客户端可以根据工具调用前的策略答复拒绝操作。它自行决定如何执行答复。只有通过受控入口启动的固定命令会应用系统隔离规则。</p>' +
          (live ? "" : "<pre>agentos-runtime console --open</pre>"),
        true,
      ) +
      "</div>"
    );
  }
  if (view === "projects") return projectsView();
  return recordView();
}
function render() {
  const meta = pages.find((p) => p[0] === view) || home;
  document.title = "AgentOS · " + meta[1];
  el("heading").textContent = meta[1];
  el("subtitle").textContent =
    {
      home: "本机资源、Agent 接入与项目动态",
      events: "受控操作、外层观测与主动上报",
      projects: "按 Git 仓库聚合，点击项目查看全部工作树、授权和产物。",
      agents: "系统发现和注册状态",
      policy: "接入端、目录与允许的命令",
      network: "最近一次主动检测的结果",
      files: "仅含已记录的相对路径",
    }[view] || platform();
  for (const b of document.querySelectorAll("nav [data-view]")) {
    if (b.dataset.view === (view === "files" ? "projects" : view)) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  }
  el("view").innerHTML = content();
  if (view === "files") el("subtitle").innerHTML = go("projects", "返回项目空间");
}
async function update() {
  setData(live ? await api("snapshot") : state);
  nav();
  render();
  if (view === "projects") await loadProjects();
}
async function boot() {
  if (live) {
    const fragment = location.hash.slice(1);
    if (/^[a-f0-9]{64}$/.test(fragment)) {
      sessionStorage.setItem("agentos-console", fragment);
      history.replaceState(null, "", "/");
    }
    auth = sessionStorage.getItem("agentos-console") || "";
  }
  el("menu").innerHTML = ico("menu");
  el("close").innerHTML = ico("close");
  el("help").innerHTML = ico("help");
  el("reload").innerHTML = ico("refresh") + (live ? "刷新" : "快照说明");
  await update();
}
document.addEventListener("click", async (ev) => {
  const b = ev.target.closest(
    "[data-action],[data-view],[data-group],[data-event],[data-client],[data-scoped]",
  );
  if (!b) return;
  const a = b.dataset.action;
  try {
    if (a === "collapse" || a === "expand") {
      document.body.classList.toggle("navOn", a === "expand");
      return;
    }
    if (b.dataset.group) {
      const g = el("group" + b.dataset.group);
      g.hidden = !g.hidden;
      b.setAttribute("aria-expanded", String(!g.hidden));
      return;
    }
    if (b.dataset.view || b.dataset.scoped) {
      clearTimeout(debounce);
      projectSeq++;
      view = b.dataset.view || b.dataset.scoped;
      page = 0;
      filter = b.dataset.space ? { space: b.dataset.space } : {};
      notice("");
      document.body.classList.remove("navOn");
      render();
      window.scrollTo(0, 0);
      if (view === "projects") await loadProjects();
      return;
    }
    if (["reset", "prev", "next"].includes(a)) {
      if (a === "reset") {
        page = 0;
        filter = {};
        render();
      } else page += a === "prev" ? -1 : 1;
      if (view === "projects") await loadProjects();
      else el("list").innerHTML = recordList();
      return;
    }
    if (b.dataset.event) {
      const e = events.find((x) => x.seq === Number(b.dataset.event));
      return show(
        label(e),
        line("工作区", w(e.space)) +
          line("Agent", clientName(e.agent)) +
          line("任务", w(e.task)) +
          line("时间", date(e.ts, true)) +
          line("结果", w(e.status)) +
          line("来源", w(e.kind)) +
          "<pre>" +
          h(JSON.stringify(e.detail, null, 2)) +
          "</pre>",
      );
    }
    if (a === "close") return el("detail").close();
    if (a === "help" || (!live && ["verify", "refresh"].includes(a)))
      return show(
        "使用说明",
        '<p class="note">已授权工作区与系统发现的仓库分别管理。记录只覆盖经过受控入口的操作、已接入的观测和主动上报。快照不会自动更新。</p><pre>agentos-runtime console --open\nagentos-runtime dashboard\nagentos-runtime verify</pre><p class="note">真实快照和本机控制台链接仅供本人使用。</p>',
      );
    if (!live) return;
    if (a === "verify") {
      b.disabled = true;
      const v = await api("verify");
      notice("校验通过，共 " + v.entries + " 条事件。");
      return;
    }
    if (b.dataset.client) {
      b.disabled = true;
      const entry = A.find((e) => e.id === b.dataset.client);
      const v = await api("enroll", { id: entry.id, enabled: !entry.registered });
      notice(entry.name + (v.registered ? " 已注册" : " 已注销"));
      await update();
      return;
    }
    if (a === "scan") {
      b.disabled = true;
      notice("正在扫描本机可读目录…");
      await api("rescan");
      notice("扫描完成，已更新本机索引。");
      page = 0;
      filter = {};
      await update();
      return;
    }
    if (a === "refresh") {
      notice("");
      await update();
    }
  } catch {
    notice("操作未完成，请检查本机控制台是否仍在运行，或在终端运行复检。", true);
  } finally {
    b.disabled = false;
  }
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") document.body.classList.remove("navOn");
});
boot().catch(() => {
  notice("连接未建立。请从本机控制台重新打开。", true);
  el("subtitle").textContent = "暂时无法读取本机状态";
});
