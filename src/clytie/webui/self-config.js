import {$, button, el, span, stamp} from "./common.js";

export function changedBy(entry) {
  if (entry.actor !== "companion") return span("你改的");
  const label = span(entry.requested_by === "owner" ? "你让她改的" : "她改的", "stamp s-leaf");
  if (entry.reason) label.title = entry.reason;
  return label;
}

function limitsNote(limits) {
  return el("p", "habit-limits small muted",
    `她自己起意每天 ${limits.own_idea_per_day} 次，你让她改每天 ${limits.owner_asked_per_day} 次。`,
    `她自己改同一项要间隔 ${limits.cooldown_days} 天，你定的值 ${limits.owner_lock_days} 天内她不会自己改。`);
}

function rangeText(range) {
  if (range.values) return range.values.join("、");
  const low = range.min ?? range.earliest, high = range.max ?? range.latest;
  if (low != null && high != null) return low + "–" + high;
  if (low != null) return "不低于 " + low;
  if (high != null) return "不高于 " + high;
  return "";
}
export function ruleText(rule, item) {
  if (!rule) return "未开放";
  const range = rangeText({...item?.range, ...rule});
  const text = item?.kind === "enum" ? `她可以选择 ${range}` :
    range ? `她可以在 ${range} 之间调整` : "她可以自己调整";
  return text + (rule.ask_first ? " · 她会先问你" : "");
}

function check(text, cls, checked) {
  const field = el("input", cls);
  field.type = "checkbox";
  field.checked = checked;
  return el("label", "habit-check", field, text);
}

// Eligibility comes from the API. Each form leaf and its table row share one editor.
export function adjustmentCard() {
  const count = span("", "small muted");
  const caret = span("▶", "caret");
  caret.setAttribute("aria-hidden", "true");
  const summary = el("summary", "", caret, el("b", "hand", "让她自己调整"), count);
  const intro = el("p", "self-intro",
    "勾上的项，她可以在范围内自己改，改完会告诉你。勾了“先问我”的，她会先在私聊里问你。每天次数和间隔在总览的“她能自己调整”里查看。");
  const body = el("tbody");
  const headings = ["项目", "现在", "让她调", "范围", "先问我"].map(t => el("th", "", t));
  const table = el("table", "self-tbl", el("thead", "", el("tr", "", ...headings)), body);
  const fold = el("details", "rel-fold self-fold", summary, intro, el("div", "self-wrap", table));
  const rows = new Map();
  let timer;
  function reveal(pointer) {
    const row = rows.get(pointer);
    if (!row) return;
    fold.open = true;
    clearTimeout(timer);
    body.querySelector(".flash")?.classList.remove("flash");
    row.classList.add("flash");
    row.querySelector(".adjust-enable").focus({preventScroll:true});
    row.scrollIntoView({block:"center", inline:"nearest"});
    timer = setTimeout(() => row.classList.remove("flash"), 1600);
  }
  function recount() {
    const n = body.querySelectorAll(".adjust-enable:checked").length;
    count.textContent = `· 可以开放 ${rows.size} 项 · 已开放 ${n} 项`;
  }
  function add(pointer, item, heading, prefix, unit, value, change) {
    const badge = span("");
    const tag = button(badge, () => reveal(pointer), "she");
    tag.title = "在下面的「让她自己调整」里设置";
    heading.append(tag);
    const current = el("td", "cv");
    function setValue(next) {
      if (next == null || Number.isNaN(next)) current.textContent = "—";
      else if (typeof next === "boolean") current.textContent = next ? "开" : "关";
      else {
        const text = Array.isArray(next) ? next.join("、") : showValue(next);
        current.textContent = text + (unit ? " " + unit : "");
      }
    }
    setValue(value);
    function mark(rule) {
      tag.hidden = !rule;
      if (rule) {
        const num = ["integer", "number"].includes(item.kind);
        const range = num ? " " + rangeText({...item.range, ...rule}) : "";
        badge.textContent = prefix + "她可调" + range + (rule.ask_first ? " · 先问" : "");
      }
      recount();
    }
    const row = adjustment(item, current, unit, (rule, same, message) => {
      mark(rule);
      change(rule, same, message);
    });
    rows.set(pointer, row);
    body.append(row);
    mark(item.allow);
    return {setValue, row, label:item.label};
  }
  return {fold, add, reveal, get size() { return rows.size; }};
}

function adjustment(item, current, unit, change) {
  const {kind, label, range, allow} = item;
  const initial = {...range, ...allow};
  const enable = check("", "adjust-enable", !!allow);
  const ask = check("", "adjust-ask", !!allow?.ask_first);
  enable.firstChild.setAttribute("aria-label", "让她自己调整：" + label);
  ask.firstChild.setAttribute("aria-label", "改之前先问我：" + label);
  const options = el("div", "adjust-options");
  const error = el("div", "err");
  error.setAttribute("aria-live", "polite");
  const row = el("tr", allow ? "on" : "", el("td", "nm", label), current,
    el("td", "", enable), el("td", "", options, error), el("td", "", ask));
  options.hidden = ask.hidden = !allow;
  row.setAttribute("aria-label", label + "的调整权限");
  const time = kind === "time";
  const keys = time ? ["earliest", "latest"] : ["min", "max"];
  const fields = [];
  if (kind === "enum") {
    for (const value of range.values) {
      const option = check(value, "adjust-choice", initial.values.includes(value));
      fields.push(option.firstChild);
      options.append(option);
    }
  } else if (kind !== "boolean") {
    for (const [i, key] of keys.entries()) {
      const title = (time ? ["最早", "最晚"] : ["最小", "最大"])[i];
      const field = el("input", "field");
      field.type = time ? "time" : "number";
      field.setAttribute("aria-label", label + title);
      field.value = initial[key];
      field.min = range[keys[0]];
      field.max = range[keys[1]];
      if (!time) field.step = "any";
      field.required = true;
      fields.push(field);
      if (i) options.append("–");
      options.append(field);
    }
    if (unit) options.append(unit);
  }
  enable.firstChild.addEventListener("input", () => {
    if (!enable.firstChild.checked) return;
    ask.firstChild.checked = false;
    for (const [i, field] of fields.entries()) {
      if (kind === "enum") field.checked = true;
      else field.value = range[keys[i]];
    }
  });
  row.addEventListener("input", () => {
    const enabled = enable.firstChild.checked;
    options.hidden = ask.hidden = !enabled;
    row.classList.toggle("on", enabled);
    const rule = {};
    let message = "";
    if (kind === "enum") {
      rule.values = range.values.filter((_, i) => fields[i].checked);
      if (!rule.values.length) message = "至少选一项。";
    } else if (fields.length) {
      fields.forEach((field, i) => {
        if (!field.validity.valid) message = "请填写允许范围内的" + (time ? "时刻。" : "数值。");
        if (field.value) rule[keys[i]] = time ? field.value : field.valueAsNumber;
      });
      if (rule[keys[0]] > rule[keys[1]]) message = time ? "最早不能晚于最晚。" : "最小值不能大于最大值。";
    }
    if (ask.firstChild.checked) rule.ask_first = true;
    const next = enabled ? rule : null;
    const same = !next || !allow ? next === allow :
      !!next.ask_first === !!allow.ask_first && keys.every(k => next[k] === initial[k]) &&
      (!next.values || next.values.length === initial.values.length && next.values.every(v => initial.values.includes(v)));
    change(next, same, enabled ? message : "");
  });
  return row;
}

const dialog = $("#habits"), body = $("#habits-body");
$("#habits-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => { if (!dialog.open) body.replaceChildren(); });
const showValue = v => v == null ? "未设置" : typeof v === "string" ? v : JSON.stringify(v);

export function habitsLink({cid, status}, data, showPlugin) {
  const count = data?.items.length;
  const label = !data ? "暂时无法读取习惯" : count ? `她能自己调整 ${count} 项` : "还没有让她自己调整的习惯";
  const link = button(label, () => {
    body.replaceChildren();
    const groups = new Map();
    for (const item of data.items) {
      if (!groups.has(item.plugin)) {
        const group = el("section", "", el("h3", "hand", item.plugin_name));
        groups.set(item.plugin, group);
        body.append(group);
      }
      const go = button("去设置", () => {
        dialog.close();
        return showPlugin(cid, item.plugin, item.path);
      }, "link");
      const title = el("b", "", item.label);
      title.title = item.path;
      const info = el("div", "grow", title);
      if (Object.hasOwn(item, "value")) {
        info.append(span((item.status_note ? "　配置值 " : "　当前值 ") + showValue(item.value)));
      }
      if (item.status_note) info.append(el("div", "small habit-status", item.status_note));
      const range = rangeText(item.range);
      info.append(el("div", "small muted", [range, item.ask_first ? "她会先问你" : "不用先问"].filter(Boolean).join(" · ")));
      groups.get(item.plugin).append(el("div", "spread", info, go));
    }
    if (!count) body.append(el("p", "muted", label));
    const recent = el("section", "", el("h3", "hand", "她最近的修改"));
    for (const row of data.recent) {
      const who = row.requested_by === "owner" ? "你让她改的" : "她自己的想法";
      const title = span(row.label);
      title.title = row.plugin + " · " + row.path;
      recent.append(el("div", "spread small", span(stamp(row.at, status.timezone), "muted"),
        el("span", "grow", title, "　", showValue(row.before), " → ", showValue(row.after)), span(who, "muted")));
    }
    if (!data.recent.length) recent.append(span("还没有修改。", "small muted"));
    body.append(recent, limitsNote(data.limits));
    dialog.showModal();
  }, "link");
  link.id = "habits-link";
  link.disabled = !data;
  link.setAttribute("aria-haspopup", "dialog");
  $("#habits-link").replaceWith(link);
}
