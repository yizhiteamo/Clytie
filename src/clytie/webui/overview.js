import {$, api, ask, button, el, formatDate, icon, run, span, stamp, toggle} from "./common.js";

const states = {
  running: "运行中", degraded: "部分异常", stopped: "已停止", blocked: "启动受阻",
  restart_stopped: "已暂停重启", starting: "启动中", stopping: "停止中",
  restarting: "重启中", migrating: "迁移中", offline: "离线", online: "在线",
  auth_invalid: "登录失效", connecting: "连接中", unknown: "未知",
  pending: "排队中", ok: "已完成", error: "失败", denied: "未获准",
  cancelled: "已取消", interrupted: "已中断",
};
function elapsed(seconds) {
  if (!Number.isFinite(seconds)) return "暂无记录";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return s + " 秒";
  if (s < 3600) return Math.floor(s / 60) + " 分 " + s % 60 + " 秒";
  if (s < 86_400) return Math.floor(s / 3600) + " 小时 " + Math.floor(s / 60) % 60 + " 分";
  return Math.floor(s / 86_400) + " 天 " + Math.floor(s / 3600) % 24 + " 小时";
}
export function board(items, zone, openPlugin, command, refresh) {
  const count = items.filter(x => x.level === "act").length;
  const badge = $(".nav-badge");
  badge.hidden = !count;
  badge.textContent = count;
  badge.setAttribute("aria-label", count + " 件要处理");
  const root = $("#board");
  root.replaceChildren(span(`${count} 件要你处理 · ${items.length - count} 条消息`, "small"));
  if (!items.length) root.append(el("p", "", "今天没有需要你处理的事"));
  for (const item of items) {
    const act = item.level === "act", action = item.action;
    let control;
    if (!act) control = button("知道了", async () => {
      await api("/board/dismiss", {id: item.id});
      await refresh();
    }, "btn quiet");
    else if (action.type === "plugin") control = button("去确认", () => openPlugin(item.companion, action.plugin), "btn primary");
    else if (action.type === "restart") control = button("重启伴侣", () => command(item.companion, "restart"));
    else control = button(item.kind === "model_outage" ? "查看状态" : "去看看",
      () => ask("在命令行查看", action.command, "info"));
    const head = el("div", "slip-head", icon(act ? "model" : "behavior"), act ? "要你处理" : "告诉你一声");
    root.append(el("article", act ? "slip act tilt-r" : "slip tilt-l",
      head, span(stamp(item.since, zone), "muted small"), el("p", "", item.text), control));
  }
}
function health(type, label, value, hint, color = "leaf") {
  return el("div", "health s-" + color, icon(type),
    el("div", "", el("div", "k", label), el("b", "", value), span(" " + hint, "small muted")));
}
function card({cid, row, status, command}, data) {
  const running = ["running", "degraded"].includes(row.state);
  $(".companion").hidden = false;
  $("#cid").textContent = cid;
  $("#name").textContent = row.name || cid;
  $("#profile").textContent = [
    data.persona ? "人设已就绪" : "人设未就绪",
    data.appearance ? "形象资料已导入" : "未导入形象资料",
  ].join(" · ");
  $("#state").replaceChildren(el("span", "stamp " + (row.state === "running" ? "s-leaf" : "s-rose"),
    span("", "dot"), states[row.state] || row.state, running ? " · " + elapsed(row.uptime) : ""));
  const info = $("#health");
  info.replaceChildren();
  for (const [id, state] of Object.entries(row.channels || {})) {
    const since = row.channel_online_since?.[id];
    const hint = since && state === "online" ? "已连 " + elapsed((Date.parse(status.now) - Date.parse(since)) / 1000) : "";
    info.append(health("platform", id, states[state] || state, hint, state === "online" ? "leaf" : "rose"));
  }
  const model = data.model;
  info.append(health("model", model?.plugin || "模型", model?.name || "未指定",
    data.last_reply_at ? "上次回话 " + stamp(data.last_reply_at, status.timezone) : ""));
  for (const [key, label, color] of [["chats", "在聊", "indigo"], ["tasks", "委托", "rose"]]) {
    const slot = row[key];
    info.append(health(key === "tasks" ? "ability" : "behavior", label,
      running && slot ? slot.running : "—", running && slot ? "排队 " + slot.queued : "", color));
  }
  const proactive = toggle("主动聊天", !row.proactive.paused, input => {
    const paused = !input.checked;
    input.checked = !input.checked;
    run(() => command(cid, "proactive", {paused}), input);
  });
  const controls = el("div", "actions");
  if (running) controls.append(button("安全停止", () => command(cid, "stop")));
  else controls.append(button("启动", () => command(cid, "start")));
  controls.append(button("重启", () => command(cid, "restart"), "btn primary"));
  $("#controls").replaceChildren(proactive, controls);
}

// Only computed numbers go into the timeline's stylesheet, never plugin text.
const positions = new CSSStyleSheet();
document.adoptedStyleSheets.push(positions);
function timeline(events, bands, now, zone) {
  const rules = [];
  function place(node, x, width) {
    const name = "tl-position-" + rules.length;
    node.classList.add(name);
    const size = width === undefined ? "" : "; width: " + width + "%";
    rules.push("." + name + " { left: " + x + "%" + size + " }");
  }
  const line = $(".tl");
  const time = at => at.length === 5 ? at : formatDate(at, zone);
  const hours = at => {
    const [h, m] = time(at).split(":").map(Number);
    return h + m / 60;
  };
  const ranges = bands.flatMap(b => b.start > b.end ?
    [{...b,end:"24:00"}, {...b,start:"00:00"}] : [b]);
  const start = Math.floor(Math.min(8, hours(now), ...events.map(e => hours(e.at)),
    ...ranges.map(b => hours(b.start))));
  const position = hour => (hour - start) / (24 - start) * 100;
  line.replaceChildren();
  for (const band of ranges) {
    const strip = el("div", "tl-band");
    strip.title = band.label;
    const x = position(hours(band.start));
    place(strip, x, position(hours(band.end)) - x);
    line.append(strip);
  }
  line.append(el("div", "tl-line"));
  for (let i = start; i <= 24; i++) {
    if (i !== start && (i % 4 || i - start < 2)) continue;
    const label = span(String(i).padStart(2, "0") + ":00", "tl-hour");
    place(label, position(i));
    line.append(label);
  }
  const marker = el("div", "now", span("现在 " + time(now)));
  place(marker, position(hours(now)));
  if (hours(now) >= 22) marker.classList.add("end");
  line.append(marker);
  // Cluster close events under a single keyboard target without losing individual times.
  const clusters = [];
  for (const event of [...events].sort((a, b) => hours(a.at) - hours(b.at))) {
    const x = position(hours(event.at)), last = clusters.at(-1);
    if (last && x - last.x < 8) last.items.push(event);
    else clusters.push({x, items: [event]});
  }
  clusters.forEach(({x, items}, i) => {
    const first = items[0];
    const labels = {planned:"计划中", skipped:"已跳过", done:"已完成"};
    const details = items.map(e => time(e.at) + "　" + e.label +
      (e.state ? " · " + labels[e.state] : "")).join("\n");
    const dot = button(span("", "ev-dot"), () => ask("今天的安排", details, "info"), "point");
    dot.setAttribute("aria-label", details);
    const caption = el("span", "ev-label", el("b", "", time(first.at)),
      items.length > 1 ? items.length + " 件事" : first.label);
    const event = el("div", "ev " + (i % 2 ? "down" : "up") + (first.kind === "feed" ? " feed" : ""), dot, caption);
    if (first.state === "planned") event.classList.add("todo");
    if (first.state === "skipped") event.classList.add("skipped");
    for (const state of new Set(items.slice(1).map(e => e.state || "done"))) {
      if (state !== (first.state || "done")) dot.append(span("", "ev-dot " + state));
    }
    place(event, x);
    if (x < 8 || x > 92) event.classList.add(x < 8 ? "start" : "end");
    line.append(event);
  });
  positions.replaceSync(rules.join("\n"));
}
function usage(quotas) {
  const root = $("#quotas");
  root.replaceChildren();
  if (!quotas?.length) root.append(span(quotas ? "没有设置每日上限。" : "启动后可查看用量。", "muted"));
  for (const {label, used, limit} of quotas || []) {
    if (limit == null) {
      root.append(el("div", "spread", span(label), el("b", "big", used)));
      continue;
    }
    const full = used >= limit;
    const gauge = el("progress");
    gauge.max = limit || 1;
    gauge.value = limit ? used : 1;
    gauge.setAttribute("aria-label", label);
    root.append(el("div", full ? "full" : "",
      el("div", "spread", span(label), el("div", "", el("b", "big", used), span(" / " + limit, "small muted"))),
      gauge, full ? span("今天用完了", "err") : ""));
  }
}
function tasks(records, zone) {
  const root = $("#tasks");
  root.replaceChildren();
  if (!records?.length) root.append(span(records ? "这两天还没有委托。" : "启动后可查看最近的委托。", "muted"));
  const scenes = {private:"私聊", group:"群", feed:"动态", proactive:"主动开口"};
  const people = {owner:"主人", member:"群友", self:"她自己"};
  for (const task of records || []) {
    const busy = task.status === "running";
    const badge = el("span", "stamp " + (busy ? "s-ochre" : task.status === "ok" ? "s-leaf" : "s-ink"),
      busy ? span("", "dot pulse") : "", states[task.status] || task.status);
    const row = button(el("span", "ic s-rose", icon("ability")),
      () => ask("委托编号 " + task.id, "运行 clytie task " + task.id + " 查看详情。", "info"), "task");
    row.append(el("span", "grow", span(task.label), el("small", "muted",
      [scenes[task.scene], people[task.requester], stamp(task.started_at, zone), elapsed(task.duration_seconds)].join(" · "))), badge);
    root.append(row);
  }
}
function summary(events) {
  if (!events) return "启动后可查看今天的记录。";
  const feeds = events.filter(e => e.kind === "feed").length;
  const tasks = events.filter(e => e.kind === "task").length;
  if (!feeds && !tasks) return "今天还没有发动态，也没有委托。";
  const first = feeds ? `发了 ${feeds} 条动态` : "还没有发动态";
  const second = tasks ? `完成了 ${tasks} 个委托` : "还没有完成委托";
  return `今天${first}，${second}。`;
}
export function overview(context, data, schedules) {
  const {status, row} = context;
  const {now, timezone: zone} = status;
  const local = new Date(now);
  const hour = Number(formatDate(now, zone).split(":")[0]);
  const period = hour < 6 ? "凌晨" : hour < 11 ? "早上" : hour < 14 ? "中午" : hour < 18 ? "下午" : "晚上";
  $("#date").textContent = local.toLocaleDateString("zh-CN", {month:"long", day:"numeric", weekday:"long", timeZone:zone}) + " · " + period;
  $("#greeting").textContent = period + "好，" + (row.state === "running" ? "今天也在好好运转" : "来看看今天的情况");
  const events = data.today_events;
  const items = schedules.flatMap(p => p.data?.items || []);
  const bands = schedules.flatMap(p => p.data?.bands || []);
  const quotas = schedules.flatMap(p => p.data?.quotas || []);
  const next = items.filter(e => e.state === "planned" && e.at >= formatDate(now, zone))
    .sort((a, b) => a.at.localeCompare(b.at))[0];
  $(".lead").textContent = summary(events) + (next ? `接下来：${next.at} ${next.label}。` : "");
  $("#uptime").textContent = elapsed(status.uptime);
  $("#backup").textContent = status.last_backup_at ? stamp(status.last_backup_at, zone) : "暂无记录";
  card(context, data);
  timeline([...(events || []), ...items], bands, now, zone);
  $("#schedule-notes").textContent = [
    ...bands.map(b => b.label + " " + b.start + "–" + b.end),
    ...schedules.filter(p => p.error).map(p => p.title + " · " + p.error),
  ].join("　");
  usage(quotas.length ? [...(data.usage || []), ...quotas] : data.usage);
  tasks(data.recent_tasks, zone);
}
