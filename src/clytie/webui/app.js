import {$, api, ask, button, companionPath, credentials, notice, run, stamp} from "./common.js";
import {overview, board} from "./overview.js";
import {plugins, resetPlugins, hasEdits, updatePluginStatus} from "./plugins.js";
import {loadPanels} from "./panels.js";
import {works, clearWorks} from "./works.js";
import {habitsLink} from "./self-config.js";

let active = false, generation = 0, selected, current, page, target;
const nav = [...document.querySelectorAll("nav a")];
const last = "clytie.companion";
function login() {
  active = false;
  generation++;
  if ($("dialog").open) $("dialog").close();
  $("#habits").close();
  $("#habits-link").hidden = true;
  $("#app").hidden = true;
  $("#login-root").hidden = false;
  $("#password").value = "";
  $("#password").focus();
  $("#login-error").textContent = "";
  resetPlugins();
  clearWorks();
  current = selected = target = undefined;
  notice();
}
document.addEventListener("signed-out", login);
$("#login-form").addEventListener("submit", async event => {
  event.preventDefault();
  const button = $("#login-form button");
  button.disabled = true;
  const phrase = $("#password").value;
  $("#password").value = "";
  try {
    await api("/auth/login", credentials(phrase));
    history.replaceState(null, "", "#overview");
    enter();
  } catch (err) {
    $("#login-error").textContent = err.message;
    $("#password").focus();
  } finally { button.disabled = false; }
});
$("#logout").addEventListener("click", () => run(async () => {
  await api("/auth/logout", {});
  history.replaceState(null, "", location.pathname);
  login();
}, $("#logout")));
$("#silence-btn").addEventListener("click", () => run(async () => {
  await api("/silence", {on: !current.silence.on});
  await refresh(true);
}, $("#silence-btn")));
function enter() {
  active = true;
  $("#login-root").hidden = true;
  $("#app").hidden = false;
  navigate();
}
function navigate() {
  if (!active) return;
  const link = nav.find(a => a.hash === location.hash) || nav[0];
  page = link.dataset.page;
  for (const a of nav) {
    if (a === link) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
    $("#page-" + a.dataset.page).hidden = a !== link;
  }
  window.scrollTo(0, 0);
  run(() => refresh());
}
function choose(cid) {
  if (selected && selected !== cid) {
    resetPlugins();
    clearWorks();
  }
  selected = cid;
  try { localStorage.setItem(last, cid); } catch { /* Storage may be unavailable. */ }
}
async function switchTo(cid) {
  if (cid !== selected && hasEdits()) {
    await ask("还有未保存的配置", "切换伴侣会放弃这次修改。");
  }
  choose(cid);
}
async function showPlugin(cid, id, pointer) {
  await switchTo(cid);
  target = {id, pointer};
  location.hash = "plugins";
}
async function command(cid, op, data = {}) {
  await api(companionPath(cid) + "/" + op, data);
  await refresh();
}

async function refresh(background = false) {
  const version = ++generation;
  const valid = () => version === generation && active;
  const [status, messages] = await Promise.all([api("/status"), api("/board")]);
  if (!valid()) return;
  current = status;
  const ids = Object.keys(status.companions);
  let saved;
  try { saved = localStorage.getItem(last); } catch { /* Use first companion. */ }
  choose(ids.includes(selected) ? selected : ids.includes(saved) ? saved : ids[0]);
  const {on, since} = status.silence;
  $("#silence-btn").textContent = on ? "解除静默" : "全部静默";
  $("#silence-banner").hidden = !on;
  $("#silence-since").textContent = since ? stamp(since, status.timezone) : "";
  board(messages.items, status.timezone, showPlugin, command, () => refresh(true));
  if (!selected) {
    notice("当前没有可选的伴侣。");
    $(".companion").hidden = true;
    return;
  }
  const row = status.companions[selected];
  const context = {cid: selected, row, status, valid, command, refresh};
  if (page === "overview") {
    const picker = $("#companions");
    picker.hidden = ids.length < 2;
    if (picker.dataset.selection !== selected || !background) {
      picker.dataset.selection = selected;
      picker.replaceChildren(...ids.map(id => {
        const b = button(status.companions[id].name || id, async () => {
          await switchTo(id);
          return refresh();
        }, "tab");
        b.setAttribute("aria-pressed", id === selected);
        return b;
      }));
    }
    const [data, schedules, habits] = await Promise.all([
      api(companionPath(selected) + "/overview"), loadPanels(context, "overview"),
      api(companionPath(selected) + "/self-config").catch(() => null),
    ]);
    if (valid()) {
      overview(context, data, schedules);
      habitsLink(context, habits, showPlugin);
    }
  } else if (page === "works") {
    await works(context, background);
  } else if (page === "plugins" && background) {
    updatePluginStatus(row);
  } else if (page === "plugins") {
    const requested = target;
    target = undefined;
    await plugins(context, requested);
  }
}

window.addEventListener("hashchange", navigate);
window.addEventListener("beforeunload", event => {
  if (active && hasEdits()) { event.preventDefault(); event.returnValue = ""; }
});
setInterval(() => {
  const waiting = page === "works" && !$("#page-works .empty").hidden;
  if (active && !document.hidden && !$("dialog[open]") && (waiting || !$(":focus-visible"))) {
    refresh(true).catch(err => notice(err.message));
  }
}, 30_000);
api("/auth/session").then(enter).catch(err => {
  login();
  if (err.code !== "unauthorized") $("#login-error").textContent = err.message;
});
