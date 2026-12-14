"use strict";

const byId = id => document.getElementById(id);
const passkeyButton = byId("passkey");
const refreshButton = byId("refresh");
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
  byId("dashboard").hidden = true;
  byId("account").hidden = true;
  byId("sign-in").hidden = false;
  for (const id of ["applications", "faults", "storage", "maintenance", "diagnostics"]) byId(id).replaceChildren();
  message("maintenance-message");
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
  byId("account").hidden = false;
  message("message");
  refresh();
}

passkeyButton.addEventListener("click", async () => {
  passkeyButton.disabled = true;
  message("message");
  try {
    const {flow, registering, publicKey} = await api("/api/passkey/begin", {});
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

function appEntry([name, app]) {
  const row = element("article", undefined, "entry");
  const heading = element("div", undefined, "app-heading");
  const state = app.healthy ? ["Healthy", "good"]
    : app.active ? ["Unhealthy", "attention"] : ["No active deployment", "attention"];
  heading.append(element("h3", name), badge(...state));
  row.append(heading);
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
  const {report, units} = status;
  byId("hostname").textContent = status.hostname;
  byId("last-checked").textContent = "Checked at " + new Date().toLocaleTimeString();
  message("overview-message", status.message);
  list("applications", Object.entries(report?.apps || {}).map(appEntry), "App status unavailable.");
  list("faults", Object.entries(report?.faults || {}).map(reportedEntry),
    report ? "No recorded faults." : "Fault status unavailable.");
  list("storage", Object.entries(report?.storage || {}).map(reportedEntry),
    report ? "No bulk pools configured." : "Storage status unavailable.");
  const rows = Object.entries(status.actions);
  if (units["pxe-fleet.service"]) rows.push(["fleet", "pxe-fleet.service"]);
  list("maintenance", rows.map(([key, unit]) => serviceEntry(key, unit, units[unit])), "No maintenance services found.");
}

function serviceEntry(key, unit, state) {
  const row = element("div", undefined, "entry service-row");
  const text = element("div");
  const [label, confirmation] = actions[key] || ["PXE Fleet"];
  const active = state?.ActiveState;
  let summary = "Status unavailable";
  if (state?.LoadState === "loaded") {
    summary = active === "inactive" ? (state.Result === "success" ? "Idle" : state.Result) : active;
  }
  const busy = ["active", "activating", "deactivating", "reloading"].includes(active);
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

async function refresh() {
  if (refreshButton.disabled) return;
  refreshButton.disabled = true;
  refreshButton.textContent = "Checking…";
  try {
    const status = await api("/api/status");
    if (!byId("dashboard").hidden) renderStatus(status);
  } catch (error) {
    message(byId("dashboard").hidden ? "message" : "overview-message", error.message);
  } finally {
    refreshButton.textContent = "Refresh status";
    refreshButton.disabled = false;
  }
}
refreshButton.addEventListener("click", refresh);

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
  .then(session => session.authenticated ? showDashboard() : showSignIn(session.registered))
  .catch(error => message("message", error.message));
