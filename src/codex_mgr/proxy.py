from __future__ import annotations

import concurrent.futures
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from curl_cffi import requests as curl_requests

IPINFO_URL = "https://ipinfo.io/json"
OPENAI_SENTINEL_URL = "https://chatgpt.com/backend-api/sentinel/chat-requirements"

HOSTING_KEYWORDS = (
    "hetzner",
    "digitalocean",
    "amazon",
    "aws",
    "google cloud",
    "ovh",
    "linode",
    "akamai connected cloud",
    "vultr",
    "contabo",
    "oracle",
    "azure",
    "microsoft corporation",
    "datacenter",
    "data center",
    "hosting",
    "m247",
    "datacamp",
    "choopa",
    "leaseweb",
    "psychz",
    "colocrossing",
    "clouvider",
    "scaleway",
    "upcloud",
    "kamatera",
    "packet",
    "equinix",
)

VERDICT_RANK = {
    "good": 0,
    "warn": 1,
    "unchecked": 2,
    "burned": 3,
    "dead": 4,
}

HttpGetFn = Callable[[str, str, float], tuple[int, dict[str, str], dict[str, Any], int]]


@dataclass(frozen=True)
class ParsedProxy:
    raw_url: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def masked_url(self) -> str:
        if self.username is not None:
            return f"http://{self.username}:***@{self.host}:{self.port}"
        return f"http://{self.host}:{self.port}"


@dataclass(frozen=True)
class ProxyCheckResult:
    proxy: ParsedProxy
    exit_ip: str | None
    country: str | None
    timezone: str | None
    is_hosting: bool
    openai_latency_ms: int | None
    verdict: str  # good | warn | burned | dead
    reason: str


def parse_proxy(line: str) -> ParsedProxy:
    raw = line.strip()
    if not raw:
        raise ValueError("Empty proxy line")

    if "://" in raw:
        parsed = urlparse(raw)
        if not parsed.hostname or parsed.port is None:
            raise ValueError(f"Invalid proxy URL: {raw}")
        host = parsed.hostname
        port = int(parsed.port)
        username = parsed.username
        password = parsed.password
    elif "@" in raw:
        parsed = urlparse(f"http://{raw}")
        if not parsed.hostname or parsed.port is None:
            raise ValueError(f"Invalid proxy string: {raw}")
        host = parsed.hostname
        port = int(parsed.port)
        username = parsed.username
        password = parsed.password
    else:
        parts = raw.split(":")
        if len(parts) == 2:
            host, port_s = parts
            port = int(port_s)
            username = None
            password = None
        elif len(parts) == 4:
            if parts[1].isdigit():
                host, port_s, username, password = parts
            elif parts[3].isdigit():
                username, password, host, port_s = parts
            else:
                raise ValueError(f"Unsupported proxy format: {raw}")
            port = int(port_s)
        else:
            raise ValueError(f"Unsupported proxy format: {raw}")

    if not host or not (1 <= port <= 65535):
        raise ValueError(f"Invalid host or port in proxy: {raw}")

    if username is not None and password is not None:
        normalized = f"http://{username}:{password}@{host}:{port}"
    elif username is not None:
        normalized = f"http://{username}@{host}:{port}"
    else:
        normalized = f"http://{host}:{port}"

    return ParsedProxy(
        raw_url=normalized,
        host=host,
        port=port,
        username=username,
        password=password,
    )


def load_proxy_lines(file_path: Path) -> list[ParsedProxy]:
    seen: set[str] = set()
    result: list[ParsedProxy] = []
    for raw_line in Path(file_path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = parse_proxy(line)
        if parsed.raw_url not in seen:
            seen.add(parsed.raw_url)
            result.append(parsed)
    return result


def _default_http_get(url: str, proxy_url: str, timeout: float) -> tuple[int, dict[str, str], dict[str, Any], int]:
    proxies = {"http": proxy_url, "https": proxy_url}
    start = time.perf_counter()
    with curl_requests.Session(impersonate="chrome") as session:
        session.trust_env = False
        if "sentinel/chat-requirements" in url:
            resp = session.post(
                url,
                json={},
                proxies=proxies,
                timeout=timeout,
                headers={"Accept": "application/json", "Origin": "https://chatgpt.com"},
            )
        else:
            resp = session.get(
                url,
                proxies=proxies,
                timeout=timeout,
                headers={"Accept": "application/json"},
            )
    elapsed_ms = max(1, int((time.perf_counter() - start) * 1000))
    headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
    try:
        body = resp.json()
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = {}
    return int(resp.status_code), headers, body, elapsed_ms


def _detect_hosting(ip_data: dict[str, Any]) -> bool:
    privacy = ip_data.get("privacy")
    if isinstance(privacy, dict) and privacy.get("hosting"):
        return True
    if ip_data.get("hosting") is True:
        return True
    org = str(ip_data.get("org") or "").lower()
    hostname = str(ip_data.get("hostname") or "").lower()
    combined = f"{org} {hostname}"
    return any(kw in combined for kw in HOSTING_KEYWORDS)


def check_proxy(
    proxy: ParsedProxy,
    timeout: float = 8.0,
    http_get: HttpGetFn | None = None,
    max_latency_ms: int | None = None,
) -> ProxyCheckResult:
    getter = http_get or _default_http_get

    exit_ip: str | None = None
    country: str | None = None
    timezone_name: str | None = None
    is_hosting = False

    try:
        ip_status, _, ip_body, _ = getter(IPINFO_URL, proxy.raw_url, timeout)
    except Exception as exc:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=None,
            country=None,
            timezone=None,
            is_hosting=False,
            openai_latency_ms=None,
            verdict="dead",
            reason=f"proxy_error:{type(exc).__name__}",
        )

    if ip_status == 407:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=None,
            country=None,
            timezone=None,
            is_hosting=False,
            openai_latency_ms=None,
            verdict="dead",
            reason="proxy_auth_required",
        )
    if ip_status == 200 and ip_body:
        exit_ip = ip_body.get("ip")
        country = ip_body.get("country")
        timezone_name = ip_body.get("timezone")
        is_hosting = _detect_hosting(ip_body)

    try:
        oa_status, oa_headers, _, latency_ms = getter(OPENAI_SENTINEL_URL, proxy.raw_url, timeout)
    except Exception as exc:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=exit_ip,
            country=country,
            timezone=timezone_name,
            is_hosting=is_hosting,
            openai_latency_ms=None,
            verdict="dead",
            reason=f"openai_error:{type(exc).__name__}",
        )

    headers_lower = {str(k).lower(): str(v).lower() for k, v in oa_headers.items()}
    if "cf-mitigated" in headers_lower and "challenge" in headers_lower["cf-mitigated"]:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=exit_ip,
            country=country,
            timezone=timezone_name,
            is_hosting=is_hosting,
            openai_latency_ms=latency_ms,
            verdict="burned",
            reason="cf_challenge",
        )
    if oa_status == 403:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=exit_ip,
            country=country,
            timezone=timezone_name,
            is_hosting=is_hosting,
            openai_latency_ms=latency_ms,
            verdict="burned",
            reason="http_403",
        )
    if oa_status == 407 or oa_status >= 500:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=exit_ip,
            country=country,
            timezone=timezone_name,
            is_hosting=is_hosting,
            openai_latency_ms=latency_ms,
            verdict="dead",
            reason=f"http_{oa_status}",
        )
    if max_latency_ms is not None and latency_ms > max_latency_ms:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=exit_ip,
            country=country,
            timezone=timezone_name,
            is_hosting=is_hosting,
            openai_latency_ms=latency_ms,
            verdict="dead",
            reason=f"too_slow_gt_{max_latency_ms}ms",
        )

    if is_hosting:
        return ProxyCheckResult(
            proxy=proxy,
            exit_ip=exit_ip,
            country=country,
            timezone=timezone_name,
            is_hosting=True,
            openai_latency_ms=latency_ms,
            verdict="warn",
            reason="datacenter_ip",
        )

    return ProxyCheckResult(
        proxy=proxy,
        exit_ip=exit_ip,
        country=country,
        timezone=timezone_name,
        is_hosting=False,
        openai_latency_ms=latency_ms,
        verdict="good",
        reason="ok",
    )


def scan_proxies(
    proxies: list[ParsedProxy],
    concurrency: int = 10,
    timeout: float = 8.0,
    checker: Callable[[ParsedProxy], ProxyCheckResult] | None = None,
    max_latency_ms: int | None = None,
) -> list[ProxyCheckResult]:
    if not proxies:
        return []
    fn = checker or (lambda p: check_proxy(p, timeout=timeout, max_latency_ms=max_latency_ms))
    workers = max(1, min(concurrency, len(proxies)))
    results: list[ProxyCheckResult] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn, p) for p in proxies]
        for fut in concurrent.futures.as_completed(futures):
            results.append(fut.result())

    results.sort(
        key=lambda r: (
            VERDICT_RANK.get(r.verdict, 99),
            r.openai_latency_ms if r.openai_latency_ms is not None else 999999,
            r.proxy.host,
        )
    )
    return results
