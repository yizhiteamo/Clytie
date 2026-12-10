import {api, ask, button, companionPath, el, span, stamp, toggle} from "./common.js";
import {adjustmentCard, changedBy, ruleText} from "./self-config.js";

const origins = {default:"清单默认", instance:"实例配置", companion:"伴侣配置", bound:"账号配置"};
const reasons = {
  bound_config:"作为模型或平台使用，配置请在文件中修改。",
  not_enabled:"这位伴侣没有启用此插件。",
  complex_field:"这一项较复杂，请在配置文件中修改。",
  readonly:"这项配置只读，请在文件中修改。",
};
export const effects = {restart_required:"重启后生效", hot:"立即加载", restart:"重启后生效", stopped:"下次启动时生效"};
export const outcomes = {
  applied:"已保存并生效 · 旧配置已留副本", saved:"已保存，下次启动时生效",
  restart_required:"已保存，重启伴侣后生效", saved_not_applied:"已保存，但加载失败，仍在使用旧配置。",
};
const escapeKey = key => key.replaceAll("~", "~0").replaceAll("/", "~1");
export const display = value => value === undefined ? "未设置" : JSON.stringify(value);
export const origin = layer => origins[layer] || "未设置";

function input(type, label, value, change) {
  const field = el("input", "field");
  field.type = type;
  field.setAttribute("aria-label", label);
  field.value = value ?? "";
  field.addEventListener("input", () => change(field));
  return field;
}
function numeric(schema, label, value, change) {
  const {minimum, maximum, type} = schema;
  const widget = schema["x-ui"]?.widget;
  const dots = widget === "week-dots" && minimum === 0 && maximum === 7;
  const slider = dots || widget === "slider";
  const output = el("output");
  const week = el("div", "week");
  function update(number) {
    output.textContent = Number.isFinite(number) ? number : "—";
    if (dots) week.replaceChildren(...Array.from({length:7}, (_, i) => el("i", i < number ? "on" : "")));
  }
  const field = input(slider ? "range" : "number", label, value, target => {
    update(target.valueAsNumber);
    change(target.valueAsNumber);
  });
  field.min = minimum;
  field.max = maximum;
  field.step = schema.multipleOf || (type === "integer" ? 1 : "any");
  field.value = value ?? "";
  update(value);
  if (slider) return el("div", "slider", field, output, week);
  const move = direction => {
    const n = Number.isFinite(field.valueAsNumber) ? field.valueAsNumber : minimum;
    const next = n + direction * (schema.multipleOf || 1);
    field.value = Math.max(minimum, Math.min(maximum, Number(next.toPrecision(14))));
    change(field.valueAsNumber);
  };
  const minus = button("−", () => move(-1)), plus = button("＋", () => move(1));
  minus.setAttribute("aria-label", "减少" + label);
  plus.setAttribute("aria-label", "增加" + label);
  return el("div", "stepper", minus, field, plus);
}
function arrayInput(schema, label, value, change) {
  const items = [...(value ?? [])];
  if (schema["x-ui"]?.widget === "time-range") {
    return el("div", "time-range", ...["开始","结束"].map((name, i) =>
      input("time", label + name, items[i], field => {
        items[i] = field.value;
        change([...items]);
      })));
  }
  const tags = el("div", "actions");
  const field = input("text", label, "", () => {});
  function draw() {
    tags.replaceChildren(...items.map((item, i) => {
      const remove = button(item + " ×", () => {
        items.splice(i, 1);
        draw();
        change([...items]);
        field.focus();
      }, "chip-btn");
      remove.setAttribute("aria-label", "删除 " + item);
      return remove;
    }));
  }
  function add() {
    if (!field.value) return;
    items.push(field.value);
    field.value = "";
    draw();
    change([...items]);
    field.focus();
  }
  field.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); add(); }
  });
  draw();
  return el("div", "tag-editor", tags, el("div", "actions", field, button("添加", add)));
}
function widget(schema, label, value, change, adjustable) {
  if (schema.type === "boolean") {
    const control = toggle(label, value, field => change(field.checked));
    control.lastChild.className = "sr";
    return control;
  }
  if (["integer", "number"].includes(schema.type)) return numeric(schema, label, value, change);
  if (adjustable?.kind === "array") {
    const items = Array.from({length:schema.minItems}, (_, i) => value?.[i]);
    return el("div", "habit-pair", ...items.map((v, i) => {
      const field = input("number", label + `第 ${i + 1} 项`, v, target => {
        items[i] = target.valueAsNumber;
        change([...items]);
      });
      const {minimum, maximum, type, multipleOf} = schema.items;
      if (minimum != null) field.min = minimum;
      if (maximum != null) field.max = maximum;
      field.step = multipleOf || (type === "integer" ? 1 : "any");
      return field;
    }));
  }
  if (schema.type === "array") return arrayInput(schema, label, value, change);
  if (schema.enum) {
    const select = el("select", "field");
    select.setAttribute("aria-label", label);
    for (const item of schema.enum) select.append(new Option(item, item));
    if (value === undefined) select.selectedIndex = -1;
    else select.value = value;
    select.addEventListener("change", () => change(select.value));
    return select;
  }
  const kind = schema["x-ui"]?.widget;
  if (kind === "textarea") {
    const area = el("textarea", "field");
    area.setAttribute("aria-label", label);
    area.value = value ?? "";
    area.addEventListener("input", () => change(area.value));
    return area;
  }
  return input(kind === "time" ? "time" : "text", label, value, field => change(field.value));
}
function problem(schema, required, value) {
  if (value == null || value === "") {
    return required || schema.minLength > 0 || typeof value === "number" ? "请填写这一项。" : "";
  }
  if (schema.enum && !schema.enum.includes(value)) return "请从列表中选择。";
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value < schema.minimum || value > schema.maximum)
      return `请输入 ${schema.minimum} 到 ${schema.maximum} 之间的数。`;
    if (schema.type === "integer" && !Number.isInteger(value)) return "请输入整数。";
  }
  if (typeof value === "string") {
    if ([...value].length < schema.minLength || [...value].length > schema.maxLength) return "请检查文字长度。";
  }
  if (Array.isArray(value)) {
    if (["integer", "number"].includes(schema.items?.type)) {
      for (const item of value) {
        const error = problem(schema.items, true, item);
        if (error) return error;
      }
    }
    if (value.length < schema.minItems || value.length > schema.maxItems) return "请检查项目数量。";
    if (schema.uniqueItems && new Set(value).size !== value.length) return "请移除重复项目。";
    if (schema["x-ui"]?.widget === "time-range" && (!value[0] || !value[1])) return "请填写开始和结束时间。";
    if (schema.items?.enum && value.some(item => !schema.items.enum.includes(item))) return "有项目不在可选范围内。";
  }
  return "";
}

export function configEditor(context, plugin, data, reload, outcome) {
  const {cid, command, status} = context;
  const root = companionPath(cid) + "/config";
  const path = root + "/plugins/" + encodeURIComponent(plugin.id);
  const container = el("section", "config");
  const edits = new Map(), errors = new Map(), nodes = new Map();
  const permissions = new Map();
  const card = adjustmentCard();
  const prefix = "self_config.allow." + plugin.id + ".";
  const bar = el("div", "savebar");
  const feedback = el("p", "err");
  feedback.setAttribute("role", "alert");
  const dirty = () => edits.size + permissions.size !== 0;
  let pending = false;
  function update() {
    const invalid = [...errors.values()].some(Boolean);
    for (const [pointer, {field, error, adjustment}] of nodes) {
      if (adjustment) {
        const {row} = adjustment;
        const message = errors.get(prefix + pointer);
        row.classList.toggle("changed", permissions.has(pointer));
        row.classList.toggle("bad", !!message);
        row.querySelector(".err").textContent = message || "";
      }
      field.classList.toggle("dirty", edits.has(pointer));
      field.classList.toggle("bad", !!errors.get(pointer));
      error.textContent = errors.get(pointer) || "";
    }
    bar.classList.toggle("clean", !dirty());
    const description = dirty() ? `有 ${edits.size + permissions.size} 项修改还没保存` :
      outcomes[outcome] || (data.reason ? "当前配置只读" : "当前配置已生效");
    bar.replaceChildren(span(description, "hand"));
    if (dirty()) {
      const save = button("校验并保存", () => submit(edits, permissions), "btn primary");
      save.disabled = invalid || pending;
      bar.append(el("div", "actions", button("恢复成保存的值", () => reload()), save));
    } else if (["restart_required", "saved_not_applied"].includes(outcome)) {
      bar.append(button("重启伴侣", () => command(cid, "restart")));
    }
  }
  function clearServerErrors() {
    feedback.textContent = "";
    errors.clear();
    for (const [key, field] of nodes) {
      if (field.local) errors.set(key, field.local);
      if (field.rangeError) errors.set(prefix + key, field.rangeError);
    }
  }
  function renderField(key, schema, parent, required, values, defaults, instance, binding, groupInfo) {
    const pointer = parent + "/" + escapeKey(key);
    const meta = data.fields[pointer];
    const adjustable = data.adjustable?.[pointer];
    const ui = schema["x-ui"] || {};
    const label = ui.label || schema.title || key;
    const value = values?.[key];
    if (ui.hidden) return null;
    if (schema.type === "object" && schema.properties && (binding || !meta?.reason) &&
        !["oneOf","anyOf","allOf","patternProperties"].some(k => k in schema)) {
      return group(label, Object.keys(schema.properties), schema, pointer, value, defaults?.[key], instance?.[key], binding, [...groupInfo.names, label]);
    }
    const field = el("div", "fld");
    const error = el("div", "err");
    error.setAttribute("aria-live", "polite");
    const layer = binding ? binding.sources[pointer] : meta?.source;
    const source = span(binding?.role === "model" && layer === "bound" ? "模型配置" : origin(layer), "small muted");
    const controls = el("div", "value");
    const bounds = adjustable?.kind === "array" ? schema.items : schema;
    const range = bounds.minimum != null && bounds.maximum != null ?
      ` · ${bounds.minimum}–${bounds.maximum}` : schema.enum ? " · " + schema.enum.join("、") : "";
    const head = el("div", "lab", label, ui.unit ? span(ui.unit,"small") : "");
    const hint = el("div", "hint", ui.help || schema.description || "");
    const info = {field, error, local:""};
    nodes.set(pointer, info);
    const change = next => {
      clearServerErrors();
      if (display(next) === display(value)) edits.delete(pointer);
      else edits.set(pointer, {value:next});
      source.textContent = edits.has(pointer) ? "伴侣配置" : origin(meta.source);
      if (info.reset) info.reset.hidden = false;
      info.local = problem(schema, required, next);
      errors.set(pointer, info.local);
      info.adjustment?.setValue(next);
      update();
    };
    const footer = el("div", "spread", source);
    if (!binding && meta?.editable && data.editable) {
      if (adjustable?.last_change?.actor === "companion") head.append(changedBy(adjustable.last_change));
      controls.append(widget(schema, label, value, change, adjustable));
      const reset = button("恢复默认", () => {
        clearServerErrors();
        const inherited = Object.hasOwn(instance || {}, key);
        const next = inherited ? instance[key] : defaults?.[key];
        edits.set(pointer, {reset:true});
        reset.hidden = true;
        source.textContent = inherited ? "实例配置" : next === undefined ? "未设置" : "清单默认";
        controls.replaceChildren(widget(schema, label, next, change, adjustable));
        info.local = required && next === undefined ? "这一项必填，没有可恢复的默认值。" : "";
        errors.set(pointer, info.local);
        info.adjustment?.setValue(next);
        update();
      }, "link");
      reset.setAttribute("aria-label", "恢复默认 " + label);
      if (meta.source === "companion") {
        info.reset = reset;
        footer.append(reset);
      }
    } else {
      controls.append(el("pre", "readonly", value === undefined ? "—" : JSON.stringify(value, null, 2)));
      if (!binding) hint.append(el("div", "", reasons[meta?.reason || data.reason] || reasons.complex_field));
    }
    field.append(head, controls, span(key + range + (required ? " · 必填" : ""), "key"), hint, error, footer);
    if (!binding && data.editable && meta?.editable && adjustable) {
      const item = {...adjustable, label:[...groupInfo.names, label].join(" · ")};
      const {shared} = groupInfo;
      info.adjustment = card.add(pointer, item, shared ? groupInfo.legend : head,
        shared ? label + "：" : "", ui.unit, value, (rule, same, message) => {
          if (same) permissions.delete(pointer);
          else permissions.set(pointer, rule);
          info.rangeError = message;
          clearServerErrors();
          update();
        });
    }
    return field;
  }
  function group(title, keys, schema, parent, values, defaults, instance, binding, names = []) {
    const legend = el("legend", "", title);
    const shared = names.length > 0 &&
      keys.filter(key => data.adjustable?.[parent + "/" + escapeKey(key)]).length > 1;
    const groupInfo = {names, legend, shared};
    const grid = el("div", "fs-grid");
    for (const key of keys) {
      const spec = schema.properties[key];
      const field = renderField(key, spec, parent, schema.required?.includes(key), values, defaults, instance, binding, groupInfo);
      if (field) grid.append(field);
    }
    return grid.childElementCount ? el("fieldset", "fs", legend, grid) : null;
  }
  async function submit(changes, ranges) {
    if (pending) return;
    if (changes !== edits && dirty()) {
      await ask("还有未保存的配置", "改回之前的配置会放弃这次修改。");
    }
    pending = true;
    container.inert = bar.inert = true;
    const request = {changes:Object.create(null), reset:[]};
    if (ranges.size) request.self_config = Object.fromEntries(ranges);
    for (const [key, item] of changes) {
      if (item.reset) request.reset.push(key);
      else request.changes[key] = item.value;
    }
    try {
      const plan = await api(path + "/plan", request);
      if (!container.isConnected) return;
      const summary = [], allowed = [];
      for (const c of plan.changes) {
        if (c.path.startsWith(prefix)) {
          const pointer = c.path.slice(prefix.length), item = data.adjustable?.[pointer];
          const after = c.after ? ruleText(c.after, item) : "取消开放";
          allowed.push(`${nodes.get(pointer)?.adjustment?.label || item?.label || pointer}（${pointer}）\n${ruleText(c.before, item)} → ${after}`);
        } else {
          summary.push(`${c.path}\n${display(c.before)}（${origin(c.before_source)}） → ${display(c.after)}（${origin(c.after_source)}）`);
        }
      }
      if (allowed.length) summary.push("她能调整的范围\n" + allowed.join("\n\n"));
      await ask("核对修改 · " + effects[plan.effect], summary.join("\n\n"));
      const applied = await api(root + "/apply", {plan_id:plan.plan_id});
      edits.clear();
      permissions.clear();
      await reload(applied.result);
    } catch (err) {
      if (err.name === "AbortError") return;
      const issues = err.result?.errors || [];
      const messages = [];
      for (const issue of issues) {
        const key = errorKey(issue.pointer);
        const reason = "请检查这项配置和相关字段（" + issue.code + "）";
        if (nodes.has(key) || (key.startsWith(prefix) && nodes.get(key.slice(prefix.length))?.adjustment)) errors.set(key, reason);
        else messages.push(key + " " + reason);
      }
      if (err.result?.path) {
        const {path, reason} = err.result;
        const rangeError = ranges.has(path) && (
          (err.code === "config_invalid" && issues.some(issue => errorKey(issue.pointer) === prefix + path)) ||
          (err.code === "config_not_editable" && !Object.hasOwn(err.result, "reason"))
        );
        errors.set(rangeError ? prefix + path : errorKey(path), reasons[reason] || err.message);
      }
      feedback.textContent = [err.message, ...messages].join(" ");
      const invalidRule = [...errors].find(([key, message]) => key.startsWith(prefix) && message);
      if (invalidRule) card.reveal(invalidRule[0].slice(prefix.length));
      else feedback.scrollIntoView({block:"nearest"});
    } finally {
      pending = false;
      container.inert = bar.inert = false;
      update();
    }
  }
  function errorKey(key) {
    if (key.startsWith(prefix)) return key;
    const base = "/self_config/allow/" + plugin.id + "/";
    if (key.startsWith(base)) {
      const path = key.slice(base.length);
      return prefix + (path.startsWith("/") ? path : path.split("/")[0].replaceAll("~1", "/").replaceAll("~0", "~"));
    }
    return key.replace("/plugins/" + plugin.id + "/config", "");
  }
  if (data.reason) container.append(el("p", "note", reasons[data.reason]));
  const schema = data.schema;
  const groups = schema["x-ui"]?.groups || [];
  for (const binding of data.bindings?.length ? data.bindings : [null]) {
    const remaining = new Set(Object.keys(schema.properties || {}));
    const parent = binding ? el("section", "binding") : container;
    if (binding) {
      const title = binding.role === "model" ? "模型配置" : `第 ${binding.index} 个账号`;
      parent.append(el("h3", "", title));
      if (binding.role === "channel" && binding.index === 1) {
        parent.append(el("p", "muted", "伴侣级功能使用这一份配置"));
      }
      container.append(parent);
    }
    for (const {title, keys} of [...groups, {title:groups.length ? "其他" : "配置", keys:remaining}]) {
      const selected = [...keys].filter(key => remaining.delete(key));
      const section = group(title, selected, schema, "", binding?.effective ?? data.effective,
        data.layers.default, data.layers.instance, binding);
      if (section) parent.append(section);
    }
  }
  if (!nodes.size) container.append(el("p", "muted", "这个插件没有可显示的配置项。"));
  if (card.size) container.append(card.fold);
  if (data.history.length) {
    const history = el("section", "history", el("h3", "", "最近的修改"));
    for (const entry of data.history) {
      const companion = entry.actor === "companion";
      const undo = button(companion ? "改回" : "改回这次之前", () => {
        const previous = new Map(), ranges = new Map();
        for (const c of entry.changes) {
          if (c.path.startsWith(prefix)) ranges.set(c.path.slice(prefix.length), c.before);
          else if (c.before_source === "companion" || (companion && c.before != null))
            previous.set(c.path, {value:c.before});
          else previous.set(c.path, {reset:true});
        }
        return submit(previous, ranges);
      }, "link");
      undo.disabled = !data.editable;
      const paths = entry.changes.map(c => c.path.startsWith(prefix) ?
        "调整范围 " + c.path.slice(prefix.length) : c.path);
      history.append(el("div", "spread", el("span", "small grow", stamp(entry.at, status.timezone),
        " · ", changedBy(entry), " · ", paths.join("、")), undo));
    }
    container.append(history);
  }
  container.append(feedback);
  update();
  return {container, bar, dirty, reveal:card.reveal};
}
