import {api, companionPath, el, span} from "./common.js";

const invalid = "这个面板暂时打不开";
export const running = row => ["running", "degraded"].includes(row.state);

export async function loadPanels({cid, row}, placement, plugin) {
  if (!running(row)) return [];
  const path = companionPath(cid);
  let list;
  try {
    list = await api(path + "/panels");
  } catch (err) {
    if (err.code === "companion_not_running") return [];
    return [{error:invalid, title:"面板"}];
  }
  const panels = list.filter(p => p.placement === placement && (!plugin || p.plugin_id === plugin));
  return Promise.all(panels.map(async p => {
    // Only use a GET route in this plugin's own namespace.
    if (!p.data_route.startsWith("/plugins/" + p.plugin_id + "/") ||
        !/^\/plugins\/[a-z][a-z0-9-]*\/[\w/-]+$/.test(p.data_route)) {
      return {...p, error:invalid};
    }
    try {
      return {...p, data:await api(path + p.data_route)};
    } catch (err) {
      return {...p, error:err.code === "plugin_unavailable" ? "暂时没有数据" : invalid};
    }
  }));
}

export function simplePanel({kind, data, error}) {
  if (error) return el("p", "muted", error);
  if (kind === "text") return el("p", "panel-text", data.text);
  if (kind === "kv") return el("div", "kv", ...data.items.map(row =>
    el("div", "spread", row.label, span(row.value))));
  const table = el("table");
  table.append(el("tr", "", ...data.columns.map(value => el("th", "", value))));
  for (const row of data.rows) table.append(el("tr", "", ...row.map(value => el("td", "", value))));
  return table;
}
