"use strict";

const byId = id => document.getElementById(id);
const passkeyButton = byId("passkey");
const refreshButton = byId("refresh");
let setupOnly = false;
let hasProxy = false;
let hasFleetDashboard = false;
let needsEnrollmentCode = false;
let gateway;
let certificateTimer;
let appStatusTimer;
let runtimeTimer;
let runtimeStatus;
let runtimeRequest = false;
const appRequests = new Map();
const fleetUnit = "pxe-fleet.service";
const diagnosticButtons = [...byId("diagnostic-buttons").querySelectorAll("button")];
const actions = {
  "reconcile": ["Reconcile apps", "Run the recovery and configuration checks now?"],
  "update": ["Update containers", "Check for container updates now? Apps can briefly go offline."],
  "os-update": ["Update MicroOS", "Check for MicroOS updates now? The Pi may reboot."],
  "usb-scrub": ["Scrub USB mirror", "Check both members of the USB mirror now? This can take a while."],
};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function message(id, text) {
  const node = byId(id);
  node.textContent = text || "";
  node.hidden = !text;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const result = await response.json();
  if (response.status === 401) showSignIn(true);
  if (!response.ok) throw new Error(result.error || "The request failed.");
  return result;
}

function showSignIn(registered) {
  clearTimeout(certificateTimer);
  clearTimeout(appStatusTimer);
  clearTimeout(runtimeTimer);
  runtimeStatus = null;
  gateway = null;
  byId("dashboard").hidden = true;
  byId("account").hidden = true;
  byId("sign-in").hidden = false;
  for (const id of ["applications", "faults", "storage", "maintenance", "diagnostics", "certificate", "routes",
    "service-routes", "target", "setup-code"]) byId(id).replaceChildren();
  byId("enrollment").hidden = registered || !needsEnrollmentCode;
  byId("code").value = "";
  message("app-message");
  message("maintenance-message");
  message("runtime-update-message");
  byId("auth-heading").textContent = registered ? "Sign in to Home Stack" : "Set up your passkey";
  byId("auth-description").textContent = registered
    ? "Use the passkey you registered for this dashboard."
    : "Register a passkey for the dashboard owner.";
  passkeyButton.textContent = registered ? "Sign in with passkey" : "Register passkey";
  passkeyButton.hidden = false;
  passkeyButton.disabled = !(window.isSecureContext && window.PublicKeyCredential?.parseCreationOptionsFromJSON
    && window.PublicKeyCredential?.parseRequestOptionsFromJSON);
  if (passkeyButton.disabled) message("message", "Open this dashboard in a passkey-capable browser using HTTPS or localhost.");
}

function showDashboard() {
  byId("sign-in").hidden = true;
  byId("dashboard").hidden = false;
  byId("account").hidden = setupOnly;
  byId("proxy").hidden = !hasProxy;
  byId("setup").hidden = !setupOnly;
  byId("public").hidden = true;
  byId("service-access").hidden = true;
  for (const id of ["overview", "maintenance-panel", "diagnostics-panel"]) byId(id).hidden = setupOnly;
  if (setupOnly) byId("hostname").textContent = "Local certificate setup";
  message("message");
  if (!setupOnly) refreshRuntimeUpdate();
  refresh();
}

passkeyButton.addEventListener("click", async () => {
  passkeyButton.disabled = true;
  message("message");
  try {
    const {flow, registering, publicKey} = await api("/api/passkey/begin", {code: byId("code").value.trim()});
    const credential = registering
      ? await navigator.credentials.create({publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(publicKey)})
      : await navigator.credentials.get({publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(publicKey)});
    const result = await api("/api/passkey/complete", {flow, credential: credential.toJSON()});
    if (result.authenticated) {
      showDashboard();
    } else {
      showSignIn(true);
      message("message", "Passkey registered. Sign in to continue.");
    }
  } catch (error) {
    message("message", error.name === "NotAllowedError" ? "The passkey request was cancelled or timed out." : error.message);
  } finally {
    passkeyButton.disabled = false;
  }
});

byId("logout").addEventListener("click", async () => {
  try {
    await api("/api/logout", {});
    showSignIn(true);
    message("message", "Signed out.");
  } catch (error) {
    message("overview-message", error.message);
  }
});

byId("export-auth").addEventListener("click", async () => {
  try {
    const settings = await api("/api/auth-export");
    const blob = new Blob([JSON.stringify(settings, null, 2) + "\n"], {type: "application/json"});
    const url = URL.createObjectURL(blob);
    const link = element("a");
    link.href = url;
    link.download = "dashboard-auth.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    message(byId("dashboard").hidden ? "message" : "overview-message", error.message);
  }
});

function list(id, entries, empty) {
  byId(id).replaceChildren(...(entries.length ? entries : [element("p", empty)]));
}

function badge(text, tone) {
  return element("span", text, "badge " + tone);
}

function unitBusy(state) {
  return Boolean(Number(state?.Job)) || ["activating", "deactivating", "reloading"].includes(state?.ActiveState);
}

function scheduleAppStatusRefresh() {
  clearTimeout(appStatusTimer);
  appStatusTimer = setTimeout(() => {
    if (refreshButton.disabled) scheduleAppStatusRefresh();
    else refresh({statusOnly: true});
  }, 4000);
}

async function requestAppAction(name, label, action, button) {
  if (appRequests.has(name)) return;
  const confirmation = {
    update: "Check for updates and install any available update for " + label + "? It may briefly go offline.",
    stop: "Stop " + label + "? It will stay stopped until you start it or reboot Home Stack.",
    restart: "Restart " + label + "? It may briefly go offline.",
  }[action];
  if (confirmation && !window.confirm(confirmation)) return;
  appRequests.set(name, action);
  const available = [...button.parentElement.querySelectorAll("button:not(:disabled)")];
  available.forEach(control => { control.disabled = true; });
  const text = button.textContent;
  button.textContent = "Queuing…";
  message("app-message");
  try {
    await (action === "update" ? api("/api/app-update", {name}) : api("/api/app-control", {name, action}));
    button.textContent = "Queued…";
  } catch (error) {
    available.forEach(control => { control.disabled = false; });
    button.textContent = text;
    if (!byId("dashboard").hidden) message("app-message", label + " · " + error.message);
  } finally {
    appRequests.delete(name);
    if (!byId("dashboard").hidden) scheduleAppStatusRefresh();
  }
}

function appEntry(name, app, url, controlUnits, updateUnit, units) {
  const fleet = name === fleetUnit;
  const label = fleet ? "PXE Fleet" : name;
  const fleetState = fleet ? units[fleetUnit] : null;
  const checking = updateUnit && (unitBusy(units[updateUnit]) || appRequests.get(name) === "update");
  const controlling = Object.values(controlUnits).some(unit => unitBusy(units[unit])) ||
    (appRequests.has(name) && appRequests.get(name) !== "update");
  const running = fleet ? fleetState?.ActiveState === "active" : app?.healthy;
  const stopped = fleet ? fleetState?.ActiveState === "inactive" : app?.stopped;
  const failedControls = Object.values(controlUnits).some(unit => units[unit]?.ActiveState === "failed");
  const row = element("article", undefined, "entry");
  const heading = element("div", undefined, "app-heading");
  const title = element("div");
  let state = ["Health unavailable", ""];
  if (controlling) state = ["Changing service state…", ""];
  else if (stopped && !failedControls) state = ["Stopped", ""];
  else if (running) state = fleet ? ["Controller running", "good"] : ["Healthy", "good"];
  else if (failedControls) state = ["Service action failed", "attention"];
  else if (app) state = app.active ? ["Unhealthy", "attention"] : ["No active deployment", "attention"];
  title.append(element("h3", label), badge(...state));
  const controls = element("div", undefined, "button-row");
  heading.append(title, controls);
  row.append(heading);
  if (url) {
    const link = element("a", fleet ? "Open client dashboard" : "Open");
    link.href = url;
    if (!fleet) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.setAttribute("aria-label", "Open " + label + " in a new tab");
    }
    controls.append(link);
  }
  const lifecycle = element("div", undefined, "button-row details");
  row.append(lifecycle);
  for (const [action, text] of Object.entries({start: "Start", stop: "Stop", restart: "Restart"})) {
    const button = element("button", text);
    button.type = "button";
    button.setAttribute("aria-label", text + " " + label);
    button.disabled = checking || controlling || units[controlUnits[action]]?.LoadState !== "loaded" ||
      (action === "start" && running) || (action === "stop" && stopped && !failedControls);
    button.addEventListener("click", () => requestAppAction(name, label, action, button));
    lifecycle.append(button);
  }
  if (failedControls && !controlling) {
    row.append(element("p", "A service action failed. See Maintenance journal.", "details attention"));
  }
  if (updateUnit) {
    const button = element("button", checking ? "Checking for updates…" : "Check for updates");
    button.type = "button";
    button.setAttribute("aria-label", "Check for updates for " + label);
    button.disabled = stopped || controlling || checking || units[updateUnit]?.LoadState !== "loaded";
    button.addEventListener("click", () => requestAppAction(name, label, "update", button));
    lifecycle.append(button);
  }
  if (updateUnit && !checking) {
    const last = app?.last_update;
    const result = {"updated": "Updated", "up-to-date": "Up to date", "failed": "Update check failed"}[last?.result];
    if (result) {
      const time = new Date(last.time * 1000).toLocaleString();
      row.append(element("p", result + " · " + time, last.result === "failed" ? "details attention" : "details"));
    }
    if (units[updateUnit]?.ActiveState === "failed" && last?.result !== "failed") {
      row.append(element("p", "Last manual update job failed. See Maintenance journal.", "details attention"));
    }
  }
  if (!app) return row;
  if (app.pending) row.append(element("p", "A deployment is pending.", "details"));
  if (app.setup) {
    row.append(element("p", "Home Assistant setup · " + app.setup.status, "details"));
    for (const item of [...(app.setup.errors || []), ...(app.setup.pending || [])]) {
      row.append(element("small", typeof item === "string" ? item : JSON.stringify(item)), element("br"));
    }
  }
  if (app.active || app.pending) {
    const details = element("details", undefined, "details");
    details.append(element("summary", "Image and generation details"),
      element("pre", JSON.stringify({active: app.active, pending: app.pending}, null, 2)));
    row.append(details);
  }
  return row;
}

function reportedEntry([name, status]) {
  const row = element("article", undefined, "entry");
  row.append(element("h3", name), element("p", status, status === "mounted" ? "good" : "attention"));
  return row;
}

function renderStatus(status) {
  const {report, units, app_links: links, app_updates: appUpdates, app_controls: appControls} = status;
  byId("hostname").textContent = status.hostname;
  byId("last-checked").textContent = "Checked at " + new Date().toLocaleTimeString();
  message("overview-message", status.message);
  const apps = Object.entries(appControls);
  const appLink = name => name === fleetUnit ? (hasFleetDashboard ? "/fleet/" : null) : links[name];
  list("applications", apps.map(([name, controls]) =>
    appEntry(name, report?.apps?.[name], appLink(name), controls, appUpdates[name], units)),
    "No applications configured.");
  if (apps.some(([name, controls]) =>
    [appUpdates[name], ...Object.values(controls)].some(unit => unitBusy(units[unit])))) scheduleAppStatusRefresh();
  list("faults", Object.entries(report?.faults || {}).map(reportedEntry),
    report ? "No recorded faults." : "Fault status unavailable.");
  list("storage", Object.entries(report?.storage || {}).map(reportedEntry),
    report ? "No bulk pools configured." : "Storage status unavailable.");
  const rows = Object.entries(status.actions);
  list("maintenance", rows.map(([key, unit]) => serviceEntry(key, unit, units[unit])), "No maintenance services found.");
}

function renderRuntimeUpdate() {
  const {current, latest, available, busy, installer, install} = runtimeStatus || {};
  const phase = install?.phase;
  const waiting = busy || phase === "rebooting";
  byId("runtime-version").textContent = runtimeStatus ? "Running " + (current || "a provisioned build") : "";
  byId("runtime-check").disabled = runtimeRequest || waiting;
  const button = byId("runtime-install");
  button.hidden = !available || !installer || waiting;
  button.disabled = runtimeRequest;
  const progress = {
    queued: "Queued Home Stack " + install?.tag + " for installation.",
    installing: "Installing Home Stack " + install?.tag + "…",
    staged: "Home Stack " + install?.tag + " is staged.",
    rebooting: "Home Stack " + install?.tag + " is staged. Sign in again after the reboot.",
  };
  const result = available ? "Home Stack " + latest + " is available."
    : latest ? "Home Stack is up to date." : "";
  message("runtime-update-message", install?.error ? [result, install.error].filter(Boolean).join(" ")
    : progress[phase] || result);
}

async function refreshRuntimeUpdate(body) {
  if (runtimeRequest || setupOnly || byId("dashboard").hidden) return;
  clearTimeout(runtimeTimer);
  runtimeRequest = true;
  renderRuntimeUpdate();
  if (body?.action === "check") message("runtime-update-message", "Checking for Home Stack updates…");
  let error;
  try {
    const status = await api("/api/runtime-update", body);
    if (!byId("dashboard").hidden) runtimeStatus = status;
  } catch (failure) {
    error = failure.message;
  } finally {
    runtimeRequest = false;
    if (!byId("dashboard").hidden) {
      renderRuntimeUpdate();
      if (error) message("runtime-update-message", error);
      if (runtimeStatus?.busy && runtimeStatus.install?.phase !== "rebooting") {
        runtimeTimer = setTimeout(refreshRuntimeUpdate, 3000);
      }
    }
  }
}

byId("runtime-check").addEventListener("click", () => refreshRuntimeUpdate({action: "check"}));
byId("runtime-install").addEventListener("click", () => {
  const tag = runtimeStatus?.latest;
  if (tag && window.confirm("Install Home Stack " + tag + " and reboot the appliance?")) {
    refreshRuntimeUpdate({action: "install", tag});
  }
});

function serviceEntry(key, unit, state) {
  const row = element("div", undefined, "entry service-row");
  const text = element("div");
  const [label, confirmation] = actions[key];
  const active = state?.ActiveState;
  let summary = "Status unavailable";
  if (state?.LoadState === "loaded") {
    summary = active === "inactive" ? (state.Result === "success" ? "Idle" : state.Result) : active;
  }
  const busy = unitBusy(state);
  text.append(element("h3", label), badge(summary, active === "failed" ? "attention" : busy ? "good" : ""));
  row.append(text);
  if (confirmation) {
    const button = element("button", "Run");
    button.type = "button";
    button.setAttribute("aria-label", label);
    button.disabled = busy || state?.LoadState !== "loaded";
    button.addEventListener("click", async () => {
      if (!window.confirm(confirmation)) return;
      button.disabled = true;
      message("maintenance-message", "Sending " + label.toLowerCase() + " request…");
      try {
        await api("/api/action", {name: key});
        message("maintenance-message", label + " queued.");
        await refresh();
      } catch (error) {
        message("maintenance-message", error.message);
      } finally {
        button.disabled = false;
      }
    });
    row.append(button);
  }
  return row;
}

function showRoutes() {
  const {routes, public_host: host, targets} = gateway;
  byId("public-heading").textContent = "Public routes on " + host;
  const select = byId("target");
  const selected = select.value;
  select.replaceChildren(...Object.entries(targets).map(([name, url]) => new Option(name + " · " + url, name)));
  if (Object.hasOwn(targets, selected)) select.value = selected;
  byId("add-route").hidden = !select.options.length;
  list("routes", routes.map((route, index) => {
    const row = element("div", undefined, "entry service-row");
    const text = element("div");
    const url = "https://" + host + route.prefix;
    const path = element(route.enabled ? "a" : "strong", route.prefix);
    if (route.enabled) path.href = url;
    text.append(path, " → " + route.target, element("p", route.strip ? "Strip prefix" : "Keep prefix"));
    const controls = element("div", undefined, "button-row");
    const toggle = element("button", route.enabled ? "Disable" : "Enable");
    toggle.setAttribute("aria-label", toggle.textContent + " " + route.prefix);
    toggle.onclick = () => {
      if (!route.enabled && !window.confirm("Publish " + route.target + " at " + url +
        "? Anyone on the internet can reach this app without a dashboard passkey.")) return;
      saveRoutes(routes.map((item, i) => i === index ? {...item, enabled: !item.enabled} : item));
    };
    const remove = element("button", "Remove");
    remove.onclick = () => {
      if (window.confirm("Remove the route for " + route.prefix + "?")) {
        saveRoutes(routes.filter((_, i) => i !== index));
      }
    };
    const state = gateway.current === false ? badge("Unconfirmed", "attention")
      : route.enabled ? badge("Public", "attention") : badge("Disabled", "");
    controls.append(state, toggle, remove);
    row.append(text, controls);
    return row;
  }), select.options.length ? "No routes configured." : "No eligible web applications.");
}

function showServiceAccess() {
  list("service-routes", Object.entries(gateway.services).map(([name, service]) => {
    const row = element("div", undefined, "entry service-row");
    const text = element("div");
    text.append(element("strong", name));
    for (const host of gateway.hosts[name] || []) {
      const line = element("p");
      const link = element("a", host);
      link.href = "https://" + host + "/";
      line.append(link);
      text.append(line);
    }

    const controls = element("div", undefined, "button-row");
    for (const [setting, title] of [["wan", "WAN access"], ["direct", "Direct LAN access"]]) {
      const label = element("label", undefined, "checkbox");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.checked = service[setting];
      input.disabled = setting === "wan" && !service.wan && (!gateway.wan_ready || !service.host);
      input.setAttribute("aria-label", title + " for " + name);
      input.onchange = () => {
        if (setting === "wan" && input.checked && !window.confirm(
          "Allow internet access to " + service.host + "? This app handles its own sign-in."
        )) {
          input.checked = false;
          return;
        }
        saveServiceAccess(name, setting, input.checked);
      };
      const port = new URL(service.target).port;
      label.append(input, " " + title + (setting === "direct" && port ? " · " + port : ""));
      controls.append(label);
    }
    row.append(text, controls);
    return row;
  }), "No eligible web applications.");
}

async function saveServiceAccess(app, setting, enabled) {
  byId("service-access").inert = true;
  message("service-message", "Applying access settings…");
  try {
    const updated = await api("/api/proxy/routes", {app, setting, enabled, revision: gateway.revision});
    if (byId("dashboard").hidden) return;
    Object.assign(gateway, updated);
    message("service-message", "Access settings saved.");
  } catch (error) {
    message("service-message", error.message);
  } finally {
    if (!byId("dashboard").hidden) showServiceAccess();
    byId("service-access").inert = false;
  }
}

async function saveRoutes(routes) {
  byId("public").inert = true;
  message("route-message", "Applying routes…");
  try {
    const updated = await api("/api/proxy/routes", {routes, revision: gateway.revision});
    if (byId("dashboard").hidden) return;
    Object.assign(gateway, updated, {current: true});
    byId("proxy-status").replaceChildren(badge("nginx running", "good"));
    showRoutes();
    message("route-message", "Routes saved.");
    return true;
  } catch (error) {
    message("route-message", error.message);
  } finally {
    byId("public").inert = false;
  }
}

byId("add-route").onsubmit = async event => {
  event.preventDefault();
  const input = byId("prefix").value.trim();
  const prefix = input === "/" ? input : input.replace(/\/$/, "");
  const route = {prefix, target: byId("target").value, strip: byId("strip").checked, enabled: false};
  if (await saveRoutes([...gateway.routes, route])) byId("prefix").value = "";
};

function certificateBusy(busy) {
  byId("test-cert").disabled = byId("request-cert").disabled = busy;
  clearTimeout(certificateTimer);
  if (busy) certificateTimer = setTimeout(refreshProxy, 2500);
}

async function refreshProxy() {
  try {
    const data = await api("/api/proxy");
    if (byId("dashboard").hidden) return;
    gateway = data;
    const {origin, public_host: host, http_port: http, expires, active, busy, last} = data;
    byId("proxy-status").replaceChildren(!active ? badge("nginx unreachable", "attention")
      : data.current === false ? badge("Configuration out of sync", "attention") : badge("nginx running", "good"));
    byId("certificate").replaceChildren(
      element("h3", expires ? "Certificate expires " + new Date(expires).toLocaleString() : "No trusted certificate installed"));
    if (data.hostnames) {
      byId("certificate").append(
        element("p", "Point the public DNS records for " + data.hostnames.join(", ") + " at your router."),
        element("p", "Forward WAN TCP 80 to " + http + " for certificate validation and renewal."));
      if (data.wan_port) {
        byId("certificate").append(element("p", "To publish selected services, forward WAN TCP 443 to " +
          data.wan_port + ". The dashboard stays on the LAN listener."));
      }
    } else {
      byId("certificate").append(
        element("p", "Point both " + new URL(origin).hostname + " and " + host +
          " at your public IP. Forward TCP 80 to port " + http + " for validation and renewal."),
        element("p", "Forward TCP 443 only when publishing apps. Keep the dashboard and all other ports private."));
    }
    if (data.current === false && expires) {
      byId("certificate").append(element("p", "Live routes could not be confirmed. Check renewal to reapply the saved configuration.",
        "attention"));
    }
    if (last) {
      const summary = "Last " + last.action + " · " + new Date(last.time * 1000).toLocaleString();
      byId("certificate").append(element("p", summary + (last.success ? " · Succeeded" : " · Failed"),
        last.success ? "good" : "attention"));
      if (last.error) byId("certificate").append(element("pre", last.error));
    }
    byId("request-cert").textContent = expires ? "Check renewal" : "Request certificate";
    message("certificate-message", busy ? "Certificate operation in progress…" : "");
    certificateBusy(busy);
    if (setupOnly) {
      byId("last-checked").textContent = "Checked at " + new Date().toLocaleTimeString();
      byId("dashboard-link").href = byId("dashboard-link").textContent = origin;
      const {code} = await api("/api/enrollment-code", {});
      byId("enrollment-help").hidden = !code;
      byId("setup-code").textContent = code || "Owner passkey registered.";
    } else {
      byId("public").hidden = Boolean(data.hostnames);
      byId("service-access").hidden = !data.hostnames;
      if (data.hostnames) showServiceAccess();
      else showRoutes();
    }
  } catch (error) {
    certificateBusy(false);
    message("certificate-message", error.message);
  }
}

for (const action of ["test", "request"]) {
  byId(action + "-cert").onclick = async () => {
    const purpose = action === "test" ? "Test validation using the staging service" : "Request or renew the trusted certificate";
    if (!window.confirm(purpose + " and agree to the Let's Encrypt Subscriber Agreement (https://letsencrypt.org/repository/)?")) return;
    try {
      certificateBusy(true);
      await api("/api/proxy/" + action, {agree: true});
      message("certificate-message", "Request queued…");
    } catch (error) {
      certificateBusy(false);
      message("certificate-message", error.message);
    }
  };
}

async function refresh({statusOnly = false} = {}) {
  if (refreshButton.disabled) return;
  clearTimeout(appStatusTimer);
  refreshButton.disabled = true;
  refreshButton.textContent = "Checking…";
  try {
    if (hasProxy && !statusOnly) await refreshProxy();
    if (setupOnly || byId("dashboard").hidden) return;
    const status = await api("/api/status");
    if (!byId("dashboard").hidden) renderStatus(status);
  } catch (error) {
    message(byId("dashboard").hidden ? "message" : "overview-message", error.message);
  } finally {
    refreshButton.textContent = "Refresh status";
    refreshButton.disabled = false;
  }
}
refreshButton.addEventListener("click", () => refresh());

for (const button of diagnosticButtons) {
  button.addEventListener("click", async () => {
    const output = byId("diagnostics");
    diagnosticButtons.forEach(control => { control.disabled = true; });
    output.replaceChildren(element("p", "Running " + button.textContent.toLowerCase() + "…"));
    try {
      const {readings} = await api("/api/diagnostic", {name: button.dataset.diagnostic});
      if (byId("dashboard").hidden) return;
      output.replaceChildren(...readings.map(reading => {
        const row = element("section", undefined, "entry");
        const command = element("h3", reading.name);
        if (reading.code !== 0) command.append(element("small", " · Exit " + reading.code, "attention"));
        row.append(command, element("pre", reading.output || "No output."));
        return row;
      }));
    } catch (error) {
      if (byId("dashboard").hidden) message("message", error.message);
      else output.replaceChildren(element("p", error.message, "attention"));
    } finally {
      diagnosticButtons.forEach(control => { control.disabled = false; });
    }
  });
}

api("/api/session")
  .then(session => {
    setupOnly = session.setup;
    hasProxy = session.proxy;
    hasFleetDashboard = session.fleet_dashboard;
    needsEnrollmentCode = session.code_required;
    if (setupOnly || session.authenticated) showDashboard();
    else showSignIn(session.registered);
  })
  .catch(error => message("message", error.message));
