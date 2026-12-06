// API strings only enter text nodes or form values.
export const $ = (selector, root = document) => root.querySelector(selector);
export function el(tag, cls = "", ...children) {
  const element = document.createElement(tag);
  if (cls) element.className = cls;
  element.append(...children);
  return element;
}
export const span = (text, cls = "") => el("span", cls, text);
export function svg(tag, attributes) {
  const node = document.createElementNS($(".definitions").namespaceURI, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}
export function icon(name) {
  const node = svg("svg", {class: "ico", "aria-hidden": "true"});
  node.append(svg("use", {href: "#icon-" + name}));
  return node;
}
export function button(label, action, cls = "btn") {
  const b = el("button", cls, label);
  b.type = "button";
  b.addEventListener("click", () => run(action, b));
  return b;
}
export function toggle(label, checked, change) {
  const input = el("input");
  input.type = "checkbox";
  input.setAttribute("role", "switch");
  input.checked = checked;
  input.addEventListener("change", () => change(input));
  const track = el("span", "track", span("", "knob"));
  track.setAttribute("aria-hidden", "true");
  return el("label", "switch", input, track, el("b", "hand", label));
}
export function notice(text = "") {
  $("#notice").textContent = text;
  $("#notice").hidden = !text;
}
export async function run(action, control) {
  if (control?.disabled) return;
  const refocus = control?.matches(":focus-visible");
  if (control) control.disabled = true;
  notice();
  try {
    await action();
  } catch (err) {
    if (err.name !== "AbortError") notice(err.message);
  } finally {
    if (control?.isConnected) control.disabled = false;
    if (refocus && control.isConnected && document.activeElement === document.body) {
      control.focus({preventScroll:true});
    }
  }
}

const dialog = $("dialog");
export function ask(title, text, mode = "confirm") {
  if (dialog.open) throw new DOMException("", "AbortError");
  $("#dialog-title").textContent = title;
  $("#message").textContent = text;
  $("#cancel").hidden = mode === "info";
  const input = $("#answer input");
  input.parentElement.hidden = mode !== "password";
  input.required = mode === "password";
  dialog.returnValue = "";
  dialog.showModal();
  if (input.required) input.focus();
  return new Promise((resolve, reject) => {
    dialog.addEventListener("close", () => {
      const value = input.value;
      input.value = "";
      if (dialog.returnValue === "ok" || mode === "info") resolve(value);
      else reject(new DOMException("", "AbortError"));
    }, {once: true});
  });
}
$("#answer").addEventListener("submit", e => { e.preventDefault(); dialog.close("ok"); });
$("#cancel").addEventListener("click", () => dialog.close());

const errors = {
  login_locked: "连续输错，登录暂时锁定，请稍后再试。",
  invalid_password: "管理口令不正确，请重新输入。",
  unauthorized: "请重新登录。", csrf_rejected: "会话已改变，请刷新页面。",
  companion_busy: "伴侣正在启动或停止，请稍后再试。",
  companion_not_running: "请先启动这位伴侣。",
  plan_stale: "配置已改变，请重新加载并核对修改。",
  plan_expired: "计划已过期，请重新校验。",
  config_invalid: "配置未通过校验，请检查标出的字段。",
  config_invalid_after_write: "写入后校验失败，已还原旧配置。",
  config_not_writable: "无法保留原文件格式，请在配置文件中修改。",
  config_not_editable: "这项配置只读，请重新核对。",
  applied_not_saved: "已生效，但没有保存，下次启动会恢复原状。",
  operation_in_progress: "有操作正在进行，请稍后再试。",
};
export function credentials(password) { return {password}; }
let csrf;
export async function api(path, data) {
  const headers = {};
  if (data) {
    headers["Content-Type"] = "application/json";
    if (csrf) headers["X-Clytie-CSRF"] = csrf;
  }
  let payload;
  try {
    const response = await fetch("/api/v1" + path, {
      method: data ? "POST" : "GET", headers, body: JSON.stringify(data),
      credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store",
    });
    payload = await response.json();
  } catch {
    throw new Error(data ? "请求结果未知，请先刷新核对状态。" : "无法连接本机管理接口，请检查守护进程。");
  }
  const {ok, result, error} = payload;
  if (ok) {
    if (path === "/auth/session" || path === "/auth/login") csrf = result.csrf;
    if (path === "/auth/logout") csrf = undefined;
    return result;
  }
  const code = error.code;
  if (code === "unauthorized") {
    csrf = undefined;
    document.dispatchEvent(new Event("signed-out"));
  }
  if (code === "confirmation_required" && data && !data.confirm) {
    await ask("请确认这次操作", result.description);
    return api(path, {...data, confirm: true});
  }
  if (code === "reauth_required" && path !== "/auth/reauth") {
    const phrase = await ask("请重新输入管理口令", "确认身份后继续这次操作。", "password");
    await api("/auth/reauth", credentials(phrase));
    return api(path, data);
  }
  throw Object.assign(new Error(errors[code] || "操作未完成（" + code + "）"), {code, result});
}

export function formatDate(value, timezone, options = {}) {
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: timezone, hourCycle: "h23", hour: "2-digit", minute: "2-digit", ...options,
  }).format(new Date(value));
}
export const stamp = (value, zone) => formatDate(value, zone, {month:"numeric", day:"numeric"});
export const companionPath = id => "/companions/" + encodeURIComponent(id);
