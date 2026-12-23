from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from home_stack.config import load
from home_stack.provision import render
from runtime import controller, gateway, proxy


def configuration(**overrides):
    apps = [{"name": "ha", "kind": "homeassistant"}, {"name": "network", "kind": "openwisp"},
            {"name": "dns", "kind": "pihole",
             "settings": {"web_port": 8081, "admin_password": "synthetic-test-password"}}]
    settings = {"subdomains": {"ha": "ha", "network": "mgmt", "dns": "dns"},
                "email": "owner@example.net", "wan_port": 8444, **overrides}
    return load(overrides=["domain=" + json.dumps("example.net"), "apps=" + json.dumps(apps),
                           "dashboard=" + json.dumps({"proxy": settings})])


class GatewayTests(unittest.TestCase):
    def setUp(self):
        cfg = configuration()
        self.settings = cfg["dashboard"]
        self.targets = proxy.web_targets(cfg["apps"])
        self.access = gateway.access(self.settings, self.targets, {})

    def test_uses_fixed_dashboard_and_openwisp_api_names(self):
        self.assertEqual(gateway.hostnames(self.settings), [
            "dashboard.example.net", "ha.example.net", "mgmt.example.net", "api.mgmt.example.net", "dns.example.net"])
        for changes in ({"subdomains": {"ha": "dashboard"}}, {"subdomains": {"missing": "app"}},
                        {"subdomains": {"ha": "ha;return"}}, {"wan_port": 8080}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                configuration(**changes)

    def test_provisions_dhcp_local_records_from_current_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            render(configuration(), root / "render")
            payload = root / "render" / "payload"
            cfg = json.loads((payload / "config.json").read_text())
            self.assertEqual(cfg["gateway_dns_names"], gateway.hostnames(self.settings))
            self.assertIn("FTLCONF_misc_dnsmasq_lines=hostsdir=/run/home-stack-dns;host-record=home-stack-health.test,192.0.2.1",
                          (payload / "dns.env").read_text().splitlines())
            for address in ("192.0.2.1", "192.0.2.17"):
                with patch.object(controller, "appliance_ipv4", return_value=address):
                    previous = os.umask(0o077)
                    try:
                        controller.update_gateway_dns(cfg, root)
                    finally:
                        os.umask(previous)
                self.assertEqual((root / controller.GATEWAY_DNS).stat().st_mode & 0o777, 0o755)
                self.assertEqual((root / controller.GATEWAY_DNS / "gateway.hosts").read_text().splitlines(),
                                 [f"{address} {name}" for name in cfg["gateway_dns_names"]])

    def test_wan_requires_a_trusted_certificate_and_isolated_listener(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(proxy, "STATE", Path(tmp)), \
                patch.object(gateway, "trusted_certificate", return_value=None), patch.object(proxy, "activate") as activate:
            revision = proxy.revision(self.access)
            status, _ = proxy.apply_access(self.settings, self.targets,
                                           {"app": "network", "setting": "wan", "enabled": True, "revision": revision})
            self.assertEqual(status, 409)
            activate.assert_not_called()

        self.access["network"]["wan"] = True
        for trusted in (False, True):
            servers = gateway.nginx_servers(self.settings, self.targets, self.access, proxy.CERTIFICATE, trusted, "test")
            self.assertIn("return 308 https://dashboard.example.net$request_uri;", servers)
            self.assertIn("server_name dashboard.example.net;", servers)
            self.assertNotIn("listen 8444 ssl;\n    server_name dashboard.example.net;", servers)
            self.assertNotIn("listen 8444 ssl;\n    server_name ha.example.net;", servers)
            self.assertEqual("listen 8444 ssl;\n    server_name api.mgmt.example.net;" in servers, trusted)
            self.assertEqual("listen 8444 ssl;\n    server_name mgmt.example.net;" in servers, trusted)

    def test_direct_access_only_relaxes_its_own_port_for_lan_clients(self):
        blocked = gateway.firewall_config(self.settings, self.access)
        self.assertIn("tcp dport { 8081, 8123, 8443 } drop", blocked)
        self.access["ha"]["direct"] = True
        updated = gateway.firewall_config(self.settings, self.access)
        self.assertIn("tcp dport { 80, 443, 8123 } ip saddr", updated)
        self.assertIn("tcp dport { 8081, 8443 } drop", updated)
        changed = gateway.access(self.settings, dict(self.targets, ha="http://127.0.0.1:8124"), self.access)
        self.assertFalse(changed["ha"]["direct"])

    @unittest.skipUnless(find_spec("cryptography"), "cryptography is not installed")
    def test_wan_certificate_requires_current_validity_and_all_names(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "fixture")])
        now = datetime.now(timezone.utc)
        base = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(1).not_valid_before(now - timedelta(days=2)))
        names = gateway.hostnames(self.settings)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "certificate.pem"
            cases = [(names, now + timedelta(days=1), True),
                     (names[1:], now + timedelta(days=1), False),
                     (names, now - timedelta(days=1), False)]
            for domains, expiry, accepted in cases:
                certificate = (base.not_valid_after(expiry).add_extension(
                    x509.SubjectAlternativeName([x509.DNSName(name) for name in domains]), critical=False)
                    .sign(key, hashes.SHA256()))
                path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
                self.assertEqual(gateway.trusted_certificate(path, self.settings) is not None, accepted)
