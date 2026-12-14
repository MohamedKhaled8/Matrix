"""Dashboard (web/) guards: served, cache-safe, CSP-clean, self-contained, i18n parity."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from quota import db as _db
from quota.engine import SnapshotHolder
from quota.service import QuotaService

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "web"


def _css():
    return list((UI / "css").rglob("*.css"))


def _js():
    return list((UI / "js").rglob("*.js"))


@pytest.fixture
def client(tmp_path):
    loop = asyncio.new_event_loop()
    database = _db.Database(tmp_path / "ui.db")
    service = QuotaService(database, timezone="Africa/Cairo")
    loop.run_until_complete(database.connect())
    app = create_app(database, service, SnapshotHolder())
    with TestClient(app) as c:
        yield c
    loop.run_until_complete(database.close())
    loop.close()


def test_ui_index_served_with_revalidation(client):
    r = client.get("/")
    assert r.status_code == 200 and "Netrex" in r.text and "js/main.js" in r.text
    assert "no-store" in r.headers["cache-control"]  # the page itself is never cached
    assert "script-src 'self'" in r.headers["content-security-policy"]


def test_ui_js_and_fonts_served(client):
    r = client.get("/js/main.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"  # revalidate after an update
    f = client.get("/fonts/inter-latin.woff2")
    assert f.status_code == 200 and f.content[:4] == b"wOF2"
    assert client.get("/logo.svg").status_code == 200
    assert client.get("/css/tokens.css").headers["cache-control"] == "no-cache"
    assert client.get("/assets/pub.css").headers["cache-control"] == "no-cache"


def test_old_ui_addresses_redirect_to_the_root(client):
    for old, new in (("/ui", "/"), ("/ui/", "/"), ("/ui/js/main.js", "/js/main.js"), ("/ui/css/tokens.css", "/css/tokens.css")):
        r = client.get(old, follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == new, old
    assert client.get("/ui/", follow_redirects=True).status_code == 200


def test_classic_dashboard_is_gone():
    for f in ("assets/app.js", "assets/styles.css"):
        assert not (UI / f).exists(), f
    assert not (UI / "ui").exists()


def test_index_has_no_inline_script_or_handlers():
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)
    assert not re.search(r"\son\w+\s*=", html)


def test_no_external_urls_in_ui_sources():
    # strict CSP: fonts/scripts/styles must all be self-hosted
    for p in _css() + _js() + [UI / "index.html"]:
        txt = p.read_text(encoding="utf-8")
        for m in re.finditer(r"https?://[^\s\"')]+", txt):
            assert m.group(0).startswith("http://www.w3.org/"), f"{p.name}: {m.group(0)}"


def test_relative_references_resolve():
    for p in _css():
        for m in re.finditer(r"url\(([^)]+)\)", p.read_text(encoding="utf-8")):
            ref = m.group(1).strip("\"'")
            if ref.startswith("#") or ref.startswith("data:"):
                continue  # in-document SVG fragment, not a file
            assert (p.parent / ref).resolve().exists(), f"{p.name}: {ref}"
    for p in _js():
        for m in re.finditer(r"from \"(\.[^\"]+)\"", p.read_text(encoding="utf-8")):
            assert (p.parent / m.group(1)).resolve().exists(), f"{p.name}: {m.group(1)}"
    html = (UI / "index.html").read_text(encoding="utf-8")
    for ref in re.findall(r"(?:href|src)=\"([^\"#]+)\"", html):
        assert (UI / ref.split("?")[0]).exists(), ref


def _keys(lang: str) -> set[str]:
    txt = (UI / "js" / "i18n" / f"{lang}.js").read_text(encoding="utf-8")
    # key followed by a quoted value; keys may be bare (app:) or quoted ("nav.main":)
    return set(re.findall(r"(?:^|,)\s*\"?([\w.]+)\"?\s*:\s*\"", txt, flags=re.M))


def test_i18n_arabic_and_english_have_same_keys():
    en, ar = _keys("en"), _keys("ar")
    assert len(en) > 60
    assert en == ar, f"missing in ar: {en - ar}; missing in en: {ar - en}"


def test_every_translation_key_used_exists():
    en = _keys("en")
    used: set[str] = set()
    for p in _js():
        if "i18n" in p.parts:
            continue
        used |= set(re.findall(r"\bt\(\"([\w.]+)\"\)", p.read_text(encoding="utf-8")))
    assert not (used - en), f"undefined keys: {used - en}"


def test_vpn_page_only_calls_endpoints_that_exist():
    """The new VPN page must hit the exact routes the gateway exposes (no drift)."""
    app_src = (ROOT / "api" / "app.py").read_text(encoding="utf-8")
    routes = {re.sub(r"\{\w+\}", "{}", m) for m in re.findall(r"@app\.\w+\(\"(/api/vpn[^\"]*)\"", app_src)}
    js = (UI / "js" / "core" / "vpn.js").read_text(encoding="utf-8")
    used = {re.sub(r"\$\{[^}]+\}", "{}", m).split("?")[0] for m in re.findall(r"[\"`](/api/vpn[^\"`]*)[\"`]", js)}
    assert used, "no VPN endpoints found in core/vpn.js"
    assert used <= routes, f"unknown endpoints: {used - routes}"


def test_guest_voucher_admin_ui_uses_existing_admin_routes():
    app_src = (ROOT / "api" / "app.py").read_text(encoding="utf-8")
    page = (UI / "js" / "pages" / "network.js").read_text(encoding="utf-8")
    assert 'api.post("/api/guest/vouchers"' in page
    assert 'api.get("/api/guest/vouchers")' in page
    assert '/api/guest/vouchers/${' in page
    assert '@app.post("/api/guest/vouchers"' in app_src
    assert '@app.get("/api/guest/vouchers"' in app_src
    assert '@app.post("/api/guest/vouchers/{code}/revoke"' in app_src
    assert 'class: "crow voucher-row"' in page
    styles = (UI / "css" / "components.css").read_text(encoding="utf-8")
    assert ".voucher-row{grid-template-columns:repeat(2,minmax(0,1fr))}" in styles


def test_guest_voucher_portal_has_accessible_safe_redemption_flow():
    portal = (UI / "guest_pending.html").read_text(encoding="utf-8")
    assert 'id="voucher-form"' in portal
    assert 'aria-live="polite"' in portal
    assert "fetch('/api/guest/voucher/redeem'" in portal
    assert "JSON.stringify({ code: voucherCode.value.trim() })" in portal
    assert "Retry-After" in portal
    assert "safeContinueUrl" in portal
    assert "voucher_code" not in portal


def test_usage_daily_endpoint(client):
    """Read-only per-day totals feeding the Overview chart."""
    client.post("/api/login", json={"password": "admin"})
    r = client.get("/api/usage/daily?days=7")
    assert r.status_code == 200
    body = r.json()
    assert body["days"] == 7 and isinstance(body["rows"], list)
    assert client.get("/api/usage/daily?days=99999").json()["days"] == 366


def test_usage_daily_requires_login(client):
    assert client.get("/api/usage/daily").status_code == 401


def test_daily_plan_ui_is_wired_and_guarded():
    """The optional daily plan: drawer section, device share, master switch on
    the Quota page, a today line in the people list, and the milestone editor
    that must send the CSRF header."""
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    dp = (web / "js/components/dailyPlan.js").read_text()
    assert "daily-plan/preview" in dp and "dailyMasterCard" in dp
    # unsaved heavy-day edits must survive the drawer's live rebuilds
    assert "heavyDraft" in dp
    ud = (web / "js/components/userDrawer.js").read_text()
    assert "dailySection(" in ud and "deviceShare(" in ud
    assert "dailyMasterCard(" in (web / "js/pages/quota.js").read_text()
    assert "u.daily" in (web / "js/pages/people.js").read_text()
    ms = (web / "milestone.html").read_text()
    assert "/api/milestone/daily-plan" in ms and "'X-QM-CSRF': '1'" in ms
    # the daily editor builds nodes with textContent, never innerHTML of server text
    seg = ms[ms.index("function renderDaily"):ms.index("function ack")]
    assert "innerHTML = '" not in seg.replace("box.innerHTML = '';", "").replace("list.innerHTML = '';", "")


def test_release_notes_are_rendered_not_dumped_as_raw_markdown():
    """The "What's new" dialog turns **bold**, `code`, ### headings and - bullets
    into nodes (never innerHTML) and lets each line pick its own direction."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "web/js/pages/systemTabs.js").read_text(encoding="utf-8")
    assert "export function mdLite" in js and 'dir: "auto"' in js
    assert "mdLite(c.body)" in js and "pre-wrap" not in js[js.index("const details"):js.index("const details") + 600]
    assert ".cl-li" in (root / "web/css/components.css").read_text(encoding="utf-8")


def test_read_only_dialogs_have_one_close_button():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "web/js"
    assert "infoOnly ? null" in (root / "components/dialog.js").read_text(encoding="utf-8")
    assert "infoOnly: true" in (root / "pages/systemTabs.js").read_text(encoding="utf-8")


def test_public_pages_have_a_language_switch():
    """/share and /milestone share one tiny AR/EN switch; every Arabic key used
    in the code has a matching dictionary entry."""
    import re
    web = ROOT / "web" if "ROOT" in globals() else __import__("pathlib").Path(__file__).resolve().parent.parent / "web"
    for page, dic in (("share.html", "i18n-share.js"), ("milestone.html", "i18n-milestone.js")):
        html = (web / page).read_text(encoding="utf-8")
        assert "/assets/pub-i18n.js" in html and f"/assets/{dic}" in html and "QMI.mount(" in html
        d = (web / "assets" / dic).read_text(encoding="utf-8")
        for key in re.findall(r"QMI\.t\((['\"])((?:\\.|(?!\1).)*)\1", html):
            k = key[1].replace('\\"', '"').replace("\\'", "'")
            assert f'"{k}"'.replace('"', '"') in d or k in d.replace('\\"', '"'), f"{page}: missing Arabic for {k!r}"


def test_passkey_ui_is_wired_and_degrades_without_the_server_feature():
    """Passkey screens for the WebAuthn API (quota/passkeys.py): a sign-in button
    on the login card and a card on System > Account. On a gateway without the
    server feature the card hides itself instead of spinning forever."""
    from pathlib import Path
    web = Path(__file__).resolve().parent.parent / "web" / "js"
    lib = (web / "core" / "passkey.js").read_text(encoding="utf-8")
    for path in ("/api/passkeys/register/options", "/api/passkeys/register/verify",
                 "/api/passkeys/login/options", "/api/passkeys/login/verify"):
        assert path in lib
    tabs = (web / "pages" / "systemTabs.js").read_text(encoding="utf-8")
    assert "passkeyCard(ctx)" in tabs and "pk.missing = true" in tabs
    assert "Array.isArray(d.passkeys)" in tabs
    main = (web / "main.js").read_text(encoding="utf-8")
    assert "signInWithPasskey" in main and "hasLocalPasskey()" in main
    # a rejected passkey is a failed login, not an expired session
    assert '!path.startsWith("/api/passkeys/login")' in (web / "core" / "api.js").read_text(encoding="utf-8")


def test_insights_dns_stale_banner_keys_exist():
    """The Insights stale-writer banner keys exist in BOTH locales (the
    banner text names the problem + the last-write time via {x})."""
    en, ar = _keys("en"), _keys("ar")
    for key in ("ins.dns.stale", "ins.dns.never", "ins.dns.lastwrite"):
        assert key in en, f"{key} missing in en"
        assert key in ar, f"{key} missing in ar"
    assert "{x}" in (UI / "js" / "i18n" / "en.js").read_text(encoding="utf-8")


def test_insights_page_renders_dns_stale_banner():
    """insights.js reads the dashboard gateway.dnslog health and renders a
    warn banner (existing .warnbox class only) on the history page."""
    page = (UI / "js" / "pages" / "insights.js").read_text(encoding="utf-8")
    assert "gateway" in page and "dnslog" in page
    assert 't("ins.dns.stale")' in page
    assert 'class: "warnbox"' in page
    assert ".warnbox{" in (UI / "css" / "components.css").read_text(
        encoding="utf-8")


def test_routing_pill_keys_exist():
    """8a: the routing-card note keys exist in both locales and vpn.js
    renders the pill from the server-side effective field."""
    en, ar = _keys("en"), _keys("ar")
    for key in ("vpn.routing.note.off", "vpn.routing.note.shareoff"):
        assert key in en, f"missing in en: {key}"
        assert key in ar, f"missing in ar: {key}"
    page = (UI / "js" / "pages" / "vpn.js").read_text(encoding="utf-8")
    assert "route_vpn_effective" in page
    assert 't("vpn.routing.note.off")' in page
    assert 't("vpn.routing.note.shareoff")' in page


def test_vpn_poll_and_act_refresh_routing():
    """8a follow-up: the 3 s poll AND the connect/disconnect handler both
    reload routing, so the pills + note track a VPN state change while the
    page is open. Before this fix the poll refreshed only status + logs and
    act() refreshed only status + nodes + logs, so after a disconnect the
    hero said "disconnected" while the pills still said "Via VPN"."""
    page = (UI / "js" / "pages" / "vpn.js").read_text(encoding="utf-8")
    poll = re.search(
        r"function ensurePolling.*?Promise\.allSettled\(\[(.*?)\]\)", page, re.S
    )
    assert poll, "ensurePolling refresh not found in vpn.js"
    assert "loadRouting" in poll.group(1), (
        "ensurePolling must reload routing so pills refresh within one poll"
    )
    act = re.search(
        r"async function act.*?Promise\.allSettled\(\[(.*?)\]\)", page, re.S
    )
    assert act, "act() refresh not found in vpn.js"
    assert "loadRouting" in act.group(1), (
        "act() must reload routing so hero connect/disconnect flips pills at once"
    )


def test_overview_disambiguated_average_keys_exist():
    """1a AC1.2: the two "Daily average" labels no longer share identical
    words — each carries its own window qualifier, in BOTH locales."""
    en, ar = _keys("en"), _keys("ar")
    for key in ("ov.avg.period", "ov.chart.avg30"):
        assert key in en, f"missing in en: {key}"
        assert key in ar, f"missing in ar: {key}"
    en_txt = (UI / "js" / "i18n" / "en.js").read_text(encoding="utf-8")
    ar_txt = (UI / "js" / "i18n" / "ar.js").read_text(encoding="utf-8")
    assert "Daily average · this period" in en_txt
    assert "Daily average · last 30 days" in en_txt
    assert "المتوسط اليومي · هذه الفترة" in ar_txt
    assert "المتوسط اليومي · آخر 30 يوم" in ar_txt


def test_overview_hero_used_number_carries_its_window():
    """1a AC1.1: the hero gauge sub wires the existing-but-unused ov.used
    key + the period start date, so the used number states its window.
    The chip (resets/since) is untouched — this checks the g-sub line."""
    en, ar = _keys("en"), _keys("ar")
    assert "ov.used" in en and "ov.used" in ar
    page = (UI / "js" / "pages" / "overview.js").read_text(encoding="utf-8")
    hero = page[page.index("function hero"):page.index("function yLabels")]
    gsub = next(line for line in hero.splitlines() if '"g-sub"' in line)
    # The window label + start date used to sit inside the ring too and
    # overflowed it; they now live in the g-cap caption right under the ring.
    gcap = next(line for line in hero.splitlines() if '"g-cap"' in line)
    assert 't("ov.used")' in gcap, "g-cap must label the used number's window"
    assert "b.period_start" in gcap, "g-cap must carry the period start date"
    # F1 (reviewer NO-GO fix): the old "X of Y" total segment is the only
    # explicit bundle-total statement on Overview — it must survive
    # alongside the window, so the total cannot silently disappear again.
    assert 't("ov.of")' in gsub, "g-sub must keep the bundle total ('X of Y')"
    assert "b.total_gb" in gsub, "g-sub must render the bundle total"


def test_overview_hero_average_is_period_labelled_two_decimals():
    """1a AC1.2/AC1.3 (hero): the hero average uses the disambiguated
    period key and renders with 2 decimals."""
    page = (UI / "js" / "pages" / "overview.js").read_text(encoding="utf-8")
    hero = page[page.index("function hero"):page.index("function yLabels")]
    assert 't("ov.avg.period")' in hero
    assert "num(avg, 2)" in hero


def test_overview_chart_sumrow_names_series_and_avg_two_decimals():
    """1a AC1.3/AC1.4/AC1.5 (chart): the days-tab sumrow keeps the
    "Last 30 days" total, relabels the average with the 30-day key at
    2 decimals, and names the WAN/LAN series it totals."""
    page = (UI / "js" / "pages" / "overview.js").read_text(encoding="utf-8")
    days = page[page.index('chartTab === "days"'):]
    sumrow = days[days.index('"sumrow"'):days.index('class: "chart"')]
    assert 't("ov.chart.total30")' in sumrow, "total keeps its Last 30 days label"
    assert 't("ov.chart.avg30")' in sumrow
    assert "num(total / dd.length, 2)" in sumrow
    assert '"ov.net.wan"' in sumrow and '"ov.net.lan"' in sumrow

def test_firewall_ipv6_error_mapping_and_quarantine_notice():
    """P0-1 UI: the security page maps the structured server 422
    ({code, field, value}) to a translated message instead of showing raw
    Pydantic text, pre-validates v4 client-side, and renders the
    quarantine notice with the dropped fields and the backup location."""
    sec = (UI / "js" / "pages" / "security.js").read_text(encoding="utf-8")
    for key in ("fw.err.ipv6", "fw.err.badCidr", "fw.err.badNumber",
                "fw.quarantined", "fw.quarantined.defaults",
                "fw.quarantined.file"):
        assert f'"{key}"' in sec, key
    assert "fwErr(e.detail)" in sec and "t(key)" in sec
    assert "checkV4(src.value" in sec and "checkV4(dst.value" in sec
    assert 'checkV4(ip.value, "target_ip", true)' in sec
    assert "checkV4(c.dmz" in sec
    assert "st.quarantined || s.quarantined" in sec
    # Quarantine notice: mirror backup path shown when present, and the
    # wording distinguishes factory defaults from the last good config.
    assert "q.backup_file" in sec and 'q.source === "factory_defaults"' in sec
    # GET warnings (legacy-load sanitize) feed the same ignored-entries note.
    assert "state.warnings" in sec
    en = (UI / "js" / "i18n" / "en.js").read_text(encoding="utf-8")
    ar = (UI / "js" / "i18n" / "ar.js").read_text(encoding="utf-8")
    for key in ("fw.err.ipv6", "fw.err.badCidr", "fw.err.badNumber",
                "fw.quarantined", "fw.quarantined.defaults",
                "fw.quarantined.file"):
        assert f'"{key}"' in en and f'"{key}"' in ar, key


def test_vpn_share_ipv6_warning_keys_exist():
    """P0-4 (b): the IPv6-leak warning keys exist in BOTH languages (the
    AR<->EN parity test below also enforces this, but this names the keys)."""
    for key in ("n.share.v6warn", "n.share.v6warn.d", "n.share.v6chip",
                "vpn.v6warn", "i.v6.notunneled"):
        assert key in _keys("en"), key
        assert key in _keys("ar"), key


def test_network_share_row_shows_ipv6_warning():
    """P0-4 (b): the Network page renders the IPv6 warning in the VPN-share
    card / status card render path (static check — the live render is a
    Phase 5 live-box item)."""
    page = (UI / "js" / "pages" / "network.js").read_text(encoding="utf-8")
    assert 't("n.share.v6warn")' in page
    assert 't("n.share.v6warn.d")' in page
    # the share-card warning shows whenever the share switch is on …
    assert "vs.enabled" in page
    # … and the status line is never a bare "On" while the tunnel is up.
    assert "vpnOn" in page


def test_network_share_chip_qualifies_ipv6_when_on():
    """P0-4 (b) / AC4.1: the Network VPN-card header chip never shows a bare
    ON — when the share is on it carries the short IPv4-only qualifier
    (static check — the live render is a Phase 5 live-box item)."""
    page = (UI / "js" / "pages" / "network.js").read_text(encoding="utf-8")
    (chip_line,) = [ln for ln in page.splitlines() if "stChip" in ln and "chip(" in ln]
    assert "vpnOn" in chip_line  # qualified only while the share is on
    assert 't("n.share.v6chip")' in chip_line


def test_vpn_hero_shows_ipv6_warning_when_connected():
    """P0-4 (b): the VPN hero() renders the IPv6 warning while connected —
    the hero is what the household reads as "the VPN is on"."""
    js = (UI / "js" / "pages" / "vpn.js").read_text(encoding="utf-8")
    hero = js[js.index("function hero("):js.index("function nodes(")]
    assert 't("vpn.v6warn")' in hero
    assert "on ?" in hero  # gated on the connected state


def test_internet_v6_card_shows_not_via_vpn():
    """P0-4 (b): the Internet v6 card says "Not via VPN" while the share is
    on (static check — the page wires share state in for this)."""
    page = (UI / "js" / "pages" / "internet.js").read_text(encoding="utf-8")
    assert 't("i.v6.notunneled")' in page
    assert "vpn_share" in page


def test_overview_vpn_tile_shows_ipv6_warning():
    """P0-4 (b): the Overview VPN tile never shows a bare "Connected" — the
    same hero warning key qualifies it."""
    page = (UI / "js" / "pages" / "overview.js").read_text(encoding="utf-8")
    assert 't("vpn.v6warn")' in page


def test_overview_hero_ring_text_is_short_and_contained():
    """The text inside the gauge ring must stay short (number + "X of Y GB")
    and be clipped to the ring's inner circle; the long window caption goes
    under the ring (it overflowed the ring in Arabic)."""
    page = (UI / "js" / "pages" / "overview.js").read_text(encoding="utf-8")
    hero = page[page.index("function hero"):page.index("function yLabels")]
    gsub = next(line for line in hero.splitlines() if '"g-sub"' in line)
    assert 't("ov.used")' not in gsub and 't("ov.since")' not in gsub
    css = (UI / "css" / "components.css").read_text(encoding="utf-8")
    center = next(line for line in css.splitlines() if line.startswith(".g-center{"))
    assert "overflow:hidden" in center and "inset:26px" in center
    sub = next(line for line in css.splitlines() if line.startswith(".g-sub{"))
    assert "white-space:nowrap" in sub and "text-overflow:ellipsis" in sub


def test_clear_history_dialog_two_step_and_wired():
    """Deleting browsing records: the dialog offers 24h/7d/30d/custom/all,
    counts first (dry_run) and only deletes on the second press, says the
    quota is unchanged, and is reachable from the person card, the device
    card and the Insights page (specific device)."""
    comp = (UI / "js" / "components" / "clearHistory.js").read_text(encoding="utf-8")
    for p in ("24h", "7d", "30d", "custom", "all"):
        assert f'"{p}"' in comp
    assert "dry_run: true" in comp
    assert "/history/delete" in comp
    assert 't("ch.quota.note")' in comp
    drawer = (UI / "js" / "components" / "userDrawer.js").read_text(encoding="utf-8")
    assert 'recordsSection("user"' in drawer and 'recordsSection("device"' in drawer
    page = (UI / "js" / "pages" / "insights.js").read_text(encoding="utf-8")
    assert "openClearHistory" in page
    en, ar = _keys("en"), _keys("ar")
    for key in ("ch.title", "ch.open", "ch.confirm", "ch.quota.note",
                "ch.p.24h", "ch.p.7d", "ch.p.30d", "ch.p.custom", "ch.p.all"):
        assert key in en and key in ar, key


def test_people_tags_for_unlimited_and_vpn_state():
    """People page tags unlimited persons/devices and shows the VPN state
    (through / exempt / down / outside / mixed) from the server's per-device
    vpn_route; keys exist in both locales."""
    en, ar = _keys("en"), _keys("ar")
    for key in ("pp.tag.unl", "pp.tag.unl_dev", "pp.vpn.through", "pp.vpn.exempt",
                "pp.vpn.down", "pp.vpn.outside", "pp.vpn.mixed"):
        assert key in en and key in ar, key
    page = (UI / "js" / "pages" / "people.js").read_text(encoding="utf-8")
    for needle in ("u.exempt_quota", "x.bypass", "x.vpn_route", "userVpnChip",
                   'pp.tag.unl_dev', '"pp.vpn." + state'):
        assert needle in page, needle


def test_sidebar_wordmark_hugs_logo_in_rtl():
    """The wordmark must not stretch (flex:1 + direction:ltr pushed it to the far
    left of the header in Arabic); the collapse button takes the free space instead."""
    css = (UI / "css" / "layout.css").read_text(encoding="utf-8")
    wm = re.search(r"^\.wm\{([^}]*)\}", css, re.M).group(1)
    assert "flex:1" not in wm.replace(" ", "")
    btn = re.search(r"^\.collapse-btn\{([^}]*)\}", css, re.M).group(1)
    assert "margin-inline-start:auto" in btn.replace(" ", "")


def test_wan_apply_failure_stays_visible():
    """A failed LAN/WAN switch must leave the reason on the card (not only a
    toast that vanishes) so an ordinary user can see what failed and retry."""
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath(
        "web/js/pages/internetWan.js").read_text(encoding="utf-8")
    assert "s.applyError = e.message" in src
    assert 't("ln.s.applyfail")' in src
    assert "nothingToApply" in src


def test_wan_test_sends_the_wan_card():
    """The PPPoE test must dial on the WAN card typed in the form, not on a
    guessed LAN card (two-NIC layout: wrong card = 'no PPPoE server')."""
    from pathlib import Path
    src = Path(__file__).resolve().parents[1].joinpath(
        "web/js/pages/internetWan.js").read_text(encoding="utf-8")
    assert "/api/wan/test\", { pppoe_user: s.user.trim(), pppoe_password: s.pass, wan_if: s.wanIf.trim() }" in src


def _wan_js() -> str:
    from pathlib import Path
    return Path(__file__).resolve().parents[1].joinpath(
        "web/js/pages/internetWan.js").read_text(encoding="utf-8")


def test_wan_progress_phases_follow_real_status():
    """The apply progress is read from /api/wan, never a timer: run the pure
    phase function in node against realistic statuses."""
    import json
    import re
    import shutil
    import subprocess
    if not shutil.which("node"):
        import pytest
        pytest.skip("node not installed")
    src = _wan_js()
    m = re.search(r"export function progressPhase.*?\n}\n", src, re.S)
    assert m, "progressPhase missing"
    fn = m.group(0).replace("export ", "")
    cases = [
        ("wan", None, False, "restart"),
        ("wan", {"topology": "lan"}, True, "restart"),
        ("wan", {"topology": "wan", "ppp0": "down"}, True, "dial"),
        ("wan", {"topology": "wan", "ppp0": "up", "ppp_ip": "", "internet": False}, True, "ip"),
        ("wan", {"topology": "wan", "ppp0": "up", "ppp_ip": "10.1.1.1", "internet": False}, True, "net"),
        ("wan", {"topology": "wan", "ppp0": "up", "ppp_ip": "10.1.1.1", "internet": True}, True, "done"),
        ("lan", {"topology": "wan"}, True, "restart"),
        ("lan", {"topology": "lan", "internet": False}, True, "back"),
        ("lan", {"topology": "lan", "internet": True}, True, "done"),
    ]
    script = fn + "\n" + "\n".join(
        f"console.log(progressPhase({json.dumps(t)},{json.dumps(w)},{json.dumps(r)}));"
        for t, w, r, _ in cases)
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         check=True).stdout.split()
    assert out == [c[3] for c in cases]


def test_wan_test_message_is_clean_and_translated():
    """No raw RESULT=/DETAIL= lines in the verdict; the technical log sits in a
    collapsed details block; every key used exists in both languages."""
    import re
    from pathlib import Path
    src = _wan_js()
    assert "r.detail" not in src and "script_output" in src
    root = Path(__file__).resolve().parents[1]
    for lang in ("en", "ar"):
        text = root.joinpath(f"web/js/i18n/{lang}.js").read_text(encoding="utf-8")
        for key in ("wan.fix.still-dialing", "wan.t.reused", "wan.t.details",
                    "wan.p.title.wan", "wan.p.title.lan", "wan.p.done.wan",
                    "wan.p.dial", "wan.p.ip", "wan.p.net", "wan.p.timeout"):
            assert re.search(rf'"{re.escape(key)}":', text), (lang, key)


def test_wan_buttons_locked_while_working():
    src = _wan_js()
    assert "disabled: working || nothingToApply" in src  # Apply is disabled, with a reason line, when nothing changed
    assert "testing, msg" in src and "busy: true" in src and "spin()" in src


def test_wan_switch_is_the_only_mode_control():
    """Going back to LAN: there is no separate revert button that left the
    'WAN mode' switch ON. The switch is the single control, and a successful
    apply puts it where the applied mode is (off after LAN)."""
    src = _wan_js()
    assert "wan.revert" not in src
    assert 'apply("lan")' not in src
    assert 's.on = target === "wan"' in src
    assert "s.on = desired" in src  # a failed apply snaps back to the real mode
    from pathlib import Path
    for lang in ("en", "ar"):
        i18n = Path(__file__).resolve().parents[1].joinpath(
            f"web/js/i18n/{lang}.js").read_text(encoding="utf-8")
        assert '"wan.revert"' not in i18n


def test_wan_one_status_one_action():
    """The line card shows ONE status message (no stacked warning boxes), at most one
    primary action, a disabled Apply when nothing changed, and WAN-only tools that
    close with a reason when the box is not in WAN mode."""
    import re
    from pathlib import Path
    src = _wan_js()
    root = Path(__file__).resolve().parents[1]
    assert src.count("statusBox(") == 2  # definition + the single call
    assert 'class: "banner warn"' not in src  # warnings live inside the one status box
    assert "autoRan" not in src and "wan.t.auto" not in src  # no hidden auto-test dialing
    assert "disabled: !renewOk" in src and "!autoDirty" in src  # Save/renew disabled when unchanged / not in WAN
    assert 't("ln.info.lanmode")' in src and 't("ln.info.wanonly")' in src
    page = root.joinpath("web/js/pages/internet.js").read_text(encoding="utf-8")
    assert "/api/wan/renew" not in page and "i.auto" not in page  # renew/auto-renew live in the line card only
    for lang in ("en", "ar"):
        text = root.joinpath(f"web/js/i18n/{lang}.js").read_text(encoding="utf-8")
        used = set(re.findall(r't\("(ln\.[a-z.]+)"\)', src))
        for key in used:
            assert re.search(rf'"{re.escape(key)}":', text), (lang, key)
        for gone in ("wan.b.up", "wan.b.down", "wan.b.pending", "wan.apply.failed", "i.renew.na", "i.auto.na"):
            assert f'"{gone}"' not in text
        assert "Revert to LAN" not in text


def test_wan_status_message_priorities():
    """lineStatus: one message, one reason, one 'what to do'. Run the pure function in node."""
    import json
    import re
    import shutil
    import subprocess
    if not shutil.which("node"):
        import pytest
        pytest.skip("node not installed")
    src = _wan_js()
    fn = (re.search(r"const STEPS = .*?\n(?=let progToken)", src, re.S).group(0) +
          re.search(r"export function lineStatus.*?\n}\n", src, re.S).group(0)).replace("export ", "")
    base = {"p": None, "applying": False, "testing": False, "msg": None, "applyError": "", "dirty": False,
            "restarting": False, "diag": None, "bindingBad": False, "bindingText": "", "desired": True,
            "live": True, "linkUp": True, "internet": True}
    cases = [
        ({}, "ok", "ln.s.online.wan"),
        ({"linkUp": False, "internet": False, "diag": {"code": "router-dialing", "stage": "session"}}, "warn", "ln.s.down.wan"),
        ({"desired": False, "live": False, "internet": False}, "warn", "ln.s.off.lan"),
        ({"desired": False, "live": False}, "ok", "ln.s.online.lan"),
        ({"dirty": True}, "info", "ln.s.dirty"),
        ({"applyError": "boom", "dirty": True}, "warn", "ln.s.applyfail"),
        ({"bindingBad": True, "desired": False, "live": False}, "warn", "ln.s.binding"),
        ({"restarting": True}, "info", "ln.s.restart"),
        # a PPPoE test always runs with an edited form (switch just turned on / password typed):
        # its progress and its result must win over "unapplied edit", or the admin sees nothing
        ({"testing": True, "dirty": True, "desired": False, "live": False}, "info", "ln.s.testing"),
        ({"msg": {"ok": False, "text": "x"}, "dirty": True, "desired": False, "live": False}, "warn", "ln.s.testbad"),
        ({"msg": {"ok": True, "text": "x"}, "applyError": "old", "dirty": True}, "ok", "ln.s.testok"),
        # LAN mode, no internet: "the gateway cannot even see the router" is a different problem from "the router has
        # no internet" (a live box: VMware's Automatic bridge picked the wrong host card and the page said only "no internet")
        ({"desired": False, "live": False, "internet": False, "lanDiag": "router-unreachable", "lanRouter": "192.168.1.1"},
         "warn", "ln.s.norouter.lan"),
        ({"desired": False, "live": False, "internet": False, "lanDiag": "router-ok-no-internet"}, "warn", "ln.s.off.lan"),
    ]
    script = "const t=(k)=>k;\n" + fn + "\n" + "\n".join(
        f"{{const r=lineStatus({json.dumps({**base, **c})});console.log(r.tone+' '+r.head+' '+!!r.todo);}}"
        for c, _, _ in cases)
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout.strip().splitlines()
    assert [o.split()[:2] for o in out] == [[tone, head] for _, tone, head in cases]
    assert out[1].endswith("true")  # a down line always says what to do

    # The "what to do" text is chosen for the machine the gateway runs on (VMware advice vs a real PC with a cable).
    def todo(c):
        sc = "const t=(k)=>k;\n" + fn + f"\nconsole.log(lineStatus({json.dumps({**base, **c})}).todo);"
        return subprocess.run(["node", "-e", sc], capture_output=True, text=True, check=True).stdout.strip()
    lan_nr = {"desired": False, "live": False, "internet": False, "lanDiag": "router-unreachable"}
    assert todo({**lan_nr, "pf": {"family": "vmware"}}) == "pf.norouter.vmware"
    assert todo({**lan_nr, "pf": {"family": "pc", "wireless": True}}) == "pf.norouter.pc.wifi"
    assert todo({**lan_nr, "pf": None}) == "pf.norouter.pc"
    wan_ns = {"linkUp": False, "internet": False, "diag": {"code": "no-server", "stage": "discovery"}}
    assert todo({**wan_ns, "pf": {"family": "vmware"}}).startswith("pf.pppoe.vmware ")
    assert todo({**wan_ns, "pf": {"family": "pc", "wan_card_wireless": True}}).startswith("pf.pppoe.pc.wifi ")
    assert todo({**wan_ns, "pf": {"family": "virtualbox"}}).endswith("ln.todo.lanfallback")
    # a failed switch: the applier's raw line becomes one plain reason (the raw text stays under "details")
    def af(err, pf=None):
        sc = "const t=(k)=>k;\n" + fn + f"\nconst r=lineStatus({json.dumps({**base, 'applyError': err, 'pf': pf})});" \
            "console.log(r.reason+'|'+r.todo+'|'+r.raw);"
        return subprocess.run(["node", "-e", sc], capture_output=True, text=True, check=True).stdout.strip()
    assert af("ens33 does not carry 192.168.2.1", {"family": "vmware"}).startswith("ln.af.nocard|pf.nocard.vmware ")
    assert af("no default route via 192.168.1.1 (is the router reachable?)").startswith("ln.af.norouter|pf.norouter.pc ")
    assert af("pppd not found: install the 'ppp' package").startswith("ln.af.noppp|ln.todo.applyfail|")
    assert af("change the default admin password before enabling Strong WAN mode").startswith("ln.af.password|")
    assert af("weird").endswith("|weird")
    # a gateway VM always carries the "bridge to a WIRED card" note (over a Wi-Fi bridge the VM has internet and the
    # devices have none: a live box), a real PC never does
    assert "vmBridgeNote(w.platform)" in src
    assert re.search(r'export function vmBridgeNote.*?"pf\.vmbridge\." \+ fam', src, re.S)



def test_rebuild_keeps_open_panels_scroll_and_focus():
    """Live snapshots rebuild the page; <details> the person opened (Automatic renewal, Details and help...)
    must not snap shut. The page shell and the drawer both carry that state across the rebuild."""
    import shutil
    import subprocess

    main = (UI / "js" / "main.js").read_text(encoding="utf-8")
    assert "captureUi(" in main and "restoreUi(" in main
    assert "uiState.js" in main
    drawer = (UI / "js" / "components" / "drawer.js").read_text(encoding="utf-8")
    assert "captureUi(" in drawer and "restoreUi(" in drawer
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    res = subprocess.run(
        ["node", "--test", str(UI / "js" / "core" / "uiState.test.mjs")],
        capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_internet_card_sections_are_frames_not_collapsibles():
    """'Automatic renewal' and 'Details and help' are always-visible frames: nothing to open, nothing to lose
    on the 5 s refresh."""
    src = (UI / "js" / "pages" / "internetWan.js").read_text(encoding="utf-8")
    assert src.count('h("section", { class: "frame" }') == 2
    for key in ("i.auto", "ln.details"):
        assert f'h("h4", {{ class: "frame-t" }}, t("{key}"))' in src
    assert 'h("summary", { class: "sub" }, t("i.auto"))' not in src
    assert 'h("summary", { class: "sub" }, t("ln.details"))' not in src
    assert ".frame{" in (UI / "css" / "components.css").read_text(encoding="utf-8")


def test_vpn_list_never_claims_empty_before_the_server_answered():
    """A failed/pending /api/vpn/nodes (e.g. while the service restarts after an
    update) must show loading / error+retry, never "No nodes yet"; a later failure
    keeps the last good list."""
    import json
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    probe = Path(__file__).parent / "js" / "vpn_load_probe.mjs"
    out = subprocess.run([node, str(probe), str(ROOT)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    a, b, c = [json.loads(x) for x in out.stdout.strip().splitlines()]
    assert a["ok"] is False and a["n"] == 0 and a["err"] and a["loaded"] is True
    assert b == {"ok": True, "n": 1, "err": "", "loaded": True}
    assert c["ok"] is True and c["n"] == 1 and c["err"]
    page = (UI / "js" / "pages" / "vpn.js").read_text(encoding="utf-8")
    assert "vpn.nodesOk" in page and "vpn.routingOk" in page
