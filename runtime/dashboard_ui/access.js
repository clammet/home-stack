import {alert, api, badge, btn, card, check, confirmAction, date, detail, div, el, field, hint, icon,
  input, link, modal, notify, select, tool} from "./ui.js";

export async function refreshAccess(ctx) {
  if (ctx.accessLoading || !ctx.active()) return;
  ctx.accessLoading = true;
  clearTimeout(ctx.accessTimer);
  try {
    const gateway = await api("proxy");
    if (ctx.session.setup) ctx.code = (await api("enrollment-code", {})).code;
    ctx.gateway = gateway;
    if (ctx.session.setup) ctx.updated = new Date();
    ctx.accessError = null;
    if (gateway.busy || gateway.last?.time !== ctx.certBefore) ctx.waitUntil = 0;
  } catch (error) {
    ctx.accessError = error.message;
  } finally {
    ctx.accessLoading = false;
    if (ctx.active()) {
      ctx.render();
      if (ctx.gateway?.busy || ctx.waitUntil > Date.now()) {
        ctx.accessTimer = setTimeout(() => refreshAccess(ctx), 3000);
      }
    }
  }
}

async function certificateAction(ctx, action) {
  const test = action === "test";
  const title = test ? "Test validation" : ctx.gateway.expires ? "Check renewal" : "Request certificate";
  const agreement = link("https://letsencrypt.org/repository/", "Let’s Encrypt Subscriber Agreement");
  if (!await confirmAction(title, [test ? "Run a staging test" : "Request or renew the certificate",
    " for all configured names and accept the ", agreement, "?"], "Agree and continue")) return;
  ctx.certBefore = ctx.gateway.last?.time;
  ctx.waitUntil = Date.now() + 15000;
  ctx.render();
  try {
    await api("proxy/" + action, {agree: true});
    await refreshAccess(ctx);
  } catch (error) {
    ctx.waitUntil = 0;
    ctx.render();
    notify(error.message, true);
  }
}

function certificate(ctx) {
  const g = ctx.gateway;
  const busy = g.busy || ctx.waitUntil > Date.now();
  const expiry = g.expires && new Date(g.expires);
  const valid = expiry && expiry > new Date();
  const names = g.hostnames || [new URL(g.origin).hostname, g.public_host];
  const wan = g.hostnames ? g.wan_port : 443;
  return card("TLS certificate", div("pad stack",
    div("between", div("", el("strong", "", expiry ? "Let’s Encrypt" : "No trusted certificate installed"),
      hint(expiry ? (valid ? "Expires " : "Expired ") + expiry.toLocaleString() :
        "Check your DNS records and port forwarding before requesting a certificate.")),
    badge(valid ? "Valid" : expiry ? "Expired" : "Setup required", valid ? "good" : "bad")),
    el("details", {class: "disclosure", open: !valid || ctx.session.setup}, el("summary", "", "DNS and router settings"),
      el("p", "", "Point public A records for these names at your router’s public IPv4 address."),
      div("chips", names.map(name => el("code", "", name))),
      el("dl", "details", detail("WAN TCP 80", "Forward to port " + g.http_port + " for validation and renewal."),
        detail("WAN TCP 443", wan ? "Forward to port " + wan + " only when publishing applications." : "No WAN listener configured."),
        g.lan_networks && detail("LAN networks", g.lan_networks.join(", "))),
      hint("Keep the dashboard, setup listener and direct application ports private.")),
    g.last && div("", hint("Last " + g.last.action + " · " + date(g.last.time) + (g.last.success ? " · Succeeded" : " · Failed")),
      g.last.error && el("pre", "", g.last.error)),
    busy && div("inline", icon("loader-circle"), "Certificate operation in progress…"),
    div("actions", btn("Test validation", "shield-check", () => certificateAction(ctx, "test"), "", {disabled: busy}),
      btn(expiry ? "Check renewal" : "Request certificate", "lock-keyhole", () => certificateAction(ctx, "request"), "primary", {disabled: busy}))));
}

async function save(ctx, data, revision) {
  if (ctx.savingAccess) return;
  ctx.savingAccess = true;
  ctx.render();
  try {
    await api("proxy/routes", {...data, revision});
    notify("Web access saved.");
  } finally {
    ctx.savingAccess = false;
    await refreshAccess(ctx);
  }
}

function services(ctx) {
  const {services, revision, hosts, wan_ready} = ctx.gateway;
  function control(name, value, setting) {
    const wan = setting === "wan";
    const title = (wan ? "WAN access" : "Direct LAN access") + " for " + name;
    const unavailable = wan && !value.wan && (!wan_ready || !value.host);
    const reason = !value.host ? "Configure a gateway hostname first." : "Requires a valid certificate and WAN listener.";
    return el("button", {type: "button", role: "switch", "aria-checked": String(value[setting]), "aria-label": title,
      title: unavailable ? reason : title, disabled: unavailable || ctx.savingAccess, onclick: async () => {
        const enabled = !value[setting];
        if (enabled && wan && !await confirmAction("Allow internet access?",
          "Anyone on the internet could reach " + hosts[name].join(" and ") + ". Only the application’s own authentication will protect it.",
          "Allow WAN access", true)) return;
        try {
          await save(ctx, {app: name, setting, enabled}, revision);
        } catch (error) { notify(error.message, true); }
      }});
  }
  return card("Service access", div("",
    div("pad", hint("Direct LAN access opens the app’s own port. WAN access publishes its gateway hostname to the internet."),
      !wan_ready && hint("New WAN access needs a configured hostname, a WAN port and a certificate covering every name.")),
    div("service-row columns", "Application", el("span", "", "LAN hostname"), el("span", "", "Direct LAN"), el("span", "", "WAN")),
    Object.entries(services).map(([name, value]) => {
      const target = new URL(value.target);
      const port = target.port || (target.protocol === "https:" ? 443 : 80);
      const direct = value.direct && ctx.status?.address ? link(target.protocol + "//" + ctx.status.address + ":" + port, "Port " + port, icon("arrow-up-right", 13)) : "Port " + port;
      return div("service-row", div("", el("strong", "", name), div("hint", direct)),
        div("host-links", value.host ? hosts[name].map(host => link("https://" + host, host, icon("arrow-up-right", 14))) : "No subdomain"),
        div("switch-cell", el("span", "", "Direct LAN"), control(name, value, "direct")),
        div("switch-cell", el("span", "", "WAN"), control(name, value, "wan")));
    }),
    !Object.keys(services).length && div("empty", "No enabled web applications.")));
}

function addRoute(ctx) {
  const {targets, routes, revision} = ctx.gateway;
  const {body, close} = modal("Add a public route");
  const form = el("form", "stack", field("Application", select("target", targetsWithNames(targets))),
    field("Path prefix", input("prefix", "", {placeholder: "/media", required: true, maxlength: 128}),
      "A route at / uses the entire hostname. Prefixes cannot overlap."),
    check("strip", "Strip prefix before forwarding", true), hint("New routes start disabled."));
  const error = div("");
  const submit = btn("Add route", "plus", null, "primary", {type: "submit"});
  form.append(error, div("actions end", btn("Cancel", null, close), submit));
  form.onsubmit = async event => {
    event.preventDefault();
    const data = new FormData(form);
    const route = {prefix: data.get("prefix").trim(), target: data.get("target"), strip: data.has("strip"), enabled: false};
    submit.disabled = true;
    try {
      await save(ctx, {routes: [...routes, route]}, revision);
      close();
    } catch (failure) {
      error.replaceChildren(alert(failure.message));
      submit.disabled = false;
    }
  };
  body.append(form);
}

function targetsWithNames(targets) {
  return Object.fromEntries(Object.entries(targets).map(([key, value]) => [key, key + " · " + value]));
}

function publicRoutes(ctx) {
  const {routes, revision, public_host, targets, current, expires} = ctx.gateway;
  async function edit(index, remove) {
    const route = routes[index];
    if (remove && !await confirmAction("Remove route?", "Remove " + route.prefix + " from " + public_host + "?", "Remove", true)) return;
    if (!remove && !route.enabled && !await confirmAction("Publish application?",
      "Anyone on the internet could reach " + route.target + " at https://" + public_host + route.prefix +
      ". Apps on this host share a browser origin and may receive each other’s cookies.", "Publish", true)) return;
    const changed = remove ? routes.filter(item => item !== route) :
      routes.map(item => item === route ? {...route, enabled: !route.enabled} : item);
    try {
      await save(ctx, {routes: changed}, revision);
    } catch (error) { notify(error.message, true); }
  }
  const valid = expires && new Date(expires) > new Date();
  return card("Public routes", div("", div("pad", hint("Shared hostname · " + public_host)),
    routes.map((route, i) => div("row", div("", el("strong", "", route.enabled && current ?
      link("https://" + public_host + route.prefix, route.prefix, icon("arrow-up-right", 14)) : route.prefix),
    hint(route.target + " · " + (route.strip ? "Strip prefix" : "Keep prefix"))),
    div("actions", badge(!current ? "Unconfirmed" : route.enabled ? "Public" : "Disabled", route.enabled ? "bad" : ""),
      btn(route.enabled ? "Disable" : "Enable", null, () => edit(i, false), "", {disabled: ctx.savingAccess || (!route.enabled && !valid)}),
      tool("Remove " + route.prefix, "trash-2", () => edit(i, true), {disabled: ctx.savingAccess})))),
    !routes.length && div("empty", !Object.keys(targets).length ? "No eligible web applications." :
      valid ? "No routes configured." : "Request a certificate to configure routes.")),
  btn("Add route", "plus", () => addRoute(ctx), "", {disabled: ctx.savingAccess || !valid || !Object.keys(targets).length}));
}

export function accessPage(ctx) {
  const g = ctx.gateway;
  if (ctx.accessError) return alert(ctx.accessError);
  if (!g) return div("loading", icon("loader-circle"), "Reading gateway settings…");
  return div("stack", div("between wrap", link(g.origin, new URL(g.origin).host, icon("arrow-up-right", 15)),
    badge(!g.active ? "Gateway unreachable" : !g.current ? "Out of sync" : "Gateway active", g.current ? "good" : "bad")),
  !g.current && alert("Live routes could not be confirmed. Check the gateway and run a certificate renewal check to reapply saved settings."),
  ctx.session.setup ? card("Owner enrollment", div("pad stack small",
    ctx.code ? ["Use this private code to register a passkey on the LAN dashboard.", el("code", "enrollment-code", ctx.code)] :
      "Owner passkey registered.", link(g.origin, "Open dashboard", icon("arrow-up-right", 15)))) :
    [alert("Published applications handle their own sign-in. Your dashboard passkey does not protect them.", "info"),
      g.services ? services(ctx) : publicRoutes(ctx)], certificate(ctx));
}
