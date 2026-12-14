import {api, ask, button, companionPath, el, run, span, stamp} from "./common.js";
import {display, effects, origin, outcomes} from "./config.js";

const reasons = {
  not_enabled:"请先到插件详情启用这个插件。",
  permission_pending:"请先到插件详情确认权限。",
  video_upload_undeclared:"插件没有声明上传视频的权限。",
  audio_upload_undeclared:"插件没有声明上传语音的权限。",
  readonly:"此字段只读。", complex_field:"请在配置文件中修改。",
};
function layer(key, core = false) {
  if (key === "bound") return "绑定配置";
  return core && key === "default" ? "本体默认" : origin(key);
}

function select(label, choices, value) {
  const control = el("select", "field");
  control.setAttribute("aria-label", label);
  for (const [key, text] of choices) control.add(new Option(text, key));
  control.value = value ?? "";
  return control;
}

function modelField(field, form, locked) {
  const {label, value, path} = field;
  const options = [...new Set([...(field.enum?.length ? field.enum : field.suggestions || []),
    ...(value == null ? [] : [value])])];
  const control = select(label, options.map(v => [v, v]), value);
  const manual = el("input", "field");
  manual.setAttribute("aria-label", label + "（手填）");
  manual.value = value ?? "";
  manual.hidden = true;
  if (!field.enum?.length) control.add(new Option("其他（手填）", ""));
  if (value == null) control.selectedIndex = -1;
  const disabled = locked || !field.editable;
  control.disabled = manual.disabled = disabled;
  const source = span(layer(field.source), "small muted");
  const restore = button("恢复默认", () => {
    form.reset(path);
    box.classList.add("dirty");
    control.selectedIndex = -1;
    manual.hidden = true;
    source.textContent = "待恢复默认";
    restore.hidden = true;
  }, "link");
  restore.setAttribute("aria-label", "恢复默认 " + label);
  restore.disabled = disabled || !field.resettable;
  const box = el("div", "fld", el("div", "lab", label), control, manual,
    el("div", "spread", source, restore));
  function update(next) {
    form.write(path, next, value);
    restore.hidden = false;
    box.classList.toggle("dirty", value !== next);
    source.textContent = next === value ? layer(field.source) : "待保存";
  }
  control.addEventListener("change", () => {
    manual.hidden = control.selectedIndex !== options.length;
    if (!manual.hidden) manual.focus();
    update(manual.hidden ? control.value : manual.value);
  });
  manual.addEventListener("input", () => update(manual.value));
  if (field.reason) box.append(span(reasons[field.reason] || field.reason, "small muted"));
  return box;
}

function fieldsGrid(fields, form, locked = false) {
  const grid = el("div", "fs-grid"), groups = new Map();
  for (const field of fields || []) {
    let group = grid;
    const indices = field.indices;
    if (indices?.length) {
      const key = indices.join("/");
      if (!groups.has(key)) {
        const title = indices.map(i => i === 0 ? "第 1 个（先用）" : "第 " + (i + 1) + " 个").join(" · ");
        const inner = el("div", "fs-grid");
        grid.append(el("fieldset", "fs", el("legend", "", title), inner));
        groups.set(key, inner);
      }
      group = groups.get(key);
    }
    group.append(modelField(field, form, locked));
  }
  return grid;
}

function models(data, form) {
  const chat = data.rows.find(row => row.kind === "chat");
  for (const row of data.rows) {
    const body = el("div", "model-settings-row");
    const section = el("fieldset", "fs", el("legend", "", row.purpose), body);
    form.container.append(section);
    const summary = el("p", "small muted", [row.plugin_id, effects[row.effect]].filter(Boolean).join(" · "));
    const fields = el("div");
    body.append(summary, fields);
    for (const warning of row.backend_warnings || []) body.append(el("p", "small", warning));
    for (const [i, item] of (row.fallbacks || []).entries()) {
      const values = item.fields.filter(f => f.value != null).map(f => f.label + " " + f.value);
      const state = {ok: "正常", cooling: "冷却到", disabled: "未启用"}[item.status];
      const line = ["后备：第 " + (i + 2) + " 个", item.plugin, ...values,
        state, item.until, item.reason, ...(item.warnings || [])].filter(Boolean).join(" · ");
      body.append(el("p", "small muted", line));
    }
    if (row.kind === "attention" || row.kind === "recollect") {
      const mode = select(row.purpose + "模型来源", [["follow", "跟随聊天模型"], ["separate", "单独选"]],
        row.follow_chat ? "follow" : "separate");
      body.insertBefore(mode, summary);
      function render() {
        const follow = mode.value === "follow";
        const binding = follow ? chat : row;
        const source = follow === row.follow_chat ? layer(row.source, true) : "待保存";
        summary.textContent = [binding.plugin_id, source, effects[row.effect]].filter(Boolean).join(" · ");
        fields.replaceChildren(fieldsGrid(binding.fields, form, follow));
      }
      mode.addEventListener("change", () => {
        form.clear(row.path);
        if (mode.value === "follow") form.write(row.path, null, row.follow_chat ? null : undefined);
        else if (row.follow_chat) form.write(row.path + "/plugin", data.chat_plugin, undefined);
        render();
      });
      render();
    } else if (row.kind === "transcriber" || row.kind === "video_reader") {
      const video = row.kind === "video_reader";
      const plugins = video ? data.video_readers : data.transcribers;
      const choices = [["", video ? "不看视频" : "不转写"], ...plugins.map(t => [t.id, t.name || t.id])];
      const picker = select(video ? "看视频插件" : "转写插件", choices, row.plugin_id);
      body.insertBefore(picker, summary);
      if (video) {
        const sources = (data.video_fetchers || []).filter(t => t.enabled || t.id === row.fetcher);
        const toggle = el("input");
        toggle.type = "checkbox";
        toggle.checked = !!row.fetcher;
        toggle.disabled = !sources.length;
        const source = select("看链接插件", sources.map(t => [t.id, t.name || t.id]), row.fetcher || sources[0]?.id);
        source.hidden = !toggle.checked;
        function setFetcher() {
          source.hidden = !toggle.checked;
          form.write("/video/fetcher", toggle.checked ? source.value : null, row.fetcher || null);
        }
        toggle.addEventListener("change", setFetcher);
        source.addEventListener("change", setFetcher);
        body.insertBefore(el("label", "", toggle, "看链接"), summary);
        body.insertBefore(source, summary);
        if (!sources.length) body.insertBefore(span("请先启用看链接的插件", "small muted"), summary);
        const label = el("label", "", "每天最多看几分钟");
        const minutes = el("input");
        minutes.type = "number";
        minutes.min = "0";
        minutes.value = row.daily_minutes;
        minutes.addEventListener("input", () => form.write("/video/daily_minutes", minutes.valueAsNumber, row.daily_minutes));
        label.append(minutes);
        body.insertBefore(label, summary);
      }
      function render() {
        const active = plugins.find(t => t.id === picker.value);
        summary.textContent = [layer(row.source, true), effects[row.effect],
          reasons[active?.reason] || active?.reason].filter(Boolean).join(" · ");
        fields.replaceChildren(fieldsGrid(active?.fields, form, !!active?.reason));
        if (active?.fields?.length) fields.prepend(el("p", "small muted", "插件配置 · " + effects[active.effect]));
      }
      picker.addEventListener("change", () => {
        for (const t of plugins) for (const f of t.fields) form.clear(f.path);
        form.write(row.path, picker.value || null, row.plugin_id);
        render();
      });
      render();
    } else {
      fields.append(fieldsGrid(row.fields, form));
    }
  }
}

const replyKinds = {network_wait:"断网时（会补回）", fallback:"其他失败时"};
function replies(context, data, form) {
  const source = select("回复提示来源", [["custom","我来写"], ["generated","按她的人设生成"]], data.source);
  const note = el("p", "small muted", "人设或聊天模型改过、或者你点重新生成时，会调用一次聊天模型。");
  note.hidden = source.value !== "generated";
  source.addEventListener("change", () => {
    form.write("/replies/source", source.value, data.source);
    note.hidden = source.value !== "generated";
  });
  form.container.append(el("fieldset", "fs", el("legend", "", "来源"), source,
    span(layer(data.sources.source, true), "small muted"), note));
  const grid = el("div", "fs-grid");
  form.container.append(el("fieldset", "fs", el("legend", "", "两句文字"), grid),
    el("p", "small muted", "每句最多 200 字，留空表示不发。"));
  for (const [kind, label] of Object.entries(replyKinds)) {
    const key = kind + "_private", path = "/replies/" + key;
    const field = el("textarea", "field"), counter = span("", "small muted");
    field.setAttribute("aria-label", label);
    field.value = data[key];
    const originHint = span(layer(data.sources[key], true), "small muted");
    const count = () => {
      const length = [...field.value].length;
      counter.textContent = length + " / 200";
      field.setCustomValidity(length > 200 ? "每句最多 200 字。" : "");
    };
    count();
    field.addEventListener("input", () => {
      count();
      form.write(path, field.value, data[key]);
    });
    const reset = button("恢复默认", () => {
      field.disabled = true;
      field.value = "";
      field.placeholder = "将在保存时恢复默认文字";
      originHint.textContent = "待恢复默认";
      counter.hidden = reset.hidden = true;
      form.reset(path);
    }, "link");
    reset.hidden = data.sources[key] !== "companion";
    reset.setAttribute("aria-label", "恢复默认 " + label);
    grid.append(el("div", "fld", el("div", "lab", label), field, counter,
      el("div", "spread", originHint, reset)));
  }
  const list = el("div");
  const generatePath = companionPath(context.cid) + "/replies/notices";
  const generate = el("button", "btn", "重新生成");
  generate.type = "button";
  let generating = false, running = false;
  generate.addEventListener("click", () => run(async () => {
    if (generating || !running) return;
    generating = true;
    setRunning(running);
    try {
      await ask("重新生成回复提示？", "会调用一次聊天模型。");
      if (!running || !form.container.isConnected) return;
      await api(generatePath + "/generate", {});
      const fresh = await api(generatePath);
      if (form.container.isConnected) candidates(fresh);
    } finally {
      generating = false;
      setRunning(running);
    }
  }));
  const unavailable = span("伴侣没有运行，启动后可以重新生成。", "small muted");
  const candidatesSection = el("section", "history", el("div", "spread",
    el("h3", "", "候选"), generate), unavailable, list);
  form.container.append(candidatesSection);
  function candidates(snapshot) {
    list.replaceChildren();
    if (snapshot.generated_at) list.append(el("p", "small muted",
      "生成时间　" + stamp(snapshot.generated_at, context.status.timezone)));
    if (snapshot.persona_changed || snapshot.model_changed) list.append(el("p", "note",
      "人设或聊天模型已改过，下次重启会重新生成。"));
    if (snapshot.last_result?.status === "failed") list.append(el("p", "err", "上次生成失败。"));
    for (const [kind, label] of Object.entries(replyKinds)) {
      list.append(el("h4", "", label));
      const texts = snapshot.candidates[kind] || [];
      if (!texts.length) list.append(span("暂无候选。", "small muted"));
      for (const text of texts) {
        const use = button("用这句", () => form.submit({
          changes:{["/replies/" + kind + "_private"]:text, "/replies/source":"custom"}, reset:[],
        }, "之后固定用你选的这句。"), "link");
        list.append(el("div", "spread", span(text, "grow"), use));
      }
    }
  }
  candidates(data);
  function setRunning(value) {
    running = value;
    generate.disabled = !running || generating;
    unavailable.hidden = running;
  }
  setRunning(["running","degraded"].includes(context.row.state));
  return setRunning;
}

export function settingsEditor(context, page, data, reload, outcome, plugins) {
  function targetLine(item, labels) {
    const name = item.target === "core" ? "本体" : item.id === "core" ? "插件 core" :
      plugins.find(plugin => plugin.id === item.id)?.name || item.id;
    return name + " · " + labels[item.result];
  }
  const root = companionPath(context.cid) + "/config";
  const container = el("section", "config");
  const feedback = el("p", "err");
  feedback.setAttribute("role", "alert");
  const edits = new Map(), resets = new Set();
  const bar = el("div", "savebar");
  const dirty = () => edits.size + resets.size > 0;
  let pending = false;
  function refresh() {
    bar.classList.toggle("clean", !dirty());
    const summary = outcome?.result === "saved_not_applied" ? "配置已保存，有插件加载失败。" :
      outcomes[outcome?.result] || "已保存的配置";
    const status = el("div", "", span(dirty() ? "有 " + (edits.size + resets.size) + " 项修改还没保存" :
      summary, "hand"));
    if (!dirty() && outcome) {
      for (const item of outcome.items) status.append(el("div", "small", targetLine(item, outcomes)));
    }
    bar.replaceChildren(status);
    if (dirty()) {
      const save = button("校验并保存", () => submit(), "btn primary");
      save.disabled = !!container.querySelector(":invalid");
      bar.append(el("div", "actions", button("恢复成保存的值", () => reload()), save));
    }
  }
  function write(path, next, previous) {
    resets.delete(path);
    if (next === previous) edits.delete(path);
    else edits.set(path, next);
    feedback.textContent = "";
    refresh();
  }
  function clear(path) {
    for (const collection of [edits, resets]) {
      for (const key of collection.keys()) if (key === path || key.startsWith(path + "/")) collection.delete(key);
    }
    refresh();
  }
  function reset(path) {
    edits.delete(path);
    resets.add(path);
    feedback.textContent = "";
    refresh();
  }
  async function submit(candidate, note) {
    if (pending) return;
    if (candidate && dirty()) await ask("还有未保存的配置", "采用候选会放弃这一页的修改。");
    pending = true;
    container.inert = bar.inert = true;
    try {
      const request = candidate || {changes:Object.fromEntries(edits), reset:[...resets]};
      const plan = await api(root + "/" + page + "/plan", request);
      if (!container.isConnected) return;
      const lines = plan.items.map(item => {
        const changes = item.changes.map(c => {
          const core = page === "replies" || c.path === "/audio/transcriber" || c.path.startsWith("/video/") || c.path.endsWith("/model/plugin");
          return c.path + "\n" + display(c.before) + "（" + layer(c.before_source, core) + "） → " +
            display(c.after) + "（" + layer(c.after_source, core) + "）";
        });
        return [targetLine(item, effects), ...changes].join("\n");
      });
      lines.push(...(plan.messages || []));
      if (note) lines.push(note);
      await ask("核对修改 · " + effects[plan.effect], lines.join("\n\n"));
      if (!container.isConnected) return;
      const result = await api(root + "/apply", {plan_id:plan.plan_id});
      await reload(result);
    } catch (err) {
      if (err.name === "AbortError") return;
      const problems = (err.result?.errors || []).map(f => f.pointer + "（" + f.code + "）");
      if (err.result?.path) problems.push(err.result.path);
      feedback.textContent = [err.message, reasons[err.result?.reason], ...problems].filter(Boolean).join("\n");
      feedback.scrollIntoView({block:"nearest"});
    } finally {
      pending = false;
      container.inert = bar.inert = false;
    }
  }
  const form = {container, write, reset, clear, submit};
  let setRunning;
  if (page === "models") models(data, form);
  else setRunning = replies(context, data, form);
  container.append(feedback);
  refresh();
  return {container, bar, dirty, setRunning};
}
