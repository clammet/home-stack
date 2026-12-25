import {ago, alert, api, badge, btn, busy, card, confirmAction, date, div, el, hint, icon, input,
  modal, notify, readings, shutdownActive, tool} from "./ui.js";
import {addApplication, appDiagnosticLink, applications, appsPage, appTable, setupProgress} from "./apps.js";
import {accessPage, refreshAccess} from "./access.js";

const root = document.querySelector("#root");
const brand = () => div("brand", div("brand-mark", icon("layers", 25)), "Home Stack");
let current;

function signIn(session, message) {
  clearTimeout(current?.timer);
  clearTimeout(current?.accessTimer);
  clearTimeout(current?.runtimeTimer);
  clearTimeout(current?.poweroffTimer);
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
  const known = list.filter(a => a.healthy != null || a.stopped || a.failed).length;
  const unknown = list.length - known;
  return div("metrics",
    metric("Applications", known || !list.length ? [up, el("span", "", " / " + list.length)] : null,
      unknown ? unknown + " awaiting health readings" : !known ? "No applications" :
        up === known ? "All healthy" : (known - up) + " not healthy", "boxes", "teal",
      known && !unknown ? up * 100 / known : null),
    metric("CPU usage", cpu == null ? null : cpu + "%", cores && cores + " logical cores", "cpu", "blue", cpu),
    metric("Memory", memory && percent(memory) + "%", memory && bytes(memory.used) + " of " + bytes(memory.total), "memory-stick", "purple", percent(memory)),
    metric("Uptime", seconds != null ? uptime(seconds) : null, today && "Since " + today, "clock-3", "amber"));
}

function storage(ctx) {
  const {status} = ctx;
  const disks = status.resources.disks;
  const items = ["system", ...status.pools].map(name => {
    const disk = disks[name];
    const state = status.report?.storage[name];
    const label = {system: "System disk", nvme: "NVMe bulk", usb: "USB mirror"}[name];
    const usage = percent(disk);
    return div("disk", div("between", div("inline", icon(name === "system" ? "hard-drive" : "database", 16),
      el("strong", "", label)), div("inline", disk && el("span", "", usage + "%"),
        name === "usb" && status.actions["usb-eject"] && !status.report?.usb_state && jobButton(ctx, "usb-eject", true))),
    disk ? [el("progress", {max: disk.total, value: disk.used, class: usage >= 90 ? "high" : "", "aria-label": label}),
      hint(bytes(disk.used) + " used of " + bytes(disk.total)), state && state !== "mounted" && hint(state)] :
      hint(state && state !== "mounted" ? state : "Capacity unavailable"));
  });
  return card("Storage", div("pad stack", items),
    el("a", {href: "#diagnostics/host", "aria-label": "Host and disk diagnostics"}, icon("arrow-up-right")));
}

const storageStatuses = {
  healthy: ["Healthy", "good"], failed: ["Failed", "bad"], warning: ["Warning", "warn"],
  degraded: ["Degraded", "bad"], unavailable: ["Unavailable", "warn"], standby: ["Standby", ""],
};

function storageHealthMessages(health) {
  return [health?.error, health?.stale && "Storage health readings are stale."].filter(Boolean);
}

function storageHealth(status, detailed = false) {
  const health = status.storage_health;
  if (!health || health.pending) return hint("Waiting for storage health readings.");
  const drives = health?.drives || [];
  const arrays = health?.arrays || [];
  function row(reading, title, details) {
    const [label, tone] = storageStatuses[reading.status] || storageStatuses.unavailable;
    return div("disk", div("between wrap", el("strong", "", title), badge(label, health.stale ? "" : tone)),
      details.length > 0 && hint(details.join(" · ")),
      reading.issues.map(message => hint(message)));
  }
  return div("stack small", storageHealthMessages(health).map(message => alert(message)),
    health?.checked_at && [
      drives.map(drive => row(drive, drive.model || drive.device, [
        (detailed || drive.slot != null) && drive.model && drive.device,
        drive.slot != null && `JMS56x slot ${drive.slot}`,
        detailed && drive.configured_device && drive.configured_device !== drive.device && drive.configured_device,
        detailed && drive.serial && `Serial ${drive.serial}`,
        drive.temperature != null && `${drive.temperature} °C`,
        detailed && drive.attribute_check && "Health based on SMART attributes",
      ].filter(Boolean))),
      !drives.length && !health.error && hint("No SMART disks detected."),
      arrays.map(array => row(array, array.name, [array.level, array.detail, array.scrub && `Scrub ${array.scrub}`].filter(Boolean))),
      health.usb_ejected && hint("USB mirror checks are paused until reconnection."),
      !health.usb_ejected && !arrays.length && detailed && hint("No Home Stack USB mirror or Linux MD array detected."),
      detailed && hint("Checked " + date(health.checked_at)),
    ]);
}

function storageProblems(status) {
  const health = status.storage_health;
  return [...storageHealthMessages(health), ...[...(health?.drives || []), ...(health?.arrays || [])]
    .filter(reading => reading.issues.length).map(reading => {
      const name = reading.name || (reading.slot == null ? reading.device : `${reading.device} slot ${reading.slot}`);
      return `${name} · ${reading.issues.join(" · ")}`;
    })];
}

function recordedFaults(status) {
  const items = Object.entries(status.report?.faults || {});
  for (const [pool, state] of Object.entries(status.report?.storage || {})) {
    if (pool === "usb" && ["ejected", "disconnected", "reconnecting"].includes(status.report.usb_state)) continue;
    if (state !== "mounted" && !items.some(([name]) => name === "storage:" + pool)) items.push(["storage:" + pool, state]);
  }
  return items;
}

function faultDetails(items, list) {
  return items.map(([name, text]) => {
    const app = list.find(app => name.startsWith(app.name + ":"));
    return el("p", "", el("strong", "", app ? el("a", {href: appDiagnosticLink(app.name)}, name) : name), " · ", text);
  });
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
  "usb-eject": ["Eject USB mirror", "Stop apps that use the mirror and unmount both disks. Wait for confirmation before unplugging.", "hard-drive"],
  "usb-scrub": ["Scrub USB mirror", "Check both members of the mirror for data errors.", "database"],
  poweroff: ["Appliance shutdown"],
};

const maintenanceRunning = state => ["activating", "active", "deactivating", "reloading"].includes(state?.ActiveState);
const jobDiagnosticLink = key => "#diagnostics/job/" + key;

function jobStatus(state) {
  if (state?.LoadState !== "loaded") return ["Unavailable", ""];
  if (maintenanceRunning(state)) return ["Running", "info"];
  if (busy(state)) return ["Queued", "info"];
  return state.ActiveState === "failed" ? ["Failed", "bad"] : ["Idle", ""];
}

function unitOutcome(state) {
  return [
    state?.Result && state.Result !== "success" && state.Result,
    state?.ExecMainCode === "1" && "Exit status " + state.ExecMainStatus,
    ["2", "3"].includes(state?.ExecMainCode) && "Signal " + state.ExecMainStatus,
  ].filter(Boolean).join(" · ");
}

function jobButton(ctx, key, compact = false) {
  const {units, actions, report} = ctx.status;
  const [title, description] = jobs[key];
  const eject = key === "usb-eject";
  const unit = units[actions[key]];
  const usbBusy = ["usb-scrub", "usb-eject"].some(id => busy(units[actions[id]]));
  const disabled = unit?.LoadState !== "loaded" || busy(unit) || maintenanceRunning(unit) ||
    shutdownActive(ctx.poweroff?.phase) || (key.startsWith("usb-") && (usbBusy || !!report?.usb_state)) ||
    (eject && (!!ctx.error || !report?.mounted?.usb));
  return btn(eject ? "Eject" : "Run", eject ? null : "play", async event => {
    const button = event.currentTarget;
    const apps = eject ? Object.keys(report.apps).filter(name => report.apps[name].uses_usb && !report.apps[name].stopped) : [];
    const message = apps.length ? "Home Stack will pause " + apps.join(", ") +
      " and unmount the mirror. Wait for confirmation before unplugging both disks." : description;
    if (!await confirmAction(title + "?", message, eject ? "Eject" : "Run now")) return;
    button.disabled = true;
    try {
      await api("action", {name: key});
      notify(title + " queued.");
      ctx.refresh();
    } catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  }, compact ? "quiet" : "", {disabled, "aria-label": title});
}

function usbNotice(ctx) {
  const {actions, units, report} = ctx.status;
  const job = units[actions["usb-eject"]];
  const state = report?.usb_state;
  if (busy(job) || maintenanceRunning(job)) return alert("Ejecting USB mirror. Keep both disks connected.", "info");
  if (job?.ActiveState === "failed") return alert(div("inline wrap", "Eject failed. Do not unplug the USB mirror.",
    el("a", {href: jobDiagnosticLink("usb-eject")}, "View journal")));
  if (!state || ctx.error || shutdownActive(ctx.poweroff?.phase)) return null;
  if (state === "in-use") return alert(report.storage.usb);
  if (state === "ejected") return alert("USB mirror unmounted. Safe to unplug both disks.", "info");
  if (state === "disconnected") return alert("USB mirror disconnected. Apps will resume when both disks return.", "info");
  return alert(div("inline wrap", "USB detected. The next recovery run will check the mirror.",
    el("a", {href: "#maintenance"}, "Open Maintenance")), "info");
}

function maintenanceNotice(status) {
  const running = Object.entries(status.actions)
    .filter(([key, unit]) => key !== "usb-eject" && maintenanceRunning(status.units[unit]))
    .map(([key]) => jobs[key][0]);
  if (!running.length) return null;
  return alert(div("inline wrap", "Running " + running.join(", ") + ".",
    el("a", {href: "#maintenance", title: "Open Maintenance", "aria-label": "Open Maintenance"}, icon("arrow-right", 16))), "info");
}

const stopLabels = {pending: "Waiting", stopping: "Stopping", stopped: "Stopped", failed: "Stop failed"};

function poweroffNotice(ctx, list) {
  const {action, phase, apps, error} = ctx.poweroff || {};
  if (!phase || phase === "idle") return null;
  const restart = action === "restart";
  const message = {
    queued: restart ? "Restart queued." : "Power-off queued.",
    stopping: restart ? "Stopping applications before restart." : "Stopping applications before power-off.",
    "powering-off": "Applications stopped. Powering off the appliance…",
    restarting: "Applications stopped. Restarting the appliance…",
    failed: error,
  }[phase];
  return alert(div("stack small", el("p", {role: "status"}, message),
    ctx.poweroffDisconnected && hint("Dashboard connection lost. Showing the last shutdown reading."),
    Object.keys(apps).length > 0 && el("ul", "poweroff-progress", Object.entries(apps).map(([name, state]) =>
      el("li", "between", list.find(app => app.name === name)?.label || (name === "pxe-fleet.service" ? "PXE Fleet" : name),
        badge(stopLabels[state], state === "failed" ? "bad" : state === "stopping" ? "info" : "")))),
    phase === "failed" && el("a", {href: jobDiagnosticLink("poweroff")}, "Shutdown journal", icon("arrow-right", 15))),
  phase === "failed" ? "warning" : "info");
}

async function pollPoweroff(ctx) {
  if (!ctx.active() || ctx.poweroffPolling) return;
  clearTimeout(ctx.poweroffTimer);
  ctx.poweroffTimer = null;
  ctx.poweroffPolling = true;
  try {
    ctx.poweroff = await api("power");
    ctx.poweroffDisconnected = false;
  } catch {
    ctx.poweroffDisconnected = true;
  } finally {
    ctx.poweroffPolling = false;
    if (ctx.active()) {
      if (shutdownActive(ctx.poweroff?.phase)) {
        ctx.poweroffTimer = setTimeout(() => pollPoweroff(ctx), 1000);
      }
      ctx.render();
    }
  }
}

function powerMenu(ctx) {
  ctx.powerButton = tool("Power menu", "power", null, {disabled: true, popovertarget: "power-menu"});
  ctx.powerMenu = el("div", {id: "power-menu", popover: "auto", role: "group", "aria-label": "Appliance power"},
    btn("Power off", "power", () => requestPower(ctx, "poweroff")),
    btn("Restart", "rotate-cw", () => requestPower(ctx, "restart")));
  return [ctx.powerButton, ctx.powerMenu];
}

async function requestPower(ctx, action) {
  ctx.powerMenu.hidePopover();
  const label = action === "restart" ? "Restart" : "Power off";
  if (!await confirmAction(label + " the appliance?",
    `Home Stack will stop its applications before it ${action === "restart" ? "restarts" : "powers off"}.`,
    label, true) || !ctx.active() || ctx.powerButton.disabled) return;
  ctx.poweroffRequest = true;
  ctx.render();
  try {
    ctx.poweroff = await api("power", {action, confirm: true});
    if (ctx.active()) {
      pollPoweroff(ctx);
      ctx.refresh();
    }
  } catch (error) {
    if (ctx.active()) notify(error.message, true);
  } finally {
    ctx.poweroffRequest = false;
    ctx.render();
  }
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
    const [label, tone] = jobStatus(state);
    return div("row", div("inline", div("app-icon blue", icon(glyph)), div("", el("strong", "", title), hint(description))),
      div("actions", el("a", {href: jobDiagnosticLink(key), "aria-label": title + " diagnostics · " + label}, badge(label, tone)),
        jobButton(ctx, key)));
  }))));
}

const diagnosticChecks = {
  host: ["Host and disks", "hard-drive"], containers: ["Containers", "boxes"], network: ["Network", "network"],
  timers: ["Timers", "timer"], journal: ["Maintenance journal", "scroll-text"],
};

function diagnosticProblems(ctx, list) {
  const {status} = ctx;
  const failed = Object.entries(status.actions).filter(([, unit]) => status.units[unit]?.ActiveState === "failed");
  const apps = list.filter(app => app.needsAttention);
  const faults = recordedFaults(status);
  const storageIssues = storageProblems(status);
  if (!failed.length && !apps.length && !faults.length && !storageIssues.length) {
    return hint(status.report ? "No current problems reported." : "Waiting for the controller status report.");
  }
  return div("stack",
    failed.length > 0 && div("stack small", el("h3", "", "Failed maintenance jobs"), failed.map(([key, unit]) => {
      const state = status.units[unit];
      const record = status.report?.maintenance?.[key];
      const causes = record?.invocation && record.invocation === state.InvocationID ?
        Object.values(record.failures) : [];
      return div("diagnostic-item",
        el("a", {href: jobDiagnosticLink(key)}, jobs[key][0], icon("arrow-right", 15)),
        hint(causes[0] || unitOutcome(state) || state.SubState));
    })),
    apps.length > 0 && div("stack small", el("h3", "", "Applications needing attention"), apps.map(app =>
      div("diagnostic-item", el("a", {href: appDiagnosticLink(app.name)}, app.label, icon("arrow-right", 15)),
        hint([app.state, app.outcome === "Check failed" && app.outcome,
          app.report?.setup?.status === "error" && "Setup failed"].filter(Boolean).join(" · "))))),
    faults.length > 0 && div("stack small", el("h3", "", "Current recorded faults"), faultDetails(faults, list)),
    storageIssues.length > 0 && div("diagnostic-item",
      el("a", {href: "#diagnostics/host"}, "Storage issues", icon("arrow-right", 15)),
      storageIssues.map(message => hint(message))));
}

function jobDiagnostic(status, key, list) {
  const unit = key === "poweroff" ? "home-stack-poweroff.service" : status.actions[key];
  const state = status.units[unit];
  const [label, tone] = jobStatus(state);
  const outcome = unitOutcome(state);
  const record = status.report?.maintenance?.[key];
  const matches = record?.invocation && record.invocation === state?.InvocationID;
  const faults = recordedFaults(status);
  return div("stack", div("stack small",
    div("between wrap", el("h3", "", jobs[key][0]), badge(label, tone)),
    hint([unit, outcome, state?.ExecMainExitTimestamp].filter(Boolean).join(" · "))),
    record && div("stack small",
      el("h3", "", matches ? "Controller result" : "Last saved controller result"),
      hint(date(record.time)),
      Object.keys(record.failures).length ? faultDetails(Object.entries(record.failures), list) :
        hint("The controller completed without errors.")),
    label === "Failed" && !matches && div("stack small",
      hint(status.report ? "There is no saved controller result for this attempt." : "The controller report is unavailable."),
      faults.length > 0 && el("h3", "", "Current recorded faults"), faultDetails(faults, list)));
}

function appDiagnostic(ctx, app) {
  const {report, units} = app;
  const evidence = [...new Set(Object.values(units).filter(Boolean))].map(unit => {
    const state = ctx.status.units[unit];
    return state?.ActiveState === "failed" && hint([unit, unitOutcome(state), state.ExecMainExitTimestamp].filter(Boolean).join(" · "));
  });
  return div("stack", div("between wrap", el("h3", "", app.label), badge(app.state, app.tone)),
    hint(["Image check", app.outcome, app.last && date(app.last.time)].filter(Boolean).join(" · ")),
    evidence, report?.setup && setupProgress(report.setup),
    recordedFaults(ctx.status).filter(([key]) => key.startsWith(app.name + ":"))
      .map(([key, message]) => alert(key + " · " + message)));
}

function diagnostics(ctx, list) {
  const [view, key] = ctx.diagnostic;
  const app = view === "app" && list.find(a => a.name === key);
  const job = view === "job" && (key === "poweroff" || Object.hasOwn(ctx.status.actions, key));
  const check = Object.hasOwn(diagnosticChecks, view);
  const selected = check ? view : "";
  const options = div("diagnostic-options", Object.entries({problems: ["Problems", "triangle-alert"], ...diagnosticChecks})
    .map(([id, [name, glyph]]) => el("a", {class: "btn", href: id === "problems" ? "#diagnostics" : "#diagnostics/" + id,
      "aria-current": (selected || "problems") === id ? "page" : null}, icon(glyph, 16), name)));
  const summary = div("diagnostic-summary");
  ctx.updateDiagnostic = nextList => {
    const nextApp = app && nextList.find(a => a.name === key);
    const content = view === "host" ? div("stack small", el("h3", "", "Drive and RAID health"), storageHealth(ctx.status, true)) :
      check ? null : job ? jobDiagnostic(ctx.status, key, nextList) :
      nextApp ? appDiagnostic(ctx, nextApp) : diagnosticProblems(ctx, nextList);
    if (content && !summary.firstChild?.isEqualNode(content)) summary.replaceChildren(content);
  };
  ctx.updateDiagnostic(list);
  const results = div("diagnostic-results");
  const run = check ? () => readings(results, "diagnostic", view) : job ? () => readings(results, "diagnostic", "job-" + key) :
    app ? () => readings(results, "app-journal", app.name) : null;
  run?.();
  return card("Appliance diagnostics", div("pad stack", options, summary,
    (job || app) && el("h3", "", "Journal for this boot"), run && results),
    run && btn(check ? "Run again" : "Reload journal", "refresh-cw", run));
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
  const shuttingDown = ctx.poweroffRequest || shutdownActive(ctx.poweroff?.phase);
  if (ctx.powerButton) {
    ctx.powerButton.disabled = !ctx.poweroff?.available || shuttingDown || !!ctx.error;
    if (ctx.powerButton.disabled && ctx.powerMenu.matches(":popover-open")) ctx.powerMenu.hidePopover();
  }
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
  const add = btn("Add application", "plus", () => addApplication(ctx), "primary", {disabled: shuttingDown});
  const faults = recordedFaults(status);
  const problems = faults.length > 0 && div("faults",
    div("between", div("inline", icon("triangle-alert"), el("strong", "", "Recorded faults")),
      el("a", {href: "#diagnostics"}, "Diagnostics", icon("arrow-right", 15))),
    faultDetails(faults, list));
  const issues = faults.length > 0 || storageProblems(status).length > 0 || list.some(a => a.needsAttention) ||
    Object.values(status.actions).some(unit => status.units[unit]?.ActiveState === "failed");
  const allHealthy = status.report && !status.storage_health?.pending && !ctx.error && !shuttingDown && list.every(a => a.tone === "good");
  const indicator = issues ? el("a", {href: "#diagnostics"}, badge("Needs attention", "bad")) :
    allHealthy ? badge("All systems operational", "good") : null;
  const top = div("page-title", div("inline wrap", heading, page === "overview" && indicator),
    ["overview", "applications"].includes(page) && add);
  const notices = [poweroffNotice(ctx, list), usbNotice(ctx), ctx.error && !shuttingDown && alert(ctx.error), maintenanceNotice(status),
    status.message && alert(status.message, "info"),
    ["overview", "applications"].includes(page) && problems].filter(Boolean);
  if (page === "diagnostics" && ctx.updateDiagnostic) {
    main.querySelector(".notices").replaceChildren(...notices);
    ctx.updateDiagnostic(list);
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
        div("stack rail", storage(ctx),
          card("Drive and RAID health", div("pad", storageHealth(status)),
            el("a", {href: "#diagnostics/host", "aria-label": "Drive and RAID details"}, icon("arrow-up-right"))),
          activity(ctx))));
      break;
    case "applications": items.push(appsPage(ctx, list)); break;
    case "access": items.push(accessPage(ctx)); break;
    case "maintenance": items.push(maintenance(ctx)); break;
    case "diagnostics": items.push(diagnostics(ctx, list)); break;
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
    if (!ctx.poweroffPolling && !ctx.poweroffTimer && !ctx.poweroffRequest) {
      ctx.poweroff = ctx.status.poweroff;
      if (shutdownActive(ctx.poweroff?.phase)) pollPoweroff(ctx);
    }
    ctx.updated = new Date();
    ctx.error = null;
  } catch (error) {
    ctx.error = error.message + (ctx.status ? " Showing the last successful reading." : "");
  } finally {
    ctx.loading = false;
    if (ctx.active()) {
      ctx.render();
      const working = ctx.status && (!ctx.status.report || shutdownActive(ctx.poweroff?.phase) || Object.values(ctx.status.units).some(busy) ||
        Object.values(ctx.status.actions).some(unit => maintenanceRunning(ctx.status.units[unit])));
      const delay = ctx.refreshAgain ? 100 : working ? 4000 : 30000;
      ctx.refreshAgain = false;
      ctx.timer = setTimeout(() => { if (!document.hidden) refresh(ctx); }, delay);
    }
  }
}

function navigate(ctx) {
  if (!ctx || !ctx.active()) return;
  const [name, ...diagnostic] = location.hash.slice(1).split("/");
  ctx.page = ctx.session.setup ? "access" :
    Object.hasOwn(pages, name) && (name !== "access" || ctx.session.proxy) ? name : "overview";
  ctx.diagnostic = diagnostic;
  ctx.updateDiagnostic = null;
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
    div("inline", ctx.checked, ctx.refreshButton, !session.setup && powerMenu(ctx)));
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
