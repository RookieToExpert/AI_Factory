"""Scoped TCP DNS fallback for Feishu/OpenAI/GitHub on unreliable UDP corporate Wi-Fi.

Installs a lightweight socket.getaddrinfo hook only for known SaaS hosts so that
Feishu WebSocket long-connections and REST APIs stay resilient when UDP DNS drops.
TLS certificate validation is untouched.
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import subprocess
import threading
import time

_ORIG_GETADDRINFO = socket.getaddrinfo
_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, list[str]]] = {}
_INSTALLED = False

_FEISHU_HOSTS = frozenset({
    "open.feishu.cn",
    "msg-frontier.feishu.cn",
    "accounts.feishu.cn",
})
_EXTERNAL_HOSTS = frozenset({
    "chatgpt.com",
    "auth.openai.com",
    "api.openai.com",
    "github.com",
    "api.github.com",
})
def _load_dns_servers() -> tuple[str, ...]:
    env_val = os.environ.get("DEVFLOW_DNS_SERVERS", "").strip()
    if env_val:
        return tuple(s.strip() for s in env_val.split(",") if s.strip())
    servers: list[str] = []
    try:
        for line in open("/etc/resolv.conf", encoding="utf-8"):
            s = line.strip()
            if s.startswith("nameserver "):
                ip = s.split()[1].strip()
                if ip and ip not in servers:
                    servers.append(ip)
    except OSError:
        pass
    for fallback in ("223.5.5.5", "119.29.29.29"):
        if fallback not in servers:
            servers.append(fallback)
    return tuple(servers)


_CORP_DNS = _load_dns_servers()


def _valid_ipv4(lines: list[str]) -> list[str]:
    result: list[str] = []
    for raw in lines:
        try:
            ip = ipaddress.ip_address(raw.strip())
            if ip.version == 4 and ip.is_global and str(ip) not in result:
                result.append(str(ip))
        except ValueError:
            continue
    return result


def resolve_host(host: str) -> list[str]:
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(host)
        if cached and cached[0] > now:
            return cached[1]

        addrs: list[str] = []
        for server in _CORP_DNS:
            try:
                proc = subprocess.run(
                    ["/usr/bin/dig", "+short", "+tcp", "+time=2", "+tries=1", f"@{server}", host, "A"],
                    text=True,
                    capture_output=True,
                    timeout=4,
                    check=True,
                )
                addrs = _valid_ipv4(proc.stdout.splitlines())
                if addrs:
                    break
            except (OSError, subprocess.SubprocessError):
                continue

        if not addrs:
            try:
                if host in _FEISHU_HOSTS:
                    proc = subprocess.run(
                        ["/usr/bin/dig", "+short", "+time=2", "+tries=1", "@223.5.5.5", host, "A"],
                        text=True,
                        capture_output=True,
                        timeout=4,
                        check=True,
                    )
                    addrs = _valid_ipv4(proc.stdout.splitlines())
                else:
                    proc = subprocess.run(
                        [
                            "/usr/bin/curl", "-fsS", "--connect-timeout", "3", "--max-time", "5",
                            "--resolve", "dns.google:443:8.8.8.8",
                            f"https://dns.google/resolve?name={host}&type=A",
                        ],
                        text=True,
                        capture_output=True,
                        timeout=6,
                        check=True,
                    )
                    data = json.loads(proc.stdout)
                    addrs = _valid_ipv4(
                        [item.get("data", "") for item in data.get("Answer", []) if item.get("type") == 1]
                    )
            except (OSError, subprocess.SubprocessError, ValueError):
                pass

        if addrs:
            _CACHE[host] = (now + 30.0, addrs)
        return addrs


def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    try:
        name = host.decode("ascii") if isinstance(host, bytes) else host
    except UnicodeDecodeError:
        name = None
    name = name.rstrip(".").lower() if isinstance(name, str) else None
    if name not in (_FEISHU_HOSTS | _EXTERNAL_HOSTS) or family not in (socket.AF_UNSPEC, socket.AF_INET):
        return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
    addrs = resolve_host(name)
    if not addrs:
        return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
    results = []
    for addr in addrs:
        results.extend(_ORIG_GETADDRINFO(addr, port, socket.AF_INET, type, proto, flags))
    return results


def install() -> None:
    global _INSTALLED
    if not _INSTALLED:
        socket.getaddrinfo = _patched_getaddrinfo
        _INSTALLED = True
