"""Saving tab: video marking, dnsmasq lines, per-device tc classes, ping
protection, the master switch, wiring."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from quota import db as _db
from quota.dns_rules import (DnsRuleManager, SCHEDULE_NFTSET,
                             render_schedule_sites, render_video_sites)
from quota.service import QuotaService
from quota.shaping import TcShaper
from quota.video_saver import (DEFAULT_MBPS, VIDEO_DOMAINS, VIDEO_MARK,
                               VIDEO_NFTSET, VideoMarker, device_rate)
from tests.test_shaping import FakeTc, entry, make_cfg

MARK = "0x4000000/0x4000000"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _opt(argv: list[str], key: str) -> str:
    return argv[argv.index(key) + 1]


def _mbit(argv: list[str], key: str) -> float:
    return float(_opt(argv, key).removesuffix("mbit"))


def _classes(fake: FakeTc, dev: str, parent: str) -> list[list[str]]:
    return [a for a in fake.calls if a[:3] == ["tc", "class", "add"]
            and _opt(a, "dev") == dev and _opt(a, "parent") == parent]


def _shape(rate_map, total_down=100.0, total_up=20.0, fake=None, ping=False,
           **kw):
    fake = fake or FakeTc()
    shaper = TcShaper(make_cfg(), run_command=fake)
    shaper.start()
    shaper.ping_guard = ping
    shaper.update_state(rate_map, True, total_down, total_up, **kw)
    return shaper, fake


# ---------------------------------------------------------------- tc: the split

def test_only_video_is_slowed_and_the_device_keeps_its_speed():
    e = {**entry("192.168.2.100", 1, 1, down=10, up=5), "video": 1.5}
    shaper, fake = _shape([e])
    assert shaper.applied
    device = _classes(fake, "eth0", "1:0x301")[0]
    assert _opt(device, "classid") == "1:0x8001" and _mbit(device, "ceil") == 10
    rest, video = _classes(fake, "eth0", "1:0x8001")
    assert _mbit(rest, "ceil") == 10          # everything else: full speed
    assert _mbit(video, "ceil") == 1.5        # video: the chosen speed
    assert _opt(rest, "prio") == "0" and _opt(video, "prio") == "1"
    # guarantees of the two halves never exceed the device's own
    assert _mbit(rest, "rate") + _mbit(video, "rate") <= _mbit(device, "rate") + 1e-6
    # marked packets -> video class, the rest -> the other one; the mark filter
    # comes first and `protocol all` covers IPv4 and IPv6
    base = ("tc", "filter", "add", "dev", "eth0", "parent", "1:0x8001",
            "protocol", "all", "prio")
    assert fake.has(*base, "1", "handle", MARK, "fw", "classid", _opt(video, "classid"))
    assert fake.has(*base, "2", "u32", "match", "u32", "0", "0", "flowid",
                    _opt(rest, "classid"))
    # an inner class holds no queue of its own; both halves do
    assert not fake.has("tc", "qdisc", "add", "dev", "eth0", "parent", "1:0x8001")
    for half in (rest, video):
        assert fake.has("tc", "qdisc", "add", "dev", "eth0", "parent",
                        _opt(half, "classid"))
    # what the phone uploads is untouched
    assert _classes(fake, "ifb0", "1:0x8001") == []


def test_device_without_a_limit_still_gets_its_video_slowed():
    e = {**entry("192.168.2.100", 1, 1), "video": 1.5}
    _, fake = _shape([e])
    rest, video = _classes(fake, "eth0", "1:0x8001")
    assert _mbit(rest, "ceil") == 100 and _mbit(video, "ceil") == 1.5
    assert fake.has("tc", "filter", "add", "dev", "eth0", "parent", "1:",
                    "protocol", "ip", "prio", "2", "u32", "match", "ip", "dst",
                    "192.168.2.100", "flowid", "1:0x8001")


def test_each_device_has_its_own_video_speed():
    _, fake = _shape([
        {**entry("192.168.2.100", 1, 1, down=10), "video": 0.8},
        {**entry("192.168.2.101", 2, 1, down=20), "video": 3},
        entry("192.168.2.102", 3, 2, down=30)])
    speeds = {}
    ids = set()
    for dev in ("1:0x8001", "1:0x8002", "1:0x8003"):
        halves = _classes(fake, "eth0", dev)
        ids |= {_opt(a, "classid") for a in halves}
        speeds[dev] = _mbit(halves[1], "ceil") if halves else None
    assert speeds == {"1:0x8001": 0.8, "1:0x8002": 3, "1:0x8003": None}
    assert len(ids) == 4  # no classid is used twice


def test_no_split_when_the_device_is_already_slower_than_its_video_speed():
    _, fake = _shape([{**entry("192.168.2.100", 1, 1, down=1), "video": 1.5}])
    assert _classes(fake, "eth0", "1:0x8001") == []
    assert fake.has("tc", "qdisc", "add", "dev", "eth0", "parent", "1:0x8001")


def test_changing_the_video_speed_rebuilds_and_same_state_does_not():
    e = {**entry("192.168.2.100", 1, 1, down=10), "video": 1.5}
    shaper, fake = _shape([e])
    before = len(fake.calls)
    shaper.update_state([dict(e)], True, 100.0, 20.0)
    assert len(fake.calls) == before
    shaper.update_state([{**e, "video": 3}], True, 100.0, 20.0)
    assert len(fake.calls) > before
    assert _mbit(_classes(fake, "eth0", "1:0x8001")[-1], "ceil") == 3


def test_kernel_without_mark_filter_keeps_the_ordinary_speed_limits():
    class NoFw(FakeTc):
        def __call__(self, argv):
            self.calls.append(argv)
            return (2, "Unknown filter \"fw\"") if "fw" in argv else (0, "")

    shaper, fake = _shape([{**entry("192.168.2.100", 1, 1, down=10), "video": 1.5}],
                          fake=NoFw())
    assert shaper.available and shaper.applied
    assert shaper.video_supported is False
    last_root = max(i for i, a in enumerate(fake.calls)
                    if a[:3] == ["tc", "qdisc", "del"])
    final = fake.calls[last_root:]
    assert any("1:0x8001" in a and "10mbit" in a for a in final)
    assert not any("fw" in a or "1:0x4000" in a for a in final)


# ------------------------------------------------- tc: caps above the line speed

def test_ping_protection_never_lets_devices_flood_the_line():
    """An HTB class under its ``rate`` always sends, so five phones at 10 Mbps
    on a 30 Mbps line used to pull 50 and fill the modem's queue (bad ping).
    The guarantees must fit the line; each phone alone still reaches its cap."""
    _, fake = _shape([entry(f"192.168.2.{100 + i}", i, i, down=10, up=5)
                      for i in range(1, 6)], total_down=30, total_up=6, ping=True)
    for dev, line, cap in (("eth0", 30, 10), ("ifb0", 6, 5)):
        users = _classes(fake, dev, "1:100")
        leaves = [c for i in range(1, 6)
                  for c in _classes(fake, dev, f"1:0x30{i}")]
        assert len(leaves) == 5
        assert sum(_mbit(c, "rate") for c in leaves) <= line + 0.01
        assert sum(_mbit(c, "rate") for c in users) <= line + 0.01
        assert {_mbit(c, "ceil") for c in leaves} == {cap}


def test_without_ping_protection_every_guarantee_is_the_devices_own_cap():
    """The switch off must give exactly the tree of the versions before it."""
    devs = [entry(f"192.168.2.{100 + i}", i, i, down=10, up=5) for i in range(1, 6)]
    shaper, fake = _shape(devs, total_down=30, total_up=6)
    for dev, line, cap in (("eth0", 30, 10), ("ifb0", 6, 5)):
        assert {_mbit(c, "rate") for c in _classes(fake, dev, "1:100")} == {line}
        assert {_mbit(c, "rate") for i in range(1, 6)
                for c in _classes(fake, dev, f"1:0x30{i}")} == {cap}
    before = len(fake.calls)
    shaper.ping_guard = True       # switching it rebuilds the tree at once
    assert not shaper.applied
    shaper.update_state(devs, True, 30, 6)
    assert shaper.applied and len(fake.calls) > before


def test_video_saver_alone_never_guarantees_an_unlimited_device_the_line():
    """Such a device had no class (and no guarantee) before the saver. Giving
    it the whole line as ``rate`` would let six phones flood a 30 Mbps line."""
    _, fake = _shape([{**entry(f"192.168.2.{100 + i}", i, i), "video": 1.5}
                      for i in range(1, 7)], total_down=30, total_up=6)
    leaves = [c for i in range(1, 7) for c in _classes(fake, "eth0", f"1:0x30{i}")]
    assert len(leaves) == 6 and {_mbit(c, "ceil") for c in leaves} == {30}
    assert sum(_mbit(c, "rate") for c in leaves) <= 30.01
    assert sum(_mbit(c, "rate") for c in _classes(fake, "eth0", "1:100")) <= 30.01


# -------------------------------------------------------------- nft: the marking

def _marker(version="Compile time options: IPv6 nftset auth", fail=()):
    scripts, cmds, clock = [], [], [0.0]

    def script(text):
        scripts.append(text)
        return "script" not in fail

    def command(argv):
        cmds.append(argv)
        if argv[0] == "dnsmasq":
            return 0, version
        return (1, "No such file") if "list" in fail else (0, "{}")
    return VideoMarker(script, command, lambda: clock[0]), scripts, cmds, clock


def test_marking_covers_both_ip_families_and_never_drops():
    marker, scripts, _, _ = _marker()
    assert marker.sync(True)
    text = scripts[0]
    assert re.search(r"ip saddr @video4 .*meta mark set meta mark \| 0x04000000", text)
    assert re.search(r"ip6 saddr @video6 .*meta mark set meta mark \| 0x04000000", text)
    assert VIDEO_MARK == 0x4000000
    assert "drop" not in text and "flush table" not in text


def test_marking_is_programmed_once_and_rebuilt_if_wiped():
    fail = set()
    marker, scripts, cmds, clock = _marker(fail=fail)
    marker.sync(True)
    marker.sync(True)
    assert len(scripts) == 1 and cmds == []
    clock[0] = 120.0
    marker.sync(True)           # periodic check: still there
    assert len(scripts) == 1 and len(cmds) == 1
    fail.add("list")
    clock[0] = 240.0
    assert marker.sync(True)    # someone ran `nft flush ruleset`
    assert len(scripts) == 2


def test_turning_off_stops_marking_but_keeps_the_addresses():
    marker, scripts, _, _ = _marker()
    assert marker.sync(False) and scripts == []   # never created: nothing to do
    marker.sync(True)
    marker.sync(False)
    assert scripts[-1] == "flush chain inet quota_video forward\n"


def test_failed_program_is_retried_next_time():
    fail = {"script"}
    marker, scripts, _, _ = _marker(fail=fail)
    assert marker.sync(True) is False
    fail.clear()
    assert marker.sync(True) is True and len(scripts) == 2


@pytest.mark.parametrize("version,ok", [
    ("Compile time options: ipset nftset auth", True),
    ("Compile time options: ipset no-nftset auth", False),
    ("Compile time options: ipset auth", False)])
def test_dnsmasq_support_is_checked_before_writing(version, ok):
    marker, _, _, _ = _marker(version)
    assert marker.dnsmasq_supported() is ok


def test_stats_reads_addresses_and_bytes():
    doc = {"nftables": [
        {"metainfo": {}},
        {"set": {"name": "video4", "elem": [{"elem": {"val": "1.1.1.1"}}, "2.2.2.2"]}},
        {"set": {"name": "video6"}},
        {"counter": {"name": "video_down", "packets": 3, "bytes": 4500}}]}
    marker = VideoMarker(lambda s: True, lambda a: (0, json.dumps(doc)))
    assert marker.stats() == {"addresses": 2, "bytes": 4500}
    assert VideoMarker(lambda s: True, lambda a: (0, "oops")).stats() == {
        "addresses": 0, "bytes": 0}


def test_device_rate():
    assert device_rate(None, 1.5) == 1.5
    assert device_rate(0.0, 1.5) == 0.0      # video at full speed
    assert device_rate(3.0, 1.5) == 3.0


# ---------------------------------------------------------------- dnsmasq lines

def _sets_for(name: str, *texts: str) -> str:
    """The sets dnsmasq would use for ``name``: the most specific line wins."""
    best = ("", "")
    for line in "\n".join(texts).splitlines():
        if not line.startswith("nftset=/"):
            continue
        *domains, sets = line[len("nftset=/"):].split("/")
        for d in domains:
            if (name == d or name.endswith("." + d)) and len(d) > len(best[0]):
                best = (d, sets)
    return best[1]


def test_built_in_video_servers_are_valid_and_leave_site_pages_alone():
    text = render_video_sites(VIDEO_DOMAINS)
    for d in VIDEO_DOMAINS:
        assert _sets_for("a." + d, text) == VIDEO_NFTSET
    for page in ("www.youtube.com", "www.tiktok.com", "www.facebook.com",
                 "web.whatsapp.com"):
        assert _sets_for(page, text) == ""


def test_sites_shared_with_the_schedule_list_feed_both_features():
    schedule = ["fbcdn.net", "cdn.googlevideo.com", "tiktok.com"]
    video = ["fbcdn.net", "googlevideo.com", "v16.tiktok.com"]
    texts = (render_schedule_sites(schedule, video),
             render_video_sites(video, schedule))
    for name in ("x.fbcdn.net", "a.cdn.googlevideo.com", "v16.tiktok.com"):
        sets = _sets_for(name, *texts)
        assert VIDEO_NFTSET in sets and SCHEDULE_NFTSET in sets, name
    assert _sets_for("r1.googlevideo.com", *texts) == VIDEO_NFTSET
    assert _sets_for("www.tiktok.com", *texts) == SCHEDULE_NFTSET


def test_manager_writes_the_file_only_when_needed(tmp_path):
    mgr = DnsRuleManager(conf_dir=str(tmp_path), reload_dnsmasq=False)
    path = tmp_path / "quota-video.conf"
    mgr.apply([], [], [], {}, video_sites=None)
    mgr.apply([], [], [], {}, video_sites=[])
    assert not path.exists()
    assert mgr.apply([], [], [], {}, video_sites=["googlevideo.com"]) is True
    assert "googlevideo.com" in path.read_text(encoding="utf-8")
    assert mgr.apply([], [], [], {}, video_sites=["googlevideo.com"]) is False
    mgr.apply([], [], [], {}, video_sites=[])
    assert "nftset" not in path.read_text(encoding="utf-8")


def test_external_dns_mode_writes_no_video_servers(tmp_path):
    mgr = DnsRuleManager(conf_dir=str(tmp_path), reload_dnsmasq=False)
    mgr.apply([], [], [], {}, external_dns=True, video_sites=["googlevideo.com"])
    assert not (tmp_path / "quota-video.conf").exists()


# --------------------------------------------------------------- settings + wiring

def test_settings_defaults_validation_and_persistence(tmp_path):
    async def go():
        database = _db.Database(tmp_path / "v.db")
        await database.connect()
        try:
            service = QuotaService(database, timezone="UTC")
            assert await service.get_saver() == {
                "enabled": True, "ping": True, "video": True,
                "mbps": DEFAULT_MBPS, "sites": []}
            got = await service.set_saver(
                ping=False, mbps=3,
                sites=["*.Video.Example.com", "video.example.com", ""])
            assert got == {"enabled": True, "ping": False, "video": True,
                           "mbps": 3.0, "sites": ["video.example.com"]}
            # the master switch keeps every choice under it
            got = await service.set_saver(enabled=False)
            assert got == {"enabled": False, "ping": False, "video": True,
                           "mbps": 3.0, "sites": ["video.example.com"]}
            for bad in ({"mbps": 0}, {"mbps": float("nan")}, {"sites": ["no way"]}):
                with pytest.raises(ValueError):
                    await service.set_saver(enabled=True, **bad)
            assert await service.get_saver() == got  # nothing half-saved
        finally:
            await database.close()
    _run(go())


def _gateway(tmp_path, own_video, shaping):
    """A Gateway with one leased phone, a fake shaper and a fake nft."""
    from run import Gateway
    from tests.test_run_wiring import _cancel_maintenance, _cfg, _get_loop
    loop = _get_loop()
    gw = Gateway(_cfg(tmp_path), internet_probe=lambda: True)
    loop.run_until_complete(gw.startup())
    _cancel_maintenance(gw)
    calls = []

    class Shaper:
        available = True

        def start(self): pass

        def stop(self): pass

        def update_state(self, rate_map, enabled, total_down, total_up, **kw):
            calls.append((rate_map, enabled, total_down, total_up))

    async def prepare():
        await gw._persist_lease("aa:bb:cc:dd:ee:77", "192.168.2.110")
        dev = await gw.database.get_device(mac="aa:bb:cc:dd:ee:77")
        await gw.database.update_device(dev.id, limit_down_mbps=10.0,
                                        limit_up_mbps=5.0, video_mbps=own_video)
        await gw.service.set_shaping(**shaping)
    loop.run_until_complete(prepare())
    gw.shaper = Shaper()
    gw.video_marker = _marker()[0]
    gw.dns_manager = DnsRuleManager(conf_dir=str(tmp_path / "dns"),
                                    reload_dnsmasq=False)
    return gw, loop, calls


LINE = {"enabled": True, "total_down_mbps": 100.0, "total_up_mbps": 20.0}


@pytest.mark.parametrize("own,expected", [(None, 1.5), (3.0, 3.0), (0.0, None)])
def test_tick_feeds_each_devices_video_speed(tmp_path, own, expected):
    gw, loop, calls = _gateway(tmp_path, own, LINE)
    try:
        loop.run_until_complete(gw._maintenance_tick())
        rate_map, enabled, down, up = calls[-1]
        assert rate_map[0].get("video") == expected
        assert (rate_map[0]["down"], enabled, down, up) == (10.0, True, 100.0, 20.0)
        assert "googlevideo.com" in (tmp_path / "dns" / "quota-video.conf").read_text(
            encoding="utf-8")
        assert loop.run_until_complete(gw._video_status())["state"] == "on"
    finally:
        loop.run_until_complete(gw.shutdown())


@pytest.mark.parametrize("shaping", [
    {"enabled": False},
    {"enabled": True, "total_down_mbps": 0, "total_up_mbps": 0}])
def test_video_saver_works_without_a_line_speed(tmp_path, shaping):
    """It must work by itself: without a line speed only video is limited, and
    the speed caps stay inactive exactly as the dashboard's hint says."""
    gw, loop, calls = _gateway(tmp_path, None, shaping)
    try:
        loop.run_until_complete(gw._maintenance_tick())
        rate_map, enabled, down, up = calls[-1]
        assert enabled is True and down == 1000.0 and up == 0
        assert rate_map[0]["video"] == 1.5 and rate_map[0]["down"] == 0.0
        assert gw._shaping_idle_reason in ("off", "line")
    finally:
        loop.run_until_complete(gw.shutdown())


@pytest.mark.parametrize("off,ping", [
    ({"enabled": False}, False), ({"video": False}, True)])
def test_switching_off_stops_everything(tmp_path, off, ping):
    gw, loop, calls = _gateway(tmp_path, None, LINE)
    try:
        loop.run_until_complete(gw._maintenance_tick())
        assert gw.shaper.ping_guard is True
        loop.run_until_complete(gw.service.set_saver(**off))
        loop.run_until_complete(gw._apply_saver_now())
        assert gw.shaper.ping_guard is ping
        assert "video" not in calls[-1][0][0]
        assert calls[-1][0][0]["down"] == 10.0     # the speed limit stays
        assert "nftset" not in (tmp_path / "dns" / "quota-video.conf").read_text(
            encoding="utf-8")
        assert loop.run_until_complete(gw._video_status())["state"] == "off"
    finally:
        loop.run_until_complete(gw.shutdown())


def test_off_from_the_start_touches_nothing(tmp_path):
    gw, loop, calls = _gateway(tmp_path, 3.0, LINE)
    gw.video_marker, scripts, cmds, _ = _marker()
    try:
        loop.run_until_complete(gw.service.set_saver(enabled=False))
        loop.run_until_complete(gw._maintenance_tick())
        assert scripts == [] and cmds == []
        assert not (tmp_path / "dns" / "quota-video.conf").exists()
        assert "video" not in calls[-1][0][0] and gw.shaper.ping_guard is False
    finally:
        loop.run_until_complete(gw.shutdown())


def test_old_dnsmasq_gets_no_file_and_says_why(tmp_path):
    gw, loop, calls = _gateway(tmp_path, None, LINE)
    gw.video_marker = _marker("Compile time options: ipset auth")[0]
    try:
        loop.run_until_complete(gw._maintenance_tick())
        assert "video" not in calls[-1][0][0]
        assert not (tmp_path / "dns" / "quota-video.conf").exists()
        assert loop.run_until_complete(gw._video_status())["state"] == "no_nftset"
    finally:
        loop.run_until_complete(gw.shutdown())
