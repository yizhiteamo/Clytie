import {$, api, companionPath, el, formatDate, span, stamp} from "./common.js";
import {loadPanels, running, simplePanel} from "./panels.js";

const tabs = $("#page-works [role=tablist]"), content = $("#works-content");
const empty = $("#page-works .empty"), original = $("p", empty).textContent;
const viewer = $("#viewer"), pages = $(".viewer-pages");
const stopped = "她现在没有运行，启动后可以查看作品";
const badge = (text, color = "ink") => span(text, "stamp s-" + color);
const sheet = (index, name, ...nodes) =>
  el("article", "sheet " + (index % 2 ? "tilt-r " : "tilt-l ") + name, ...nodes);
const tape = index => index % 3 === 1 ? "" : span("", "tape " + (index % 3 ? "r" : "l"));
let selected;

function picture(cid, asset, alt, size = "thumb") {
  const frame = span("", "wash art");
  if (!asset) {
    frame.append(span("图片暂缺"));
    return frame;
  }
  const img = el("img");
  img.alt = alt;
  img.loading = size === "thumb" ? "lazy" : "eager";
  img.addEventListener("error", () => frame.replaceChildren(span("图片暂缺")), {once:true});
  img.src = "/api/v1" + companionPath(cid) + "/assets/" + encodeURIComponent(asset) + "?size=" + size;
  frame.append(img);
  return frame;
}

$("#viewer-close").addEventListener("click", () => viewer.close());
viewer.addEventListener("close", () => {
  if (!viewer.open) pages.replaceChildren();
});
viewer.addEventListener("click", e => { if (e.target === viewer) viewer.close(); });
function zoom(cls, label, cover, cid, ids, title, meta) {
  const control = el("button", cls, cover);
  control.type = "button";
  control.setAttribute("aria-label", label);
  control.addEventListener("click", () => {
    $("#viewer-title").textContent = title;
    $("#viewer-meta").textContent = meta;
    pages.replaceChildren(...ids.map((id, i) =>
      picture(cid, id, title + " · 第 " + (i + 1) + " 页", "full")));
    viewer.showModal();
    $(".viewer-in").scrollTop = 0;
  });
  return control;
}

function gallery(items, cid, zone) {
  return el("div", "grid-cards comics", ...items.map((item, index) => {
    const {images, title} = item;
    const meta = [stamp(item.at, zone), ...item.meta].join(" · ");
    const first = picture(cid, images[0], title + " · 封面");
    const cover = images.length ? zoom("cover", "打开《" + title + "》", first,
      cid, images, title, meta) : el("div", "cover", first);
    if (images.length > 1) {
      const side = span("", "side");
      for (const [i, id] of images.slice(1, 3).entries()) {
        side.append(picture(cid, id, "第 " + (i + 2) + " 页"));
      }
      if (images.length > 3) side.append(span("+" + (images.length - 3), "more-pages"));
      cover.append(side);
    }
    return sheet(index, "comic", tape(index), cover,
      el("div", "", el("h2", "", title), el("div", "small muted", meta)),
      el("div", "meta", ...item.badges.map((b, i) => badge(b, i ? "ink" : "rose"))));
  }));
}

function cards(items, cid) {
  const list = items.every(c => c.progress && !c.image);
  return el("div", list ? "series-list" : "grid-cards", ...items.map((c, index) => {
    const body = el("div", "body", el("h2", "", c.title));
    if (c.subtitle) body.append(el("div", "muted small", c.subtitle));
    if (c.text) body.append(el("p", "panel-text", c.text));
    if (c.chips?.length) body.append(el("div", "chips", ...c.chips.map(t => span(t, "chip"))));
    if (c.progress) {
      const {done, total} = c.progress;
      const progress = el("div", "eps");
      for (let i = 0; i < Math.min(done, 20); i++) progress.append(el("i"));
      progress.append(span(total == null ? "第 " + done + " 话" : done + " / " + total, "small"));
      body.append(progress);
    }
    if (list) return sheet(index, "series", span(c.id, "spine"), body);
    const face = c.image ? zoom("face", "查看" + c.title + "的参考图",
      picture(cid, c.image, c.title), cid, [c.image], c.title, c.subtitle || "") : "";
    body.prepend(el("div", "mono muted", c.id));
    return sheet(index, "card", tape(index), face, body);
  }));
}

function sharing(shares) {
  if (!shares.total) return "没有分享";
  if (shares.sent === shares.total) return "已分享到 " + shares.total + " 个群";
  const labels = {sent:"成功", partial:"部分成功", failed:"失败", unknown:"结果不明", pending:"等待中"};
  const parts = Object.keys(labels).filter(k => shares[k]).map(k => labels[k] + " " + shares[k]);
  return "分享至 " + shares.total + " 个群 · " + parts.join("、");
}

function feed(items, cid, {now, timezone:zone}) {
  const groups = new Map();
  const day = value => new Intl.DateTimeFormat("sv-SE", {timeZone:zone}).format(new Date(value));
  const today = day(now);
  const yesterday = new Date(Date.parse(today) - 86_400_000).toISOString().slice(0,10);
  const visibility = {public:"公开", friends:"好友可见", self:"仅自己可见"};
  const states = {sent:"已发出", failed:"失败", unknown:"结果不明", deleted:"已删除"};
  for (const [i, post] of items.entries()) {
    const date = day(post.at);
    const group = date === today ? "今天" : date === yesterday ? "昨天" : "更早";
    if (!groups.has(group)) {
      const label = group === "更早" ? group :
        group + " · " + Number(date.slice(5,7)) + " 月 " + Number(date.slice(8)) + " 日";
      groups.set(group, el("section", "daygroup", el("h2", "dayhead", label)));
    }
    const time = group === "更早" ? stamp(post.at, zone) : formatDate(post.at, zone);
    const author = post.source === "owner" ? badge("主人让发", "indigo") : badge("她自己发", "rose");
    const meta = el("div", "meta", badge(states[post.status], post.status === "sent" ? "leaf" : "ochre"),
      badge(visibility[post.visibility], "plum"), badge(sharing(post.shares), post.shares.total ? "indigo" : "ink"));
    const thumbs = el("div", "thumbs");
    for (const [j, id] of post.asset_ids.entries()) {
      const label = "查看第 " + (j + 1) + " 张配图";
      thumbs.append(zoom("thumb", label, picture(cid, id, label), cid, post.asset_ids,
        "动态配图", stamp(post.at, zone) + " · " + post.asset_ids.length + " 张图"));
    }
    groups.get(group).append(sheet(i, "post", tape(i),
      el("div", "when", el("div", "", time), author),
      el("div", "", el("p", "text", post.text), meta), thumbs));
  }
  return el("div", "feed-list", ...groups.values());
}

function count(panel) {
  if (panel.error) return "—";
  return panel.data.items?.length ?? panel.data.rows?.length ?? (panel.data.text ? 1 : 0);
}
function render(panel, context) {
  const {kind, data} = panel;
  if (panel.error) return el("p", "sheet empty", panel.error);
  if (!count(panel)) return el("p", "sheet empty", kind === "feed" ? "还没有动态。" : "这里还没有作品。");
  if (kind === "feed") return feed(data.items, context.cid, context.status);
  if (kind === "gallery") return gallery(data.items, context.cid, context.status.timezone);
  if (kind === "cards") return cards(data.items, context.cid);
  return el("section", "sheet panels", simplePanel(panel));
}

function showEmpty(message) {
  tabs.hidden = content.hidden = true;
  tabs.replaceChildren();
  content.replaceChildren();
  $("p", empty).textContent = message;
  empty.hidden = false;
}
export function clearWorks() {
  if (viewer.open) viewer.close();
  selected = undefined;
  showEmpty(original);
}
export async function works(context, background) {
  if (!running(context.row)) return showEmpty(stopped);
  if (!background) showEmpty("正在翻开作品…");
  const [posts, panels] = await Promise.all([
    api(companionPath(context.cid) + "/feed/recent").catch(err => ({error:err.code || "failed"})),
    loadPanels(context, "works"),
  ]);
  if (!context.valid()) return;
  if (posts.error === "companion_not_running") return showEmpty(stopped);
  if (posts.error || posts.configured || posts.items.length) {
    panels.unshift({kind:"feed", title:"动态", data:posts, error:posts.error && "动态暂时打不开"});
  }
  if (!panels.length) return showEmpty(original);
  const key = p => JSON.stringify([p.plugin_id, p.id]);
  function select(index, focus) {
    const panel = panels[index];
    selected = key(panel);
    for (const [i, btn] of [...tabs.children].entries()) {
      btn.setAttribute("aria-selected", String(i === index));
      btn.tabIndex = i === index ? 0 : -1;
    }
    content.setAttribute("aria-labelledby", tabs.children[index].id);
    content.replaceChildren(render(panel, context));
    if (focus) tabs.children[index].focus();
  }
  tabs.replaceChildren(...panels.map((panel, i) => {
    const btn = el("button", "tab", panel.title, span(String(count(panel)), "cnt"));
    btn.id = "works-tab-" + i;
    btn.type = "button";
    btn.setAttribute("role", "tab");
    btn.setAttribute("aria-controls", content.id);
    btn.addEventListener("click", () => select(i, true));
    btn.addEventListener("keydown", e => {
      const n = panels.length;
      const to = {ArrowLeft:(i+n-1)%n, ArrowRight:(i+1)%n, Home:0, End:n-1}[e.key];
      if (typeof to === "number") { e.preventDefault(); select(to, true); }
    });
    return btn;
  }));
  empty.hidden = true;
  tabs.hidden = content.hidden = false;
  select(Math.max(0, panels.findIndex(p => key(p) === selected)), false);
}
