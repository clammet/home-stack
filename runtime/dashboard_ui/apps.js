import {ago, alert, api, badge, btn, busy, check, confirmAction, date, detail, div, el, field, hint,
  icon, input, link, modal, notify, readings, select, shutdownActive, tool} from "./ui.js";

const fleet = "pxe-fleet.service";
const presets = new Map([
  ["homeassistant", ["Home Assistant", "house-plug", "sky"]],
  ["pihole", ["Pi-hole", "shield-check", "rose"]],
  ["immich", ["Immich", "images", "purple"]],
  ["opencloud", ["OpenCloud", "cloud", "blue"]],
  ["mosquitto", ["Mosquitto", "radio", "teal"]],
  ["transmission", ["Transmission", "arrow-down-to-line", "rose"]],
  ["jellyfin", ["Jellyfin", "clapperboard", "purple"]],
  ["openwisp", ["OpenWISP", "router", "amber"]],
  ["fleet", ["PXE Fleet", "network", "amber"]],
]);
const verbs = {start: "Start", restart: "Restart", stop: "Stop", update: "Check for updates"};
const glyphs = {start: "play", restart: "rotate-cw", stop: "square", update: "cloud-download"};
const results = {"up-to-date": "Up to date", updated: "Updated", failed: "Check failed"};

export const appDiagnosticLink = name => "#diagnostics/app/" + name;

export function setupProgress(setup) {
  const descriptions = {
    setup_timed_out: "The setup process timed out.",
    setup_could_not_start: "Home Stack could not start the setup process.",
    setup_result_unavailable: "The setup process returned no usable status.",
  };
  const errors = setup.errors || [];
  const pending = setup.pending || [];
  return div("stack small", div("between wrap", el("h3", "", "Home Assistant setup"),
    badge({error: "Failed", waiting: "Waiting", complete: "Complete"}[setup.status] || setup.status,
      setup.status === "error" ? "bad" : setup.status === "complete" ? "good" : "info")),
    errors.length > 0 && el("ul", "diagnostic-errors", errors.map(code => {
      const target = setup.collision_targets?.[code];
      const message = code.startsWith("entity_name_collision:") ?
        (target ? [el("code", "", target), " is already assigned to another entity."] :
          "The requested entity ID is already assigned to another entity.") : descriptions[code];
      return el("li", "", message, message && " ", el("code", "", code));
    })),
    pending.length > 0 && hint("Waiting for " + pending.join(", ")));
}

export function applications(ctx) {
  const {status: s, session} = ctx;
  return Object.entries(s.app_controls).map(([name, controls]) => {
    const isFleet = name === fleet;
    const info = isFleet ? {name, kind: "fleet", image: s.fleet_image, network: "host", auto_update: s.fleet_auto_update,
      revision: s.fleet_auto_update ? "enabled" : "disabled", editable: ["auto_update"]} :
      s.applications[name];
    const [label, glyph, color] = presets.get(info.kind) || [name, "box", "blue"];
    const report = s.report?.apps[name];
    const unit = s.units[fleet];
    const update = s.app_updates[name];
    const shutdown = ctx.poweroff?.phase !== "failed" && ctx.poweroff?.apps[name];
    const stopped = shutdown === "stopped" || (isFleet ? unit?.ActiveState === "inactive" : report?.stopped);
    const healthy = stopped ? false : isFleet ? unit && unit.ActiveState === "active" : report?.healthy;
    const failed = Object.values(controls).some(id => s.units[id]?.ActiveState === "failed");
    const pending = ctx.requests.get(name) || (busy(s.units[update]) ? "update" :
      Object.keys(controls).find(key => busy(s.units[controls[key]])));
    const stopping = ctx.poweroff?.phase === "stopping" && shutdown === "stopping";
    const [state, tone] = stopping ? ["Stopping", "info"] :
      pending ? [pending === "update" ? "Updating" : "Working", "info"] :
      failed ? ["Action failed", "bad"] : stopped ? ["Stopped", ""] :
      report?.usb_paused ? ["Waiting for USB", "info"] :
      healthy ? ["Healthy", "good"] : healthy === false && report ?
        [report.active ? "Unhealthy" : "Undeployed", "bad"] : ["Unknown", ""];
    const href = isFleet ? (session.fleet_dashboard && healthy ? "/fleet/" : null) :
      Object.hasOwn(s.app_links, name) ? s.app_links[name] : null;
    const last = isFleet ? s.report?.fleet_last_update : report?.last_update;
    const lastFailed = s.units[update]?.ActiveState === "failed";
    const outcome = isFleet && !update ? "Local image" : lastFailed ? "Check failed" :
      results[last?.result] || ((isFleet ? s.report : report) ? "Not checked" : "Unavailable");
    const needsAttention = tone === "bad" || outcome === "Check failed" || report?.setup?.status === "error" ||
      Object.keys(s.report?.faults || {}).some(key => key.startsWith(name + ":"));
    return {name, isFleet, label, glyph, color, info, report, href, healthy, stopped, state, tone, last, outcome,
      pending, failed, needsAttention, units: {...controls, update}};
  });
}

function identity(app) {
  return div("identity", div("app-icon " + app.color, icon(app.glyph, 21)),
    div("truncate", el("strong", "", app.label), hint(app.isFleet ? "PXE controller" :
      app.info.kind === "container" ? app.info.image : app.name)));
}

async function runAction(ctx, app, action) {
  const {name, label} = app;
  const message = {
    update: "Home Stack will pull the configured images and install any changes. The application may briefly go offline.",
    restart: "The application will briefly go offline.",
    stop: "The application will stay stopped until you start it or reboot Home Stack.",
  }[action];
  if (message && !await confirmAction(verbs[action] + " · " + label, message,
    action === "update" ? "Check and install" : verbs[action], action === "stop")) return;
  if (ctx.requests.has(name) || !ctx.active()) return;
  ctx.requests.set(name, action);
  ctx.render();
  try {
    await (action === "update" ? api("app-update", {name}) : api("app-control", {name, action}));
    if (ctx.active()) notify(verbs[action] + " queued for " + label + ".");
  } catch (error) {
    notify(error.message, true);
  } finally {
    ctx.requests.delete(name);
    ctx.refresh();
  }
}

function controls(ctx, app, full = false, close) {
  const lifecycle = app.stopped && !app.failed ? "start" : "stop";
  const actions = full ? ["start", "stop", "restart", "update"] : ["update", "restart", lifecycle];
  const group = div("controls", actions.map(action => {
    const available = ctx.status.units[app.units[action]]?.LoadState === "loaded";
    const reason = shutdownActive(ctx.poweroff?.phase) ? "The appliance is shutting down" :
      app.report?.usb_paused && action !== "stop" ? "Reconnect the USB mirror first" :
      action === "update" && app.isFleet && !app.units.update ? "Fleet uses a local image" :
      !available ? "Service unavailable" : app.pending ? "An action is running" :
      action === "update" && (app.stopped || (app.isFleet && !app.healthy)) ? "Start the application first" :
      action === "start" && app.healthy ? "Already running" : action === "stop" && app.stopped && !app.failed ? "Already stopped" : "";
    const title = verbs[action] + " · " + app.label;
    return btn(full ? verbs[action] : null, glyphs[action], () => {
      close?.();
      runAction(ctx, app, action);
    }, (full ? "" : "icon-btn ") + action, {disabled: !!reason, title: reason || title, "aria-label": title});
  }));
  if (!full) group.append(tool("Manage " + app.label, "settings", () => manage(ctx, app, !app.isFleet || !!app.units.update)));
  return group;
}

export function appTable(ctx, list) {
  if (!list.length) return div("empty", icon("boxes", 27), "No matching applications.");
  return div("app-table", div("app-row columns", "Application", el("span", "", "Status"),
    el("span", "last-check", "Last check"), el("span", "align-right", "Controls")),
    list.map(app => {
      const show = () => manage(ctx, app);
      const open = app.href && link(app.href, icon("arrow-up-right", 16));
      if (open) {
        open.title = open.ariaLabel = app.isFleet ? "Open client dashboard" : "Open " + app.label;
        open.className = "open-app";
      }
      return div("app-row", div("app-name", el("button", {type: "button", class: "text-btn", onclick: show,
        "aria-label": "Details for " + app.label}, identity(app)), open),
        div("state", app.failed ? el("a", {href: appDiagnosticLink(app.name)}, badge(app.state, app.tone)) : badge(app.state, app.tone),
          app.report?.settings_pending && hint("Settings pending"),
          app.report?.setup?.status === "error" ? el("a", {href: appDiagnosticLink(app.name), class: "bad-text"},
            "Setup failed") : app.report?.setup?.status === "waiting" && hint("Setup waiting")),
        el("div", {class: "last-check", title: app.last && date(app.last.time)},
          app.last && ago(app.last.time), app.outcome === "Check failed" ?
            el("a", {href: appDiagnosticLink(app.name), class: "bad-text"}, app.outcome) : el("span", "muted", app.outcome)),
        controls(ctx, app));
    }));
}

export function appsPage(ctx, list) {
  const search = input("search", ctx.query, {type: "search", placeholder: "Find an application", "aria-label": "Find an application"});
  const filter = select("status", {all: "All statuses", healthy: "Healthy", stopped: "Stopped", issues: "Needs attention"},
    ctx.filter, {"aria-label": "Filter applications"});
  const table = div("");
  function apply() {
    ctx.query = search.value;
    ctx.filter = filter.value;
    const query = ctx.query.trim().toLowerCase();
    const matches = list.filter(app => {
      if (![app.name, app.label, app.info.image].join(" ").toLowerCase().includes(query)) return false;
      if (ctx.filter === "issues") return app.needsAttention;
      if (ctx.filter === "healthy") return app.tone === "good";
      if (ctx.filter === "stopped") return app.stopped;
      return true;
    });
    table.replaceChildren(appTable(ctx, matches));
  }
  search.oninput = filter.onchange = apply;
  apply();
  return div("card", div("toolbar", div("search", icon("search", 17), search), filter), table);
}

function overview(ctx, app, close) {
  const {info, report} = app;
  const faults = Object.entries(ctx.status.report?.faults || {}).filter(([key]) => key.startsWith(app.name + ":"));
  return div("stack", controls(ctx, app, true, close),
    app.failed && alert("The last service action failed. Check the journal for details."),
    app.report?.settings_pending && alert("The controller has not applied the saved settings yet."),
    faults.map(([key, error]) => alert(key + " · " + error)),
    el("dl", "details", detail("Application ID", app.name), detail("Image", info.image || "Local image"),
      detail("Network", info.network), info.ports && detail("Port mappings", info.ports.join(", ") || "None"),
      info.health && detail("Health check", info.health.url || "TCP " + info.health.port),
      info.data_path && detail("Data mount", info.data_path), info.bulk_pool && detail("Bulk storage", info.bulk_pool.toUpperCase()),
      info.media && Object.entries(info.media).filter(([, dir]) => dir).map(([pool, dir]) => detail(pool.toUpperCase() + " library", dir)),
      info.transmission && detail("Downloads", info.transmission),
      (!app.isFleet || info.image) && detail("Auto-update", info.auto_update ? "Enabled" : "Disabled"),
      detail("Update check", [app.outcome, app.last && date(app.last.time)].filter(Boolean).join(" · "))),
    report?.setup && setupProgress(report.setup),
    report && ["active", "pending", "previous"].filter(key => report[key]).map(key =>
      el("details", "disclosure", el("summary", "", key[0].toUpperCase() + key.slice(1) + " generation"),
        el("pre", "", JSON.stringify(report[key], null, 2)))));
}

function manage(ctx, app, settings = false) {
  const {dialog, body, close} = modal(app.label, "drawer");
  const panel = div("tab-content");
  const tabs = div("tabs");
  const settingsForm = (!app.isFleet || app.units.update) && editor(ctx, app, close);
  function choose(title) {
    for (const button of tabs.children) button.setAttribute("aria-pressed", String(button.textContent === title));
    if (title === "Overview") panel.replaceChildren(overview(ctx, app, close));
    if (title === "Settings") panel.replaceChildren(settingsForm);
    if (title === "Journal") readings(panel, "app-journal", app.name);
  }
  for (const title of settingsForm ? ["Overview", "Settings", "Journal"] : ["Overview", "Journal"]) {
    tabs.append(btn(title, null, () => choose(title)));
  }
  body.append(div("between", identity(app), badge(app.state, app.tone)), tabs, panel);
  choose(settings ? "Settings" : "Overview");
  dialog.querySelector(".tabs [aria-pressed=true]").focus();
}

export function addApplication(ctx) {
  const {body, close} = modal("Add application", "drawer");
  body.append(hint("Deploy a container on the bridge network. Home Stack manages its data directory, health checks and updates."),
    editor(ctx, null, close));
}

function variables(existing) {
  const rows = div("env-rows");
  const changes = new Map();
  function row(key) {
    const name = input(null, key, {placeholder: "NAME", required: true, pattern: "[A-Za-z_][A-Za-z0-9_]*",
      readonly: !!key, "aria-label": "Variable name"});
    const value = input(null, null, {type: "password", autocomplete: "new-password",
      placeholder: key ? "Unchanged" : "Value", "aria-label": "Value for " + (key || "new variable")});
    const item = div("env-row", name, value, tool("Remove variable", "trash-2", () => {
      if (key) changes.set(key, null);
      item.remove();
    }));
    rows.append(item);
    if (!key) name.focus();
  }
  existing.forEach(row);
  return {
    node: div("stack small", div("between", el("h3", "", "Environment"), btn("Add variable", "plus", () => row(), "quiet")),
      existing.length > 0 && hint("Stored values stay private. Type a new value to replace one or remove its row to unset it."), rows),
    read() {
      const names = new Set();
      const edits = new Map(changes);
      for (const item of rows.children) {
        const [name, value] = item.querySelectorAll("input");
        if (names.has(name.value)) throw new Error("Each variable needs a unique name.");
        names.add(name.value);
        if (!name.readOnly || value.value) edits.set(name.value, value.value);
      }
      return Object.fromEntries(edits);
    },
  };
}

function editor(ctx, app, close) {
  const info = app?.info;
  const editable = key => !info || info.editable.includes(key);
  const form = el("form", "stack editor");
  if (!info) form.append(field("Application ID", input("id", "", {placeholder: "my-app", required: true, maxlength: 40,
    pattern: "[a-z][a-z0-9\\-]{0,39}"}), "Use lowercase letters, numbers and hyphens. Start with a letter."));
  if (editable("image")) {
    const health = info?.health;
    const url = health?.url && new URL(health.url);
    const kind = select("protocol", {http: "HTTP", https: "HTTPS", tcp: "TCP"}, url ? url.protocol.slice(0, -1) : health?.kind || "http");
    const path = field("Health path", input("path", url ? url.pathname + url.search : "/", {pattern: "/.*", required: true}));
    kind.onchange = () => {
      path.hidden = path.querySelector("input").disabled = kind.value === "tcp";
    };
    kind.onchange();
    form.append(field("Container image", input("image", info?.image, {required: true, placeholder: "docker.io/library/nginx:stable"}),
      "Use a trusted registry and an image built for this appliance."),
      field("Port mappings", input("ports", info?.ports.join(", "), {required: true, placeholder: "8088:80/tcp"}),
        "Host port, container port and protocol, e.g. 8088:80/tcp. Separate mappings with commas."),
      div("pair", field("Health check", kind), field("Host TCP port", input("port", health?.port ||
        (url && (url.port || (kind.value === "https" ? 443 : 80))), {type: "number", required: true, min: 1, max: 65535, placeholder: "8088"}))),
      path, field("Container data path", input("data", info?.data_path || "/data", {required: true, pattern: "/.+"}),
        "Mount the managed data directory here inside the container."));
    if (!info && ctx.status.pools.length) form.append(field("Additional bulk storage",
      select("pool", Object.fromEntries([["", "None"], ...ctx.status.pools.map(p => [p, p.toUpperCase()])]), ""),
      "The selected pool mounts at /bulk. Changing pools later requires a data migration."));
  }
  if (info?.dns) {
    const dns = info.dns;
    form.append(el("h3", "", "Pi-hole environment"),
      field("Upstream DNS servers", input("dns", dns.upstream_dns.join(", "), {required: true}), "Separate IPv4 addresses with commas."),
      div("pair", field("Cache optimizer (s)", input("cache", dns.cache_optimizer, {type: "number", min: -1, max: 86400, required: true})),
        field("Web session (s)", input("timeout", dns.web_session_timeout, {type: "number", min: 1, max: 31536000, required: true}))),
      check("dnssec", "Validate DNSSEC", dns.dnssec), check("domain", "Require a domain for forwarded queries", dns.domain_needed));
  }
  if (info?.media && ctx.status.pools.length) {
    form.append(el("h3", "", "Read-only media mounts"),
      hint("Choose existing directories relative to each pool, outside apps/. Clear a field to unmount it."));
    for (const pool of ctx.status.pools) {
      form.append(field(pool.toUpperCase() + " directory", input("media-" + pool, info.media[pool], {placeholder: "Media/Movies"})));
    }
  }
  const env = editable("environment") && variables(info?.environment || []);
  const error = div("");
  const submit = btn(info ? "Save settings" : "Deploy application", info ? "save" : "plus", null, "primary",
    {type: "submit", disabled: !!app?.pending});
  form.append(env && env.node, check("auto", "Include in scheduled updates", info?.auto_update ?? true),
    app?.pending ? alert("Wait for the current operation to finish and reopen settings.") :
      hint(app?.isFleet ? "Scheduled updates restart Fleet only when a new image is ready to install." :
        app && !env && !editable("image") ? "Home Stack manages this preset’s runtime settings during provisioning." :
        app?.stopped ? "Settings will take effect on start. Check for updates after starting to pull a changed image." :
        info ? "Changes to the container environment or mounts restart the application. Save image changes separately to queue an update." :
        "Published ports may be reachable from your network. Only deploy software you trust."),
    error, div("actions end", btn("Cancel", null, close), submit));
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const data = new FormData(form);
    const get = key => data.get(key)?.trim();
    const split = key => get(key).split(",").map(value => value.trim());
    const name = info?.name || get("id");
    const changes = {auto_update: data.has("auto")};
    try {
      if (env) changes.environment = env.read();
      if (info?.media) {
        changes.media = Object.fromEntries(ctx.status.pools.map(pool => [pool, get("media-" + pool) || null]));
      }
      if (info?.dns) changes.dns = {upstream_dns: split("dns"), cache_optimizer: Number(get("cache")),
        web_session_timeout: Number(get("timeout")), dnssec: data.has("dnssec"), domain_needed: data.has("domain")};
      if (editable("image")) {
        const protocol = get("protocol"), port = Number(get("port"));
        changes.image = get("image");
        changes.data_path = get("data");
        changes.ports = split("ports");
        changes.health = protocol === "tcp" ? {kind: "tcp", port} :
          {kind: "http", url: protocol + "://127.0.0.1:" + port + get("path")};
        if (info?.health.url && changes.health.url && new URL(info.health.url).href === new URL(changes.health.url).href) {
          delete changes.health;
        }
        if (!info) changes.bulk_pool = get("pool") || null;
      }
      submit.disabled = true;
      const saved = await api("app-save", {name, revision: info?.revision ?? null, changes});
      if (!ctx.active()) return;
      close();
      notify(saved.warning || (!saved.saved ? "No changes to save." : saved.pending ? "Saved for the next start." :
        saved.job ? name + " saved. " + verbs[saved.job] + " queued." : "Settings saved."), !!saved.warning);
      ctx.refresh();
    } catch (failure) {
      error.replaceChildren(alert(failure.message));
      submit.disabled = false;
      error.scrollIntoView({block: "nearest"});
    }
  };
  return form;
}
