// All dynamic strings, including application names and command output, are text nodes.
export function el(tag, attributes, ...children) {
  const node = document.createElement(tag);
  if (typeof attributes === "string") node.className = attributes;
  else for (const [key, value] of Object.entries(attributes || {})) {
    if (value == null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter(child => child != null && child !== false));
  return node;
}

export function icon(name, size = 18) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", "icon " + name);
  svg.setAttribute("width", size);
  svg.setAttribute("height", size);
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", "/lucide.svg#" + name);
  svg.append(use);
  return svg;
}

export const div = (cls, ...items) => el("div", cls, ...items);
export const hint = text => el("p", "hint", text);
export const link = (href, ...text) => el("a", {href, target: "_blank", rel: "noopener noreferrer"}, ...text);
export const badge = (text, tone = "") => el("span", "badge " + tone, text);
export const alert = (text, tone = "warning") => div("alert " + tone, icon(tone === "info" ? "info" : "circle-alert"), div("", text));
export const btn = (text, glyph, onclick, cls = "", attrs = {}) =>
  el("button", {type: "button", class: "btn " + cls, onclick, ...attrs}, glyph && icon(glyph, 16), text);
export const tool = (title, glyph, onclick, attrs = {}) =>
  btn(null, glyph, onclick, "icon-btn", {title, "aria-label": title, ...attrs});
export const card = (title, content, action) =>
  el("section", "card", div("section-title", el("h2", "", title), action), content);
export const detail = (label, value) => div("detail", el("dt", "", label), el("dd", "", value ?? "—"));
export const field = (label, input, help) => el("label", "field", el("span", "", label), input, help && hint(help));
export const input = (name, value, attrs) => el("input", {name, value, ...attrs});
export const select = (name, options, value, attrs) => el("select", {name, ...attrs},
  Object.entries(options).map(([key, label]) => el("option", {value: key, selected: key === value}, label)));
export const check = (name, text, checked) => el("label", "check", input(name, "on", {type: "checkbox", checked}), text);
export const busy = state => Number(state?.Job) > 0 || ["activating", "deactivating", "reloading"].includes(state?.ActiveState);
export const shutdownActive = phase => ["queued", "stopping", "powering-off", "restarting"].includes(phase);
export const date = seconds => new Date(seconds * 1000).toLocaleString();
export function ago(seconds) {
  const dt = Math.max(0, Date.now() / 1000 - seconds);
  if (dt < 60) return "Just now";
  for (const [length, unit] of [[86400, "d"], [3600, "h"], [60, "m"]]) {
    if (dt >= length) return Math.floor(dt / length) + unit + " ago";
  }
}

let toastTimer;
export function notify(text, error = false) {
  clearTimeout(toastTimer);
  const notice = document.querySelector("#notice");
  notice.replaceChildren();
  if (!text) return;
  notice.append(div("toast " + (error ? "error" : ""), icon(error ? "circle-alert" : "circle-check"),
    el("span", "", text), tool("Dismiss", "x", () => notify())));
  toastTimer = setTimeout(() => notify(), error ? 10000 : 5000);
}

export function modal(title, cls = "") {
  const dialog = el("dialog", {"aria-label": title, class: cls});
  const body = div("dialog-content");
  const close = () => dialog.close();
  dialog.append(div("dialog-head", el("h2", "", title), tool("Close", "x", close)), body);
  dialog.onclose = () => dialog.remove();
  dialog.onclick = event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) close();
  };
  document.body.append(dialog);
  dialog.showModal();
  return {dialog, body, close};
}

export function confirmAction(title, text, action, danger = false) {
  return new Promise(resolve => {
    const {dialog, body, close} = modal(title, "confirm");
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"));
    body.append(el("p", "", text), div("actions end", btn("Cancel", null, close),
      btn(action, null, () => dialog.close("yes"), danger ? "danger" : "primary")));
  });
}

export async function api(path, data) {
  const response = await fetch("/api/" + path, data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
  });
  if (response.status === 401) {
    window.dispatchEvent(new Event("signed-out"));
    throw new Error("Session expired. Sign in again.");
  }
  if (!response.headers.get("Content-Type")?.includes("application/json")) {
    throw new Error("Could not reach Home Stack. Refresh to retry.");
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed.");
  return result;
}

export async function readings(target, path, name) {
  const loading = div("loading", icon("loader-circle"), "Reading from the appliance…");
  target.replaceChildren(loading);
  try {
    const result = await api(path, {name});
    if (!target.contains(loading)) return;
    target.replaceChildren(...result.readings.map(row => div("reading",
      div("between", el("code", "", row.name), row.code !== 0 && badge("Exit " + row.code, "bad")),
      el("pre", "", row.output || "No entries returned."))));
  } catch (error) {
    if (target.contains(loading)) target.replaceChildren(alert(error.message));
  }
}
