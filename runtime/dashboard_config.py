"""Settings shared by the image builder and the dashboard."""
import base64
import re
import ssl
from urllib.parse import urlsplit

DEFAULT_PORT = 8765
LOOPBACK = "127.0.0.1"
TLS_CERTIFICATE = "tls-certificate.pem"
TLS_KEY = "tls-key.pem"
FIDO2_WHEEL = "fido2-2.3.0-py3-none-any.whl"
FIDO2_SHA256 = "5fccd1751dcee50a27c2d437c5469b92eaaabc85611a7b63eb51e605247014ad"
FIDO2_URL = ("https://files.pythonhosted.org/packages/5d/3e/"
             "98772a7e5f38bf7047997d12709e308d42d492b284b66f922827505122bf/" + FIDO2_WHEEL)


def dashboard_origin(value):
    message = "dashboard.origin must be an HTTPS DNS origin or http://localhost with an explicit port"
    if not isinstance(value, str) or not re.fullmatch(r"https?://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?", value):
        raise ValueError(message)
    origin = urlsplit(value)
    hostname = origin.hostname
    port = origin.port
    if origin.scheme == "http":
        if hostname != "localhost" or port in (None, 80):
            raise ValueError(message)
    else:
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        if (len(hostname) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*", hostname)
                or hostname.rsplit(".", 1)[-1].isdigit() or port == 443):
            raise ValueError(message)
    return origin


def dashboard_tls_context(directory):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(directory / TLS_CERTIFICATE, directory / TLS_KEY, password="")
    return context


def auth_bytes(value, minimum, maximum):
    if not isinstance(value, str) or len(value) > (maximum * 4 + 2) // 3 or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid dashboard passkey encoding")
    data = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if not minimum <= len(data) <= maximum or base64.urlsafe_b64encode(data).decode().rstrip("=") != value:
        raise ValueError("Invalid dashboard passkey encoding")
    return data


def validate_dashboard_auth(value, rp_id):
    if (not isinstance(value, dict) or set(value) != {"version", "rp_id", "user_id", "credential"}
            or type(value["version"]) is not int or value["version"] != 1 or value["rp_id"] != rp_id):
        raise ValueError("Dashboard auth export must be version 1 and match the dashboard hostname")
    auth_bytes(value["user_id"], 32, 32)
    auth_bytes(value["credential"], 19, 8192)
