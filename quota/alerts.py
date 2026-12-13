"""New/unknown-device alert via webhook (issue #132).

Netrex already *detects* a brand-new device the moment it appears — a DHCP
lease auto-registers it in the pending lock, and the ARP rogue scan catches
static-IP hosts that never ask for a lease. This module is only the missing
push layer: one generic webhook (``POST`` JSON to an admin-configured URL)
that covers ntfy, Telegram bots, Home Assistant, Discord/Slack webhooks and
custom scripts without Netrex carrying each integration.

Noise rules (the important part):

* alert **once per first-seen MAC** — the claim is a database row
  (``device_alerts``), so lease renewals, re-appearances and gateway
  restarts never re-alert;
* never for an already-known device, a guest-voucher device, or a device on
  the guest VLAN;
* delivery is fire-and-forget off the tick with a short timeout and one
  retry — it can never stall quota enforcement;
* the webhook URL is a saved setting that is **never written to any log**
  (it commonly carries a secret token): error text is scrubbed of it before
  it reaches the Activity log.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

log = logging.getLogger("quota.alerts")

SETTING_KEY = "new_device_alert"
#: Event types the admin can subscribe to. v1 ships ``device.new`` only; the
#: list shape leaves room for ``device.returned`` / quota / uplink events.
KNOWN_EVENTS = ("device.new",)
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "webhook_url": "",
    "events": ["device.new"],
}
TIMEOUT_S = 5.0
MAX_URL_LEN = 2048

#: transport(url, payload_dict, timeout_s) -> HTTP status code. Injectable so
#: tests never touch the network.
Transport = Callable[[str, dict[str, Any], float], int]


def normalize(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a saved/posted config; ``ValueError`` with a plain message.

    The URL is validated even while disabled (so a typo is caught at save
    time, not at the first real alert), but an empty URL is fine until the
    feature is switched on."""
    src = dict(DEFAULTS)
    src.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    url = str(src["webhook_url"] or "").strip()
    if url:
        if len(url) > MAX_URL_LEN or any(ch.isspace() for ch in url):
            raise ValueError("the webhook URL is not valid")
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "the webhook URL must start with http:// or https://")
        try:
            _ = parsed.port  # raises on a malformed port
        except ValueError:
            raise ValueError("the webhook URL is not valid") from None
    events_raw = src["events"]
    if isinstance(events_raw, str):
        events_raw = [events_raw]
    events: list[str] = []
    for ev in events_raw or []:
        ev = str(ev).strip()
        if ev not in KNOWN_EVENTS:
            raise ValueError(f"unknown alert event: {ev}")
        if ev not in events:
            events.append(ev)
    enabled = bool(src["enabled"])
    if enabled and not url:
        raise ValueError("enter the webhook URL to turn alerts on")
    if enabled and not events:
        raise ValueError("choose at least one alert event")
    return {"enabled": enabled, "webhook_url": url, "events": events}


def build_payload(*, mac: str, ip: str = "", hostname: str = "",
                  vendor: str = "", source: str = "dhcp",
                  state: str = "pending",
                  ts: float | None = None) -> dict[str, Any]:
    """The ``device.new`` JSON body. Optional facts are omitted when unknown
    rather than sent empty, so receivers can key off their presence."""
    when = _dt.datetime.fromtimestamp(
        time.time() if ts is None else ts, _dt.timezone.utc)
    payload: dict[str, Any] = {
        "event": "device.new",
        "timestamp": when.isoformat(),
        "mac": mac.lower(),
        "source": source,          # "dhcp" | "arp"
        "state": state,            # "pending" | "blocked" | "unmanaged"
    }
    if ip:
        payload["ip"] = ip
    if hostname and hostname != "*":
        payload["hostname"] = hostname
    if vendor:
        payload["vendor"] = vendor
    return payload


def test_payload(ts: float | None = None) -> dict[str, Any]:
    """Body for the dashboard's "send test" button — clearly marked, and it
    carries no real device facts."""
    when = _dt.datetime.fromtimestamp(
        time.time() if ts is None else ts, _dt.timezone.utc)
    return {"event": "test", "timestamp": when.isoformat(),
            "message": "Netrex webhook test — new-device alerts are wired up."}


def _urllib_transport(url: str, payload: dict[str, Any],
                      timeout: float) -> int:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": "Netrex"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return int(resp.status)


def _scrub(text: str, url: str) -> str:
    """Remove the webhook URL (and its path/query, where tokens live) from
    error text before it is logged anywhere."""
    out = text
    if url:
        out = out.replace(url, "<webhook>")
        parsed = urllib.parse.urlparse(url)
        for secret in (parsed.path, parsed.query):
            if secret and len(secret) > 1:
                out = out.replace(secret, "<webhook>")
    return out[:200]


def deliver(url: str, payload: dict[str, Any], *,
            transport: Transport | None = None,
            timeout: float = TIMEOUT_S,
            sleeper: Callable[[float], None] = time.sleep,
            ) -> tuple[bool, str]:
    """POST ``payload`` to ``url``; one retry on failure.

    Synchronous — callers run it in a thread. Returns ``(ok, error)`` where
    ``error`` is plain and guaranteed free of the URL. A 4xx is not retried
    (the receiver rejected the request itself; sending it again unchanged
    only adds noise), a 5xx / network error is."""
    send = transport or _urllib_transport
    error = ""
    for attempt in (1, 2):
        try:
            status = send(url, payload, timeout)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            error = f"the webhook answered HTTP {status}"
        except Exception as exc:  # noqa: BLE001 — report, never raise
            error = _scrub(f"{type(exc).__name__}: {exc}", url)
            status = 0
        else:
            if 200 <= status < 300:
                return True, ""
            error = f"the webhook answered HTTP {status}"
        if 400 <= status < 500:
            break
        if attempt == 1:
            sleeper(1.0)
    return False, error or "delivery failed"
