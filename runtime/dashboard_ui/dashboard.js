import {ago, alert, api, badge, btn, busy, card, confirmAction, date, div, el, hint, icon, input,
  modal, notify, readings, tool} from "./ui.js";
import {addApplication, applications, appsPage, appTable} from "./apps.js";
import {accessPage, refreshAccess} from "./access.js";

const root = document.querySelector("#root");
const brand = () => div("brand", div("brand-mark", icon("layers", 25)), "Home Stack");
let current;

function signIn(session, message) {
  clearTimeout(current?.timer);
  clearTimeout(current?.accessTimer);
  clearTimeout(current?.runtimeTimer);
  current = null;
  for (const dialog of document.querySelectorAll("dialog")) dialog.close();
  notify();
  document.title = "Home Stack";
  const register = !session.registered;
  const code = input("code", "", {autocomplete: "one-time-code", required: true, placeholder: "Private enrollment code",
    "aria-label": "Private enrollment code"});
  const supported = window.isSecureContext && window.PublicKeyCredential?.parseCreationOptionsFromJSON &&
    window.PublicKeyCredential.parseRequestOptionsFromJSON;
  const error = div("form-message", !supported ? alert("Use a passkey-capable browser on HTTPS or localhost.") :
    message && alert(message, "info"));
  const submit = btn(register ? "Register passkey" : "Sign in with passkey", "fingerprint", null, "primary",
    {type: "submit", disabled: !supported});
  const form = el("form", "auth-card stack", brand(), div("", el("h1", "", register ? "Set up your passkey" : "Welcome back"),
    hint(register ? "Register the owner passkey for this appliance." : "Use your owner passkey to sign in to Home Stack.")),
  register && session.code_required && code, error, submit);
  form.onsubmit = async event => {
    event.preventDefault();
    submit.disabled = true;
    error.replaceChildren();
    try {
      const {flow, registering, publicKey} = await api("passkey/begin", {code: code.value.trim()});
      const credential = registering
        ? await navigator.credentials.create({publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(publicKey)})
        : await navigator.credentials.get({publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(publicKey)});
      const result = await api("passkey/complete", {flow, credential: credential.toJSON()});
      if (result.authenticated) dashboard({...session, authenticated: true});
      else signIn({...session, registered: true}, "Passkey registered. Sign in to continue.");
    } catch (failure) {
      error.replaceChildren(alert(failure.name === "NotAllowedError" ? "Passkey request cancelled or timed out." : failure.message));
      submit.disabled = false;
    }
  };
  root.replaceChildren(el("main", "auth", form));
}

async function logout() {
  try {
    await api("logout", {});
    signIn({...current.session, registered: true}, "Signed out.");
  } catch (error) { notify(error.message, true); }
}

function account() {
  const {body} = modal("Owner account");
  body.append(div("stack", hint("Your passkey protects access to this dashboard. Sessions last up to eight hours."),
    el("a", {class: "btn", href: "/api/auth-export", download: "dashboard-auth.json"}, icon("file-key-2"), "Export passkey settings"),
    hint("Keep this export private. It lets a new deployment on the same hostname recognize your existing passkey."),
    btn("Sign out", "log-out", logout)));
}

const pages = {
  overview: ["Overview", "layout-dashboard"],
  applications: ["Applications", "boxes"],
  access: ["Web access", "globe"],
  maintenance: ["Maintenance", "wrench"],
  diagnostics: ["Diagnostics", "activity"],
};
function navigation(ctx) {
  const links = div("nav");
  for (const [id, [title, glyph]] of Object.entries(pages)) {
    if (id === "access" && !ctx.session.proxy) continue;
    if (id === "overview" || id === "maintenance") links.append(el("p", "eyebrow", id === "overview" ? "Workspace" : "System"));
    links.append(el("a", {href: "#" + id, onclick: () => ctx.shell.classList.remove("menu-open")},
      icon(glyph, 19), title, id === "applications" && el("span", {id: "app-count"})));
  }
  return el("aside", "sidebar", div("between", brand(), tool("Close menu", "x", () => ctx.shell.classList.remove("menu-open"),
    {class: "mobile icon-btn"})), el("nav", {"aria-label": "Main"}, links),
  div("sidebar-bottom", el("button", {class: "account", onclick: account}, div("avatar", icon("user-round", 18)),
    div("", el("strong", "", "Owner"), hint("Passkey session")), icon("chevrons-up-down", 16)),
  btn("Sign out", "log-out", logout, "quiet")));
}

function bytes(value) {
  const unit = value >= 2 ** 40 ? 4 : value >= 2 ** 30 ? 3 : 2;
  return Number((value / 1024 ** unit).toFixed(1)) + " " + ["MiB", "GiB", "TiB"][unit - 2];
}
const percent = stats => stats?.total ? Math.round(stats.used * 100 / stats.total) : null;
const uptime = s => s >= 86400 ? Math.floor(s / 86400) + "d " + Math.floor(s % 86400 / 3600) + "h" :
  s >= 3600 ? Math.floor(s / 3600) + "h " + Math.floor(s % 3600 / 60) + "m" : Math.floor(s / 60) + "m";

function metric(name, value, note, glyph, tone, progress) {
  const graphic = div("gauge " + tone, icon(glyph, 22));
  if (progress != null) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 48 48");
    svg.setAttribute("aria-hidden", "true");
    const circle = document.createElementNS(ns, "circle");
    for (const [key, number] of Object.entries({cx: 24, cy: 24, r: 22, pathLength: 100, "stroke-dasharray": progress + " 100"})) {
      circle.setAttribute(key, number);
    }
    svg.append(circle);
    graphic.append(svg);
  }
  return div("metric card", div("", el("h3", "", name), div("value", value ?? "—"), hint(note || "Unavailable")), graphic);
}

function metrics(ctx, list) {
  const {cpu, memory, cores, uptime: seconds} = ctx.status.resources;
  const up = list.filter(a => a.healthy).length;
  const today = seconds == null ? "" : new Date(Date.now() - seconds * 1000).toLocaleDateString(undefined, {month: "short", day: "numeric"});
  const known = !!ctx.status.report;
  return div("metrics",
    metric("Applications", known ? [up, el("span", "", " / " + list.length)] : null,
      known ? (up === list.length ? "All healthy" : (list.length - up) + " not healthy") : "Checking health", "boxes", "teal",
      known && list.length ? up * 100 / list.length : null),
    metric("CPU usage", cpu == null ? null : cpu + "%", cores && cores + " logical cores", "cpu", "blue", cpu),
    metric("Memory", memory && percent(memory) + "%", memory && bytes(memory.used) + " of " + bytes(memory.total), "memory-stick", "purple", percent(memory)),
    metric("Uptime", seconds != null ? uptime(seconds) : null, today && "Since " + today, "clock-3", "amber"));
}

function storage(status) {
  const disks = status.resources.disks;
  const items = ["system", ...status.pools].map(name => {
    const disk = disks[name];
    const state = status.report?.storage[name];
    const label = {system: "System disk", nvme: "NVMe bulk", usb: "USB mirror"}[name];
    const usage = percent(disk);
    return div("disk", div("between", div("inline", icon(name === "system" ? "hard-drive" : "database", 16),
      el("strong", "", label)), disk && el("span", "", usage + "%")),
    disk ? [el("progress", {max: disk.total, value: disk.used, class: usage >= 90 ? "high" : "", "aria-label": label}),
      hint(bytes(disk.used) + " used of " + bytes(disk.total))] :
      hint(state && state !== "mounted" ? state : "Capacity unavailable"));
  });
  return card("Storage", div("pad stack", items), el("a", {href: "#diagnostics", "aria-label": "Host and disk diagnostics"}, icon("arrow-up-right")));
}

function faults(status) {
  const items = Object.entries(status.report?.faults || {});
  for (const [pool, state] of Object.entries(status.report?.storage || {})) {
    if (state !== "mounted" && !items.some(([name]) => name === "storage:" + pool)) items.push(["storage:" + pool, state]);
  }
  if (!items.length) return null;
  return div("faults", div("between", div("inline", icon("triangle-alert"), el("strong", "", "Recorded faults")),
    el("a", {href: "#diagnostics"}, "Diagnostics", icon("arrow-right", 15))),
  items.map(([name, text]) => el("p", "", el("strong", "", name), " · ", text)));
}

function activity(ctx) {
  const entries = [...(ctx.status.report?.activity || [])];
  for (const [name, app] of Object.entries(ctx.status.report?.apps || {})) {
    if (app.last_update && !entries.some(e => e.name === name && e.action === "update")) {
      entries.push({name, action: "update", ...app.last_update});
    }
  }
  const actions = {start: "Started", stop: "Stopped", restart: "Restarted", update: "Checked for updates"};
  const items = entries.sort((a, b) => b.time - a.time).slice(0, 5).map(e => {
    const failed = e.result === "failed";
    const summary = failed ? e.action + " failed" : e.result === "updated" ? "Installed update" : actions[e.action];
    return div("event", div("event-mark " + (failed ? "rose" : e.action === "update" ? "teal" : "blue"),
      icon(failed ? "circle-alert" : e.action === "update" ? "check" : "rotate-cw", 14)),
    div("truncate", el("strong", "", e.name), hint(summary)), el("time", {title: date(e.time)}, ago(e.time)));
  });
  return card("Recent activity", items.length ? div("events", items) :
    div("empty", icon("history", 24), ctx.status.report ? "No recent application jobs." : "Activity unavailable."));
}

const jobs = {
  reconcile: ["Reconcile apps", "Restore unhealthy applications and retry missed notifications.", "refresh-cw"],
  update: ["Update containers", "Pull and deploy changes for apps with automatic updates enabled.", "boxes"],
  "os-update": ["Update MicroOS", "Apply host updates. The appliance may reboot.", "server"],
  "usb-scrub": ["Scrub USB mirror", "Check both members of the mirror for data errors.", "database"],
};

const maintenanceRunning = state => ["activating", "active", "deactivating", "reloading"].includes(state?.ActiveState);

function maintenanceNotice(status) {
  const running = Object.entries(status.actions)
    .filter(([, unit]) => maintenanceRunning(status.units[unit]))
    .map(([key]) => jobs[key][0]);
  if (!running.length && !status.maintenance_blocked) return null;
  return alert(div("inline wrap", running.length ? "Running " + running.join(", ") + "." : "Maintenance is running.",
    el("a", {href: "#maintenance", title: "Open Maintenance", "aria-label": "Open Maintenance"}, icon("arrow-right", 16))), "info");
}

async function runtime(ctx, body) {
  if (!ctx.active() || ctx.runtimeLoading) return;
  clearTimeout(ctx.runtimeTimer);
  ctx.runtimeLoading = true;
  ctx.render();
  try {
    ctx.release = await api("runtime-update", body);
    ctx.runtimeError = null;
  } catch (error) { ctx.runtimeError = error.message; }
  finally {
    ctx.runtimeLoading = false;
    ctx.render();
    if (ctx.active() && ctx.release?.busy && ctx.release.install?.phase !== "rebooting") {
      ctx.runtimeTimer = setTimeout(() => runtime(ctx), 4000);
    }
  }
}

function maintenance(ctx) {
  const release = ctx.release;
  const install = release?.install;
  const waiting = ctx.runtimeLoading || release?.busy || install?.phase === "rebooting";
  const update = async () => {
    if (await confirmAction("Install " + release.latest + "?", "Home Stack will install in a new snapshot and reboot the appliance.", "Install and reboot")) {
      runtime(ctx, {action: "install", tag: release.latest});
    }
  };
  return div("stack", card("Home Stack runtime", div("pad stack",
    div("between wrap", div("", el("strong", "", release ? release.current || "Provisioned build" : "Version unavailable"),
      hint(release?.available ? release.latest + " available" : release?.latest ? "Up to date" : "Check GitHub for a newer release.")),
    div("actions", btn(ctx.runtimeLoading ? "Checking…" : "Check for updates", "cloud-download", () =>
      runtime(ctx, {action: "check"}), "", {disabled: waiting}),
    release?.available && release.installer && btn("Install and reboot", "download", update, "primary", {disabled: waiting}))),
    release?.available && !release.installer && alert("Install the first runtime update from a workstation."),
    install?.phase && alert([install.tag, install.phase, install.error].filter(Boolean).join(" · "), install.error ? "warning" : "info"),
    ctx.runtimeError && alert(ctx.runtimeError))),
  card("Maintenance jobs", div("", Object.entries(ctx.status.actions).map(([key, unit]) => {
    const state = ctx.status.units[unit];
    const [title, description, glyph] = jobs[key];
    const running = maintenanceRunning(state);
    const queued = !running && busy(state);
    const loaded = state?.LoadState === "loaded";
    const failed = state?.ActiveState === "failed";
    return div("row", div("inline", div("app-icon blue", icon(glyph)), div("", el("strong", "", title), hint(description))),
      div("actions", badge(!loaded ? "Unavailable" : running ? "Running" : queued ? "Queued" : failed ? "Failed" : "Idle",
        running || queued ? "info" : failed ? "bad" : ""),
        btn("Run", "play", async event => {
          const button = event.currentTarget;
          if (!await confirmAction(title + "?", description, "Run now")) return;
          button.disabled = true;
          try {
            await api("action", {name: key});
            notify(title + " queued.");
            ctx.refresh();
          } catch (error) { notify(error.message, true); }
          finally { button.disabled = false; }
        }, "", {disabled: running || queued || !loaded, "aria-label": title})));
  }))));
}

function diagnostics(ctx) {
  const results = div("diagnostic-results");
  const panel = div("diagnostic-options");
  const options = {host: ["Host and disks", "hard-drive"], containers: ["Containers", "boxes"], network: ["Network", "network"],
    timers: ["Timers", "timer"], journal: ["Maintenance journal", "scroll-text"]};
  function run(key) {
    ctx.diagnostic = key;
    for (const item of panel.children) item.setAttribute("aria-pressed", String(item.dataset.key === key));
    readings(results, "diagnostic", key);
  }
  for (const [key, [name, glyph]] of Object.entries(options)) {
    panel.append(btn(name, glyph, () => run(key), "", {"data-key": key}));
  }
  run(ctx.diagnostic || "host");
  return card("Appliance diagnostics", div("pad stack", panel, results),
    btn("Run again", "refresh-cw", () => run(ctx.diagnostic)));
}

function render(ctx) {
  if (!ctx.active()) return;
  const {status, session, page, main} = ctx;
  const setup = session.setup;
  const title = setup ? "Certificate setup" : pages[page][0];
  document.title = title + " · Home Stack";
  const heading = el("h1", "", title);
  ctx.refreshButton.disabled = !!(ctx.loading || ctx.accessLoading);
  ctx.refreshButton.classList.toggle("spin", ctx.refreshButton.disabled);
  ctx.checked.textContent = ctx.loading || ctx.accessLoading ? "Refreshing…" :
    ctx.updated ? "Updated " + ctx.updated.toLocaleTimeString() : "";
  if (setup) {
    main.replaceChildren(heading, accessPage(ctx));
    return;
  }
  for (const anchor of ctx.shell.querySelectorAll("nav a")) {
    if (anchor.hash === "#" + page) anchor.setAttribute("aria-current", "page");
    else anchor.removeAttribute("aria-current");
  }
  if (!status) {
    main.replaceChildren(heading, ctx.error ? alert(ctx.error) : div("loading", icon("loader-circle"), "Checking the appliance…"));
    return;
  }
  const list = applications(ctx);
  ctx.shell.querySelector("#app-count").textContent = list.length;
  ctx.server.replaceChildren(icon("server", 17), el("strong", "", status.hostname), status.address ? el("span", "", status.address) : "");
  const add = btn("Add application", "plus", () => addApplication(ctx), "primary");
  const problems = faults(status);
  const issues = problems || list.some(a => a.needsAttention) ||
    Object.values(status.actions).some(unit => status.units[unit]?.ActiveState === "failed");
  const allHealthy = status.report && !ctx.error && list.every(a => a.tone === "good");
  const indicator = issues ? badge("Needs attention", "bad") : allHealthy ? badge("All systems operational", "good") : null;
  const top = div("page-title", div("inline wrap", heading, page === "overview" && indicator),
    ["overview", "applications"].includes(page) && add);
  const notices = [ctx.error && alert(ctx.error), maintenanceNotice(status),
    status.message && !status.maintenance_blocked && alert(status.message, "info"),
    ["overview", "diagnostics", "applications"].includes(page) && problems].filter(Boolean);
  if (page === "diagnostics" && ctx.diagnostics) {
    ctx.diagnostics.querySelector(".notices").replaceChildren(...notices);
    return;
  }
  const focus = main.contains(document.activeElement) ? document.activeElement : null;
  const pos = focus?.selectionStart;
  const detailsOpen = ctx.page === "access" && main.querySelector(".disclosure")?.open;
  const items = [top, div("notices", notices)];
  switch (page) {
    case "overview":
      items.push(metrics(ctx, list), div("overview-grid",
        card("Applications", appTable(ctx, list), el("a", {href: "#applications"}, "Manage", icon("arrow-right", 15))),
        div("stack rail", storage(status), activity(ctx))));
      break;
    case "applications": items.push(appsPage(ctx, list)); break;
    case "access": items.push(accessPage(ctx)); break;
    case "maintenance": items.push(maintenance(ctx)); break;
    case "diagnostics":
      ctx.diagnostics = main;
      items.push(diagnostics(ctx));
      break;
  }
  main.replaceChildren(...items);
  if (detailsOpen && main.querySelector(".disclosure")) main.querySelector(".disclosure").open = true;
  if (focus) {
    const replacement = focus.name ? main.querySelector('[name="' + CSS.escape(focus.name) + '"]') :
      focus.ariaLabel && main.querySelector('[aria-label="' + CSS.escape(focus.ariaLabel) + '"]');
    replacement?.focus({preventScroll: true});
    if (replacement && pos != null) replacement.setSelectionRange(pos, pos);
  }
}

async function refresh(ctx, manual = false) {
  if (!ctx.active()) return;
  if (ctx.page === "access" && manual) refreshAccess(ctx);
  if (ctx.page === "maintenance" && manual) runtime(ctx);
  if (ctx.session.setup) return;
  if (ctx.loading) {
    ctx.refreshAgain = true;
    return;
  }
  clearTimeout(ctx.timer);
  ctx.loading = true;
  ctx.refreshButton.disabled = true;
  ctx.refreshButton.classList.add("spin");
  if (manual) ctx.checked.textContent = "Refreshing…";
  try {
    ctx.status = await api("status");
    ctx.updated = new Date();
    ctx.error = null;
  } catch (error) {
    ctx.error = error.message + (ctx.status ? " Showing the last successful reading." : "");
  } finally {
    ctx.loading = false;
    if (ctx.active()) {
      ctx.render();
      const working = ctx.status && (!ctx.status.report || Object.values(ctx.status.units).some(busy) ||
        Object.values(ctx.status.actions).some(unit => maintenanceRunning(ctx.status.units[unit])));
      const delay = ctx.refreshAgain ? 100 : working ? 4000 : 30000;
      ctx.refreshAgain = false;
      ctx.timer = setTimeout(() => { if (!document.hidden) refresh(ctx); }, delay);
    }
  }
}

function navigate(ctx) {
  if (!ctx || !ctx.active()) return;
  const name = location.hash.slice(1);
  ctx.page = ctx.session.setup ? "access" :
    Object.hasOwn(pages, name) && (name !== "access" || ctx.session.proxy) ? name : "overview";
  ctx.diagnostics = null;
  for (const dialog of document.querySelectorAll("dialog")) dialog.close();
  if (ctx.page === "access") refreshAccess(ctx);
  if (ctx.page === "maintenance") runtime(ctx);
  ctx.render();
  window.scrollTo(0, 0);
}

function dashboard(session) {
  const ctx = current = {session, active: () => current === ctx, render: () => render(ctx),
    refresh: () => refresh(ctx), requests: new Map(), query: "", filter: "all"};
  ctx.main = el("main", "content");
  ctx.server = div("server inline", session.setup ? brand() : "Home Stack");
  ctx.checked = el("span", "checked");
  ctx.refreshButton = tool("Refresh status", "refresh-cw", () => refresh(ctx, true));
  const menu = tool("Open menu", "menu", () => ctx.shell.classList.add("menu-open"), {class: "mobile icon-btn"});
  const header = el("header", "topbar", div("inline", !session.setup && menu, ctx.server),
    div("inline", ctx.checked, ctx.refreshButton));
  ctx.shell = div(session.setup ? "setup" : "shell", !session.setup && navigation(ctx),
    !session.setup && el("button", {class: "scrim", "aria-label": "Dismiss menu", onclick: () => ctx.shell.classList.remove("menu-open")}),
    div("workspace", header, ctx.main));
  root.replaceChildren(ctx.shell);
  navigate(ctx);
  if (!session.setup) ctx.refresh();
}

async function init() {
  try {
    const session = await api("session");
    if (session.setup || session.authenticated) dashboard(session);
    else signIn(session);
  } catch (error) {
    root.replaceChildren(div("loading", alert(error.message), btn("Retry", "refresh-cw", init)));
  }
}
window.addEventListener("signed-out", () => current && signIn({...current.session, registered: true}, "Sign in again to continue."));
window.addEventListener("hashchange", () => navigate(current));
window.addEventListener("keydown", e => { if (e.key === "Escape") current?.shell.classList.remove("menu-open"); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && current) refresh(current, true); });
init();
