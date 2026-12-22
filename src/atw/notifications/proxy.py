"""Secret-free proxy route inspection using Python standard library only.

Replaces direct imports of ``httpx._utils`` private helpers so HTTPX upgrades
cannot break ATW notification diagnostics.
"""

from __future__ import annotations

import ipaddress
import os
import urllib.parse
import urllib.request


def _no_proxy_entries() -> list[str]:
    raw = os.environ.get("NO_PROXY")
    if raw is None:
        raw = os.environ.get("no_proxy", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _host_matches_no_proxy(host: str, port: int | None, entries: list[str]) -> bool:
    host_lower = host.lower().strip("[]")
    if not host_lower:
        return False
    host_ip = None
    try:
        host_ip = ipaddress.ip_address(host_lower)
    except ValueError:
        pass

    for entry in entries:
        if entry == "*":
            return True
        rule = entry
        rule_port: int | None = None
        if "://" in rule:
            parsed = urllib.parse.urlparse(rule)
            rule = parsed.hostname or ""
            rule_port = parsed.port
        elif rule.startswith("["):
            # IPv6 literal with optional port: [::1]:8080
            end = rule.find("]")
            if end != -1:
                rest = rule[end + 1 :]
                rule = rule[1:end]
                if rest.startswith(":") and rest[1:].isdigit():
                    rule_port = int(rest[1:])
        elif rule.count(":") == 1:
            rhost, rport = rule.rsplit(":", 1)
            if rport.isdigit():
                rule = rhost
                rule_port = int(rport)
        rule_lower = rule.lower()
        if not rule_lower:
            continue
        if rule_port is not None and port != rule_port:
            continue

        # CIDR match if both are IP / network.
        if host_ip is not None and "/" in rule_lower:
            try:
                if host_ip in ipaddress.ip_network(rule_lower, strict=False):
                    return True
            except ValueError:
                pass
            continue

        if host_lower == rule_lower:
            return True
        if rule_lower.startswith("."):
            if host_lower.endswith(rule_lower) or host_lower == rule_lower[1:]:
                return True
        elif host_lower.endswith("." + rule_lower):
            return True
    return False


def _pick_proxy_for_scheme(scheme: str) -> str | None:
    proxies = {k.lower(): v for k, v in urllib.request.getproxies_environment().items() if v}
    return proxies.get(scheme.lower()) or proxies.get("all")


def describe_route(url: str) -> str:
    """Return a secret-free route label (direct, direct (NO_PROXY), or proxy (...))."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return "invalid_url"
    if not parsed.scheme or not parsed.hostname:
        return "invalid_url"

    no_proxy = _no_proxy_entries()
    if no_proxy and _host_matches_no_proxy(parsed.hostname, parsed.port, no_proxy):
        return "direct (NO_PROXY)"

    proxy_url = _pick_proxy_for_scheme(parsed.scheme)
    if not proxy_url:
        return "direct"

    try:
        address = urllib.parse.urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    except ValueError:
        return "proxy (other, remote)"
    host = (address.hostname or "").lower()
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    location = "loopback" if local else "remote"
    scheme = (
        address.scheme.lower()
        if address.scheme.lower() in {"http", "https", "socks5", "socks5h"}
        else "other"
    )
    return f"proxy ({scheme}, {location})"
