"""New/unknown-device webhook alert (issue #132): config, noise rules, API."""

from __future__ import annotations

import asyncio
import urllib.error

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from quota import alerts as al
from quota import db as _db
from quota.engine import SnapshotHolder
from quota.service import QuotaService

URL = "https://hooks.example.com/secret-token-123"
MAC = "aa:bb:cc:dd:ee:01"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeTransport:
    def __init__(self, statuses=(200,)):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, payload, timeout):
        self.calls.append((url, payload, timeout))
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, Exception):
            raise status
        return status


async def _setup(tmp_path, transport=None, enabled=True):
    database = _db.Database(tmp_path / "alert.db")
    await database.connect()
    service = QuotaService(database, timezone="Africa/Cairo")
    service._alert_transport = transport or FakeTransport()
    if enabled:
        await service.set_alert_config(
            {"enabled": True, "webhook_url": URL, "events": ["device.new"]})
    return database, service


async def _drain(service):
    tasks = list(getattr(service, "_alert_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks)


# -- config validation -------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"enabled": True, "webhook_url": ""},
    {"enabled": True, "webhook_url": "not-a-url"},
    {"enabled": True, "webhook_url": "ftp://example.com/hook"},
    {"enabled": True, "webhook_url": "https://"},
    {"enabled": True, "webhook_url": "https://exa mple.com/hook"},
    {"enabled": False, "webhook_url": "javascript:alert(1)"},
    {"enabled": True, "webhook_url": URL, "events": []},
    {"enabled": True, "webhook_url": URL, "events": ["device.gone"]},
])
def test_invalid_configs_rejected(bad):
    with pytest.raises(ValueError):
        al.normalize(bad)


def test_defaults_off_and_disabled_needs_no_url():
    assert al.normalize({}) == {"enabled": False, "webhook_url": "",
                                 "events": ["device.new"]}
    cfg = al.normalize({"enabled": False, "webhook_url": URL})
    assert cfg["enabled"] is False and cfg["webhook_url"] == URL


# -- payload + delivery ------------------------------------------------------

def test_payload_shape():
    p = al.build_payload(mac=MAC.upper(), ip="192.168.2.50",
                         hostname="phone", vendor="Apple", source="arp",
                         state="unmanaged", ts=0)
    assert p["event"] == "device.new" and p["mac"] == MAC
    assert p["ip"] == "192.168.2.50" and p["hostname"] == "phone"
    assert p["vendor"] == "Apple" and p["source"] == "arp"
    assert p["state"] == "unmanaged" and p["timestamp"].startswith("1970-")
    bare = al.build_payload(mac=MAC, hostname="*")
    assert "ip" not in bare and "hostname" not in bare and "vendor" not in bare


def test_deliver_retries_once_on_5xx_but_not_4xx():
    flaky = FakeTransport((500, 200))
    ok, err = al.deliver(URL, {"event": "test"}, transport=flaky,
                         sleeper=lambda _s: None)
    assert ok and not err and len(flaky.calls) == 2

    rejected = FakeTransport((404,))
    ok, err = al.deliver(URL, {"event": "test"}, transport=rejected,
                         sleeper=lambda _s: None)
    assert not ok and "404" in err and len(rejected.calls) == 1


def test_deliver_error_never_contains_url():
    boom = FakeTransport((urllib.error.URLError(f"cannot reach {URL}"),))
    ok, err = al.deliver(URL, {"event": "test"}, transport=boom,
                         sleeper=lambda _s: None)
    assert not ok and URL not in err and "secret-token-123" not in err


# -- noise rules -------------------------------------------------------------

def test_alerts_once_per_new_mac(tmp_path):
    async def main():
        transport = FakeTransport()
        database, service = await _setup(tmp_path, transport)
        dev = await database.upsert_device(MAC, name="")
        assert await service.notify_new_device(
            MAC, "192.168.2.50", hostname="phone", just_registered=True)
        await _drain(service)
        assert len(transport.calls) == 1
        url, payload, timeout = transport.calls[0]
        assert url == URL and timeout <= 5
        assert payload["event"] == "device.new" and payload["mac"] == MAC
        assert payload["hostname"] == "phone" and payload["state"] == "pending"
        # Renewal / re-appearance / restart: the DB claim blocks re-alerts.
        assert not await service.notify_new_device(
            MAC, "192.168.2.50", just_registered=True)
        assert not await service.notify_new_device(MAC, "192.168.2.50")
        await _drain(service)
        assert len(transport.calls) == 1
        assert dev.mac == MAC
        await database.close()
    _run(main())


def test_no_alert_for_known_device(tmp_path):
    async def main():
        transport = FakeTransport()
        database, service = await _setup(tmp_path, transport, enabled=False)
        # Registered BEFORE the feature was enabled: never alerts after.
        await database.upsert_device(MAC, name="")
        await service.set_alert_config({"enabled": True, "webhook_url": URL})
        assert not await service.notify_new_device(MAC, "192.168.2.50")
        await _drain(service)
        assert transport.calls == []
        await database.close()
    _run(main())


def test_no_alert_while_disabled_and_claim_not_taken(tmp_path):
    async def main():
        transport = FakeTransport()
        database, service = await _setup(tmp_path, transport, enabled=False)
        assert not await service.notify_new_device(
            MAC, "192.168.2.50", source="arp", state="unmanaged")
        await service.set_alert_config({"enabled": True, "webhook_url": URL})
        assert await service.notify_new_device(
            MAC, "192.168.2.50", source="arp", state="unmanaged")
        await _drain(service)
        assert len(transport.calls) == 1
        assert transport.calls[0][1]["source"] == "arp"
        await database.close()
    _run(main())


def test_no_alert_for_guest_voucher_device(tmp_path):
    async def main():
        transport = FakeTransport()
        database, service = await _setup(tmp_path, transport)
        voucher = await database.create_guest_voucher("TESTCODE", 1.0)
        await database.conn.execute(
            "UPDATE guest_vouchers SET used_mac=? WHERE code=?",
            (MAC, voucher.code))
        await database.conn.commit()
        assert not await service.notify_new_device(
            MAC, "192.168.2.50", just_registered=True)
        await _drain(service)
        assert transport.calls == []
        await database.close()
    _run(main())


def test_no_alert_for_guest_vlan_device(tmp_path):
    async def main():
        transport = FakeTransport()
        database, service = await _setup(tmp_path, transport)
        await service.set_guest_vlan_config(
            {"enabled": True, "vlan_id": 20, "gateway_ip": "10.255.1.1",
             "prefix": 24})
        assert not await service.notify_new_device(
            MAC, "10.255.1.50", just_registered=True)
        # The same MAC on the real LAN still alerts.
        assert await service.notify_new_device(
            MAC, "192.168.2.50", just_registered=True)
        await _drain(service)
        assert len(transport.calls) == 1
        await database.close()
    _run(main())


def test_delivery_failure_logged_without_url(tmp_path):
    async def main():
        transport = FakeTransport(
            (urllib.error.URLError(f"boom {URL}"),))
        database, service = await _setup(tmp_path, transport)
        assert await service.notify_new_device(
            MAC, "192.168.2.50", source="arp", state="unmanaged")
        await _drain(service)
        events = await database.list_events(20)
        failures = [e for e in events if "could not be delivered" in e["message"]]
        assert len(failures) == 1 and MAC in failures[0]["message"]
        assert all(URL not in e["message"] and "secret-token-123" not in e["message"]
                   for e in events)
        await database.close()
    _run(main())


def test_deleted_device_can_alert_again(tmp_path):
    async def main():
        transport = FakeTransport()
        database, service = await _setup(tmp_path, transport)
        dev = await database.upsert_device(MAC, name="")
        assert await service.notify_new_device(MAC, just_registered=True)
        await _drain(service)
        await database.delete_device(dev.id)
        await database.upsert_device(MAC, name="")
        assert await service.notify_new_device(MAC, just_registered=True)
        await _drain(service)
        assert len(transport.calls) == 2
        await database.close()
    _run(main())


# -- API ---------------------------------------------------------------------

def test_api_round_trip_and_test_send(tmp_path):
    database = _db.Database(tmp_path / "api.db")
    service = QuotaService(database, timezone="Africa/Cairo")
    transport = FakeTransport()
    service._alert_transport = transport
    _run(database.connect())
    app = create_app(database, service, SnapshotHolder())
    with TestClient(app) as c:
        assert c.get("/api/network/alerts").status_code == 401
        c.post("/api/login", json={"password": "admin"})
        assert c.get("/api/network/alerts").json()["enabled"] is False
        r = c.post("/api/network/alerts",
                   json={"enabled": True, "webhook_url": URL})
        assert r.status_code == 200, r.text
        assert r.json()["events"] == ["device.new"]
        assert c.post("/api/network/alerts",
                      json={"enabled": True, "webhook_url": "nope"}
                      ).status_code == 400
        # Send-test uses the saved URL and marks the payload as a test.
        r = c.post("/api/network/alerts/test", json={})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert transport.calls[-1][0] == URL
        assert transport.calls[-1][1]["event"] == "test"
        # An unsaved draft URL can be tested too.
        r = c.post("/api/network/alerts/test",
                   json={"webhook_url": "https://ntfy.example/topic"})
        assert r.status_code == 200
        assert transport.calls[-1][0] == "https://ntfy.example/topic"
        # Failure: 502, and the URL/token never echoes back.
        service._alert_transport = FakeTransport(
            (urllib.error.URLError(f"down {URL}"),))
        r = c.post("/api/network/alerts/test", json={})
        assert r.status_code == 502
        assert "secret-token-123" not in r.text
    _run(database.close())
