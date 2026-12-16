"""Configuration for the subdomain gateway and its web-port firewall."""

from datetime import datetime, timezone
from urllib.parse import urlsplit


ACCESS = "gateway-access.json"
BOOTSTRAP_CERTIFICATE = "bootstrap/fullchain.pem"


def listener_ports(proxy):
    ports = (80, 443, proxy["http_port"])
    return (*ports, proxy["wan_port"]) if proxy["wan_port"] else ports


def hostnames(settings):
    return [urlsplit(settings["origin"]).hostname,
            *(host for aliases in settings["proxy"]["hosts"].values() for host in aliases)]


def trusted_certificate(path, settings):
    from cryptography import x509

    try:
        certificate = x509.load_pem_x509_certificate(path.read_bytes())
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        now = datetime.now(timezone.utc)
        if (certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc
                and set(hostnames(settings)).issubset(names.value.get_values_for_type(x509.DNSName))):
            return certificate
    except (OSError, ValueError, x509.ExtensionNotFound):
        pass
    return None


def access(settings, targets, saved):
    hosts = settings["proxy"]["hosts"]
    result = {}
    for name, target in targets.items():
        host = hosts.get(name, [None])[0]
        prior = saved.get(name, {})
        if prior.get("host") != host or prior.get("target") != target:
            prior = {}
        result[name] = {"host": host, "target": target, "wan": prior.get("wan") is True,
                        "direct": prior.get("direct") is True}
    return result


def firewall_config(settings, services):
    lan = ", ".join(settings["proxy"]["lan_networks"])
    direct = {urlsplit(app["target"]).port for app in services.values() if app["direct"]}
    blocked = {urlsplit(app["target"]).port for app in services.values()} - direct
    lan_ports = ", ".join(str(port) for port in sorted({80, 443, *direct}))
    deny_ports = ", ".join(str(port) for port in sorted(blocked))
    deny_rule = f"    fib daddr type local tcp dport {{ {deny_ports} }} drop\n" if blocked else ""
    # Check the original destination port before Podman's destination NAT.
    return f"""add table inet home_stack_gateway
delete table inet home_stack_gateway
table inet home_stack_gateway {{
  chain ingress {{
    type filter hook prerouting priority -150; policy accept;
    iifname "lo" return
    fib daddr type local tcp dport {{ {lan_ports} }} ip saddr {{ {lan} }} return
    fib daddr type local tcp dport {{ {lan_ports} }} drop
{deny_rule}  }}
}}
"""


def http_server(port, host, locations):
    return f"""  server {{
    listen {port};
    server_name {host};
{locations}
  }}
"""


def https_server(port, host, target):
    sni = f"""    if ($ssl_server_name != {host}) {{ return 421; }}
    if ($host != {host}) {{ return 421; }}"""
    return f"""  server {{
    listen {port} ssl;
    server_name {host};
{sni}
    client_max_body_size 0;
    location / {{
      proxy_set_header Host {host};
      proxy_set_header Forwarded "";
      proxy_set_header X-Forwarded-Host {host};
      proxy_set_header X-Forwarded-Port 443;
      proxy_set_header X-Forwarded-Proto https;
      proxy_set_header X-Forwarded-For $remote_addr;
      proxy_set_header X-Real-IP $remote_addr;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection $connection_upgrade;
      proxy_http_version 1.1;
      proxy_read_timeout 3600s;
      proxy_buffering off;
      proxy_request_buffering off;
      proxy_ignore_headers X-Accel-Redirect;
      proxy_ssl_server_name on;
      proxy_ssl_name {host};
      proxy_pass {target};
    }}
  }}
"""


def nginx_servers(settings, targets, services, certificate, confirmed, revision):
    proxy = settings["proxy"]
    acme, wan_port = proxy["http_port"], proxy["wan_port"]
    dashboard = urlsplit(settings["origin"]).hostname
    lan = {dashboard: f"http://127.0.0.1:{settings['port']}"}
    wan = {}
    for name, aliases in proxy["hosts"].items():
        for host in aliases:
            lan[host] = targets[name]
            if wan_port and confirmed and services[name]["wan"]:
                wan[host] = targets[name]

    wan_default = f"    listen {wan_port} ssl default_server;\n" if wan else ""
    servers = f"""  ssl_protocols TLSv1.2 TLSv1.3;
  ssl_certificate {certificate};
  ssl_certificate_key {certificate.with_name('privkey.pem')};
  server {{
    listen 80 default_server;
    listen {acme} default_server;
    return 404;
  }}
  server {{
    listen 443 ssl default_server;
{wan_default}    ssl_reject_handshake on;
    return 404;
  }}
  server {{
    listen {acme};
    server_name localhost;
    if ($remote_addr != 127.0.0.1) {{ return 404; }}
    location = /generation {{ return 200 "{revision}"; }}
    location / {{ return 404; }}
  }}
"""
    acme_token = r"""    location ~ ^/\.well-known/acme-challenge/[a-zA-Z0-9_-]+$ {
      root webroot;
      try_files $uri =404;
    }"""
    for host, target in lan.items():
        redirect = f"return 308 https://{host}$request_uri;"
        servers += http_server(80, host, f"    {redirect}")
        fallback = redirect if confirmed else "return 404;"
        servers += http_server(acme, host, acme_token + f"\n    location / {{ {fallback} }}")
        servers += https_server(443, host, target)
        if host in wan:
            servers += https_server(wan_port, host, target)
    return servers
