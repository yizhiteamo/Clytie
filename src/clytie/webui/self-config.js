import {$, button, el, span, stamp} from "./common.js";

export function changedBy(entry) {
  if (entry.actor !== "companion") return span("你改的");
  const label = span(entry.requested_by === "owner" ? "你让她改的" : "她改的", "stamp s-leaf");
  if (entry.reason) label.title = entry.reason;
  return label;
}

export function limitsNote(limits) {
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

// The API has already selected eligible leaves, including inherited annotations.
export function adjustment(item, change) {
  const {kind, label, range, allow} = item;
  const initial = {...range, ...allow};
  const enable = check("让她自己调整", "adjust-enable", !!allow);
  const ask = check("改之前先问我", "adjust-ask", !!allow?.ask_first);
  const options = el("div", "adjust-options");
  const summary = el("div", "small habit-summary", allow ? ruleText(allow, item) : "");
  const root = el("div", "adjustment", enable, options, summary);
  options.hidden = !allow;
  root.setAttribute("role", "group");
  root.setAttribute("aria-label", label + "的调整权限");
  const time = kind === "time";
  const keys = time ? ["earliest", "latest"] : ["min", "max"];
  const fields = [];
  if (kind === "enum") {
    const choices = el("div", "habit-choices");
    for (const value of range.values) {
      const option = check(value, "adjust-choice", initial.values.includes(value));
      fields.push(option.firstChild);
      choices.append(option);
    }
    options.append(choices);
  } else if (kind !== "boolean") {
    const pair = el("div", "habit-pair");
    for (const [i, key] of keys.entries()) {
      const title = (time ? ["最早", "最晚"] : ["最小", "最大"])[i];
      const field = el("input", "field");
      field.type = time ? "time" : "number";
      field.setAttribute("aria-label", label + title);
      field.value = initial[key] ?? "";
      if (range[keys[0]] != null) field.min = range[keys[0]];
      if (range[keys[1]] != null) field.max = range[keys[1]];
      if (!time) field.step = "any";
      field.required = range[key] != null;
      fields.push(field);
      pair.append(el("label", "small", title, field));
    }
    if (kind === "array") options.append(span("每一项都在这个范围内", "small muted"));
    options.append(pair);
  }
  options.append(ask);
  root.addEventListener("input", () => {
    options.hidden = !enable.firstChild.checked;
    const rule = {};
    let error = "";
    if (kind === "enum") {
      rule.values = range.values.filter((_, i) => fields[i].checked);
      if (!rule.values.length) error = "至少选一项。";
    } else if (fields.length) {
      fields.forEach((field, i) => {
        if (!field.validity.valid) error = "请填写允许范围内的" + (time ? "时刻。" : "数值。");
        if (field.value) rule[keys[i]] = time ? field.value : field.valueAsNumber;
      });
      if (rule[keys[0]] > rule[keys[1]]) error = time ? "最早不能晚于最晚。" : "最小值不能大于最大值。";
    }
    if (ask.firstChild.checked) rule.ask_first = true;
    const next = options.hidden ? null : rule;
    const same = !next || !allow ? next === allow :
      !!next.ask_first === !!allow.ask_first && keys.every(k => next[k] === initial[k]) &&
      (!next.values || next.values.length === initial.values.length && next.values.every(v => initial.values.includes(v)));
    summary.textContent = next && !error ? ruleText(next, item) : "";
    change(next, same, next ? error : "");
  });
  return root;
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
        return showPlugin(cid, item.plugin);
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
