"""Video saver: recognise video traffic so the shaper can slow ONLY the video.

Why it saves data: YouTube, TikTok, Netflix and most other players measure how
fast the video arrives and pick the quality from that. Holding the video of a
phone at ~1.5 Mbps makes the player settle around 480p by itself, while pages,
messages, downloads and games on the same phone keep the phone's full speed.
Nothing is decrypted or changed on the way.

The chain of work (each step belongs to the module named in brackets):

1. dnsmasq puts every address it resolves for a video site into the sets
   ``video4`` / ``video6`` (``nftset=`` lines, :mod:`quota.dns_rules`).
2. This module's table ``inet quota_video`` marks forwarded packets that COME
   FROM those addresses. It never drops anything and knows no devices.
3. The shaper (:mod:`quota.shaping`) gives each device a small class for marked
   packets, at the speed chosen for that device.

The table is never flushed as a whole: dnsmasq only adds an address when it
forwards a question, so losing the sets would leave video unrecognised until
the phones ask again.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

FAMILY = "inet"
TABLE = "quota_video"
#: After quota_gateway's forward chain (0): what quota/schedules drop is never
#: marked or counted here.
CHAIN_PRIORITY = 10
#: One spare bit of the packet mark. It is OR-ed in, so marks set by others
#: (Tailscale uses bits 16-23, sing-box 0x2023/0x2024) survive.
VIDEO_MARK = 0x4000000
#: A video address that nobody asked about for this long is forgotten.
ADDRESS_TIMEOUT = "2d"
COUNTER = "video_down"
#: How often an unchanged table is checked for having been wiped by hand.
VERIFY_INTERVAL_S = 60.0

#: dnsmasq destinations of the ``nftset=`` lines.
VIDEO_NFTSET = (f"4#{FAMILY}#{TABLE}#video4,"
                f"6#{FAMILY}#{TABLE}#video6")

DEFAULT_MBPS = 1.5
MIN_MBPS = 0.1
MAX_MBPS = 1000.0

#: Servers that carry the video itself, not the sites' pages: youtube.com stays
#: at full speed, googlevideo.com is what gets slowed.
VIDEO_DOMAINS: tuple[str, ...] = (
    # YouTube
    "googlevideo.com",
    # TikTok
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
    "tiktokeu-cdn.com", "tiktokrow-cdn.com", "ttcdn-us.com",
    "ttlivecdn.com", "muscdn.com",
    # Facebook + Instagram (photos and video share the same servers)
    "fbcdn.net", "cdninstagram.com",
    # Snapchat, X
    "sc-cdn.net", "video.twimg.com",
    # Netflix, Prime Video, Disney+, Twitch
    "nflxvideo.net", "aiv-cdn.net", "pv-cdn.net", "dssott.com", "ttvnw.net",
    # Shahid, Vimeo, Dailymotion
    "shahid.net", "vimeocdn.com", "dmcdn.net",
)

RunScript = Callable[[str], bool]
RunCommand = Callable[[list[str]], tuple[int, str]]


def _default_run_script(script: str) -> bool:
    nft = shutil.which("nft") or "/usr/sbin/nft"
    try:
        proc = subprocess.run([nft, "-f", "-"], input=script, text=True,
                              capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("video saver: nft unavailable: %s", exc)
        return False
    if proc.returncode != 0:
        log.warning("video saver: nft rejected the batch: %s",
                    (proc.stderr or "").strip()[:500])
        return False
    return True


def _default_run_command(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, text=True, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return proc.returncode, proc.stdout or proc.stderr or ""


class VideoMarker:
    """Programs ``inet quota_video``. All methods are blocking (call them from
    a thread) and never raise."""

    def __init__(self, run_script: Optional[RunScript] = None,
                 run_command: Optional[RunCommand] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._run_script = run_script or _default_run_script
        self._run_command = run_command or _default_run_command
        self._clock = clock
        self._active = False
        self._verified_at = 0.0
        self._nftset_ok: Optional[bool] = None

    @staticmethod
    def base_script() -> str:
        t = f"{FAMILY} {TABLE}"
        mark = (f'counter name "{COUNTER}" '
                f"meta mark set meta mark | 0x{VIDEO_MARK:08x}")
        return "\n".join([
            f"add table {t}",
            f"add set {t} video4 {{ type ipv4_addr; flags timeout; "
            f"timeout {ADDRESS_TIMEOUT}; }}",
            f"add set {t} video6 {{ type ipv6_addr; flags timeout; "
            f"timeout {ADDRESS_TIMEOUT}; }}",
            f"add counter {t} {COUNTER}",
            f"add chain {t} forward {{ type filter hook forward priority "
            f"{CHAIN_PRIORITY}; policy accept; }}",
            f"flush chain {t} forward",
            f"add rule {t} forward ip saddr @video4 {mark}",
            f"add rule {t} forward ip6 saddr @video6 {mark}",
        ]) + "\n"

    def dnsmasq_supported(self) -> bool:
        """Whether this dnsmasq was built with ``nftset`` (2.87+). Without it
        the option is a syntax error, so nothing may be written."""
        if self._nftset_ok is None:
            code, out = self._run_command(["dnsmasq", "--version"])
            if code != 0:
                return False  # not installed yet: ask again next time
            self._nftset_ok = "nftset" in out.split()
            if not self._nftset_ok:
                log.warning("video saver: this dnsmasq has no nftset support, "
                            "so video cannot be recognised")
        return self._nftset_ok

    def sync(self, active: bool) -> bool:
        """Mark video packets (or stop). True when the kernel matches."""
        if not active:
            if self._active and not self._run_script(
                    f"flush chain {FAMILY} {TABLE} forward\n"):
                return False
            self._active = False
            return True
        now = self._clock()
        if self._active and now - self._verified_at < VERIFY_INTERVAL_S:
            return True
        if self._active:
            code, _ = self._run_command(
                ["nft", "list", "chain", FAMILY, TABLE, "forward"])
            if code == 0:
                self._verified_at = now
                return True
            log.warning("video saver: the nft table disappeared, rebuilding it")
        self._active = self._run_script(self.base_script())
        self._verified_at = now
        return self._active

    def stats(self) -> dict[str, Any]:
        """How many video addresses are known and how much came from them
        since the box started: the proof that the feature sees traffic."""
        out = {"addresses": 0, "bytes": 0}
        code, text = self._run_command(
            ["nft", "-j", "list", "table", FAMILY, TABLE])
        if code != 0:
            return out
        try:
            items = json.loads(text).get("nftables", [])
        except (ValueError, AttributeError):
            return out
        for item in items:
            if not isinstance(item, dict):
                continue
            nft_set, counter = item.get("set"), item.get("counter")
            if isinstance(nft_set, dict):
                out["addresses"] += len(nft_set.get("elem") or [])
            if isinstance(counter, dict) and counter.get("name") == COUNTER:
                out["bytes"] = int(counter.get("bytes") or 0)
        return out


def device_rate(own: Optional[float], default: float) -> float:
    """The video speed of one device in Mbps (0 = video at full speed).
    ``own`` None = the device follows the common setting."""
    return max(0.0, float(default if own is None else own))
