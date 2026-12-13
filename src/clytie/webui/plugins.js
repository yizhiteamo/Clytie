import {loadPanels, simplePanel} from "./panels.js";
import {$, api, ask, button, companionPath, el, icon, run, span, svg, toggle} from "./common.js";
import {configEditor} from "./config.js";

import {settingsEditor} from "./model-settings.js";

const categories = {behavior:"行为", tool:"能力", channel:"平台", model:"模型", transcriber:"转写", memory:"记忆", notifier:"通知", other:"其他"};
const permissions = {
  "memory.read.public":"读取当前场景可见的非私密记忆", "memory.read.private":"私聊中读取私密记忆",
  "memory.write":"写入或修订记忆", "message.proactive":"主动发起消息", "message.react":"表情回应",
  peer:"使用伴侣通道", "model.invoke":"调用模型", network:"访问网络", "network.public":"只访问公网",
  "assets.write":"写入资产库", "appearance.read":"读取自己的形象资料", "media.inbound.read":"读取聊天中的图片",
  "video.upload":"视频的画面和声音会发给看视频的服务商",
  "audio.upload":"把语音、她的名字和转写提示词发给转写服务商",
  subprocess:"启动子进程", gpu:"使用 GPU", "feed.submit":"提交动态",
};
const kinds = {required:["need","必须"], optional:["optional","可选"], proactive:["hint","可以让她用"], core:["core","经由本体"]};
const pending = p => p.permissions.filter(x => x.status === "pending");
const detail = $("#plugin-detail"), search = $("#pl-search"), related = $("#pl-related");
let items = [], picked, context, editor, serial = 0, expanded = false, filtered = false;
const settingPages = [
  {page:"models", name:"模型", category:"model"},
  {page:"replies", name:"回复提示", category:"behavior"},
];
export function updatePluginStatus(row) {
  if (context) context.row = row;
  editor?.setRunning?.(["running", "degraded"].includes(row.state));
}
const observer = new ResizeObserver(draw);
export function hasEdits() { return !!editor?.dirty(); }
export function resetPlugins() {
  serial++;
  observer.disconnect();
  context = picked = editor = undefined;
  items = [];
  search.value = "";
  filtered = expanded = false;
  detail.replaceChildren();
  $("#companion-settings").replaceChildren();
  $("#plugin-list").replaceChildren();
}
function blob(category, large = false) {
  const name = {channel:"platform", tool:"ability", notifier:"gift", memory:"model", other:"behavior"}[category] || category;
  return el("span", "blob-ic " + category + (large ? " lg" : ""), icon(name || "behavior"));
}
function renderList() {
  const list = $("#plugin-list");
  list.replaceChildren();
  const count = items.filter(p => pending(p).length).length;
  $("#count").replaceChildren(items.length + " 个插件 · ", span(count + " 个等你确认权限", count ? "err" : "muted"));
  related.setAttribute("aria-pressed", filtered);
  related.textContent = "只看和 " + (picked?.name || "它") + " 有关的";
  related.hidden = !picked || !!picked.page;
  const settings = $("#companion-settings");
  settings.replaceChildren(...settingPages.map(p => {
    const entry = button(el("span", "in", blob(p.category), el("b", "hand", p.name)), () => select(p), "plugin");
    entry.dataset.pageSetting = p.page;
    entry.setAttribute("aria-pressed", p === picked);
    return entry;
  }));
  const needle = search.value.trim().toLowerCase();
  for (const [category, title] of Object.entries(categories)) {
    const group = el("div");
    for (const p of items.filter(x => (Object.hasOwn(categories, x.category) ? x.category : "other") === category)) {
      const edges = (picked?.relations || []).filter(r => r.id === p.id);
      if (filtered && !edges.length && p !== picked) continue;
      if (![p.name,p.id,p.summary].join(" ").toLowerCase().includes(needle)) continue;
      const name = el("b", "hand", p.name);
      const failed = ["start_failed","failed","error","startup_failed","dependency_unavailable","migration_pending","state_missing"].includes(p.reason);
      if (pending(p).length) name.append(span("等你确认", "stamp s-rose"));
      else if (failed) name.append(span("启动失败", "stamp s-rose"));
      else if (!p.enabled) name.append(span("已停用", "stamp s-ink"));
      const body = el("span", "grow", name, span(p.summary, "small muted summary"));
      const entry = button(el("span", "in", blob(category), body), () => select(p), "plugin");
      entry.setAttribute("aria-pressed", p === picked);
      entry.title = p.id + " · " + p.summary;
      if (edges.length && p !== picked) {
        entry.classList.add("related");
        entry.dataset.rel = new Set(edges.map(e => e.direction)).size > 1 ? "互相用到" :
          edges[0].direction === "out" ? "它用到" : "用到它";
      }
      group.append(entry);
    }
    if (group.childElementCount) list.append(el("h2", "grp-title", title), group);
  }
  if (!list.childElementCount) list.append(el("p", "muted", "没有匹配的插件。"));
}
search.addEventListener("input", renderList);
related.addEventListener("click", () => { filtered = !filtered; renderList(); });

function draw() {
  const grid = $(".rmap-grid", detail);
  if (!grid || !grid.clientWidth) return;
  const box = grid.getBoundingClientRect(), center = $(".rmap-me", grid).getBoundingClientRect();
  const midY = center.top + center.height / 2 - box.top;
  const lines = $(".rmap-lines", grid);
  lines.replaceChildren();
  for (const node of grid.querySelectorAll(".rnode")) {
    const b = node.getBoundingClientRect(), y = b.top + b.height / 2 - box.top;
    const incoming = node.parentElement.dataset.side === "by";
    const x1 = (incoming ? b.right : center.right) - box.left, y1 = incoming ? y : midY;
    const x2 = (incoming ? center.left : b.left) - box.left - 4, y2 = incoming ? midY : y;
    const m = (x1 + x2) / 2, kind = node.dataset.kind;
    lines.append(svg("path", {class:"ln ln-" + kind, "marker-end":`url(#ah-${kind})`,
      d:`M${x1} ${y1} C${m} ${y1} ${m} ${y2} ${x2} ${y2}`}));
  }
}
function graph(p) {
  const summary = el("summary", "", span("▶","caret"), el("b","hand","和其他插件的关系"));
  const center = el("div", "rmap-me", blob(p.category, true), el("b","",p.name));
  const grid = el("div", "rmap-grid", svg("svg",{class:"rmap-lines","aria-hidden":"true"}));
  const fold = el("details", "rel-fold", summary, el("div","rmap",
    span("箭头从用的一方指向被用的一方。","small muted"), grid));
  const columns = {};
  for (const [direction, title] of [["out","它用到"], ["in","用到它的"]]) {
    const column = el("div","rmap-col", el("h3","",title));
    column.dataset.side = direction === "in" ? "by" : "uses";
    columns[direction] = column;
    const edges = p.relations.filter(x => x.direction === direction);
    const names = new Set();
    for (const r of edges) {
      const [kind, label] = kinds[r.kind];
      const other = items.find(x => x.id === r.id);
      const body = el("span", "", el("b","",r.name), span(label,"rk rk-" + kind),
        r.enabled === false && other ? span("已停用","stamp s-ink") : "", span(r.reason,"t"));
      const node = other ? button("", () => select(other), "rnode") : el("div","rnode");
      node.append(blob(other?.category || "behavior"), body);
      node.title = r.name + " · " + r.reason;
      node.dataset.kind = kind;
      column.append(node);
      names.add(r.id || r.name);
    }
    if (!edges.length) column.append(span("目前没有。","rmap-none"));
    summary.append(span((direction === "in" ? "· " : "") + title + " " + names.size + " 个","small muted"));
    for (const key of names) {
      const r = edges.find(x => (x.id || x.name) === key);
      summary.append(span(r.name,"mini " + kinds[r.kind][0]));
    }
  }
  grid.append(columns.in, center, columns.out);
  fold.open = expanded;
  fold.addEventListener("toggle", () => {
    if (fold.isConnected) { expanded = fold.open; draw(); }
  });
  observer.observe(grid);
  return fold;
}
async function changePlugin(p, op) {
  if (hasEdits()) await ask("还有未保存的配置", "继续会放弃这一页的修改。");
  const path = companionPath(context.cid) + "/plugins";
  const plan = await api(path + "/plan", {op, target:p.id});
  const lines = ["涉及插件　" + plan.steps.join("、")];
  if (op === "disable") {
    for (const [kind, warning] of [["required","停用后它们也会用不了"], ["proactive","它们会少一样可以让她用的能力"]]) {
      const names = p.relations.filter(e => e.direction === "in" && e.kind === kind).map(e => e.name);
      if (names.length) lines.push([...new Set(names)].join("、") + " · " + warning);
    }
  }
  for (const [id, requests] of Object.entries(plan.permission_requests || {})) {
    for (const [key, why] of Object.entries(requests)) lines.push(id + " · " + (permissions[key] || key) + "　" + why);
  }
  const verb = {enable:"启用", disable:"停用", approve:"确认权限"}[op];
  await ask(verb + " · " + p.name, lines.join("\n"));
  const result = await api(path + "/apply", {plan_id:plan.plan_id, confirm:true});
  if (result.restart_required || op === "approve") await ask("已保存", "重启伴侣后生效。", "info");
  editor = undefined;
  await context.refresh();
}
function heading(p) {
  const title = el("div","title",blob(p.category, true),el("div","",
    span(`${categories[p.category]}插件 · ${p.version} · ${p.source === "official" ? "官方" : "第三方"}`, "small muted"),
    el("h2","",span(p.name, "brush " + p.category)), span(p.id, "mono muted")));
  const enabled = toggle("启用", p.enabled, input => {
    input.checked = p.enabled;
    run(() => changePlugin(p, p.enabled ? "disable" : "enable"), input);
  });
  const running = ["running","degraded"].includes(context.row.state);
  $("input", enabled).disabled = !running;
  const header = el("div","", el("div","spread",title,enabled), el("p","",p.summary));
  if (!running) header.append(el("p","note","启动伴侣后可以启停插件、确认权限。"));
  if (pending(p).length) {
    const approve = button("确认权限", () => changePlugin(p, "approve"), "btn primary");
    approve.disabled = !running;
    header.append(el("div","note", el("b","","有新的权限申请，确认后才能使用。"), approve));
  }
  const perms = el("div","perm-row");
  for (const {name, status} of p.permissions) {
    const [prefix, color] = {granted:["✓ ","leaf"],pending:["待确认 · ","rose"],disabled:["未授予 · ","ink"],restart:["重启后生效 · ","ochre"]}[status];
    perms.append(span(prefix + (permissions[name] || name), "stamp s-" + color));
  }
  if (!p.permissions.length) perms.append(span("不需要任何权限","small muted"));
  header.append(el("div","small muted","权限"),perms);
  const gifts = [...p.tools.map(t => t.name + " · " + t.scope), ...p.services.map(s => "服务 · " + s)];
  if (gifts.length) header.append(el("div","gives",icon("gift"),el("div","",...gifts.map(t => el("div","",t)))));
  return header;
}
async function panels(p, root, cid) {
  if (!p.enabled) return;
  for (const panel of await loadPanels({cid, row:context.row}, "plugin", p.id)) {
    if (root.isConnected) root.append(el("h3", "", panel.title), simplePanel(panel));
  }
}
async function select(p, outcome, focus = true, pointer) {
  if (hasEdits() && !outcome) await ask("还有未保存的配置", "继续会放弃这一页的修改。");
  const version = ++serial;
  picked = p;
  if (p.page) filtered = false;
  editor = undefined;
  observer.disconnect();
  renderList();
  detail.setAttribute("aria-label", p.page ? p.name : "插件详情");
  detail.replaceChildren(span("正在读取配置…","muted"));
  const cid = context.cid;
  const root = companionPath(cid);
  const path = p.page === "models" ? "/models" : p.page === "replies" ? "/replies/notices" :
    "/config/plugins/" + encodeURIComponent(p.id);
  const data = await api(root + path);
  if (version !== serial) return;
  const reload = result => {
    if (version !== serial) return;
    editor = undefined;
    return select(p, result, false);
  };
  if (p.page) {
    editor = settingsEditor(context, p.page, data, reload, outcome, items);
    detail.replaceChildren(el("div", "title", blob(p.category, true), el("h2", "", p.name)),
      editor.container, editor.bar);
  } else {
    editor = configEditor(context, p, data, reload, outcome);
    const extra = el("div", "panels");
    detail.replaceChildren(heading(p), extra, editor.container, graph(p), editor.bar);
    await panels(p, extra, cid);
    if (version !== serial) return;
  }
  if (focus) {
    detail.focus({preventScroll:true});
    detail.scrollIntoView({block:"start"});
  }
  if (outcome) editor.bar.scrollIntoView({block:"nearest"});
  if (pointer && version === serial) editor.reveal(pointer);
}
export async function plugins(ctx, target) {
  context = ctx;
  if (hasEdits() && !target) return;
  if (target) { search.value = ""; filtered = false; }
  const list = await api(companionPath(ctx.cid) + "/plugins?detail=1");
  if (!ctx.valid()) return;
  items = list.map(p => Object.hasOwn(categories, p.category) ? p : {...p, category:"other"});
  const selected = (!target && picked?.page && picked) ||
    items.find(x => x.id === (target?.id || picked?.id)) || items[0] || settingPages[0];
  await select(selected, null, !!target, target && selected.id === target.id ? target.pointer : undefined);
}
