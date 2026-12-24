"""The migration bundle: a consistent snapshot of everything a box needs.

``build_bundle`` (old box) -> bytes (tar, in memory) with ``manifest.json``.
``stage_bundle`` (new box) -> verifies hashes, ``PRAGMA integrity_check``,
row counts and the identifiers that reach the kernel (MAC / IPv4), into a
staging folder. ``install_staged`` swaps it in atomically and keeps a backup of
what was there. The old box's database is only READ (sqlite online backup).

Per-machine state never travels: the identity file, the admin session token,
NIC names (``wan_if``, ``dhcp.interface``...), the box's own paths.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("quota.migration")

BUNDLE_FORMAT = "netrex-bundle/1"
#: settings that belong to the machine, not to the network
LOCAL_SETTINGS = ("session_token", "wan_if")
#: config.yaml keys kept from the NEW box's own file (paths, NIC names)
LOCAL_CONFIG_KEYS = (
    ("db_path",), ("log_file",), ("dhcp", "interface"), ("dhcp", "lease_file"),
    ("dhcp", "ignore_file"), ("shaping", "interface"), ("history", "dnsmasq_log_file"),
    ("web", "host"), ("web", "port"),
    # the box's own address on the uplink side (LAN mode) / router-admin alias
    # (WAN mode): copying it would put two boxes on one IP while both are up
    ("dhcp", "uplink_ip"),
)
_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
MAX_BUNDLE = 2 * 1024 ** 3


class BundleError(RuntimeError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _row_counts(con: sqlite3.Connection) -> dict[str, int]:
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in sorted(tables)}


def snapshot_db(db_path: str | Path, out: str | Path, *, skip_dns_history: bool = False) -> dict[str, int]:
    """Consistent copy (sqlite online backup) minus per-machine settings."""
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    dst = sqlite3.connect(str(out))
    try:
        src.backup(dst)
    finally:
        src.close()
    try:
        dst.executemany("DELETE FROM settings WHERE key = ?", [(k,) for k in LOCAL_SETTINGS])
        if skip_dns_history:
            dst.execute("DELETE FROM dns_history")
        dst.commit()
        dst.execute("VACUUM")
        return _row_counts(dst)
    finally:
        dst.close()


@dataclass
class BundleSource:
    db_path: str
    config_path: str = ""
    lease_file: str = ""
    extra_files: dict[str, str] = field(default_factory=dict)   # name -> absolute path


def build_bundle(src: BundleSource, *, source_info: dict[str, Any] | None = None,
                 skip_dns_history: bool = False) -> bytes:
    with tempfile.TemporaryDirectory(prefix="netrex-bundle-") as tmp:
        db_copy = Path(tmp) / "quota.db"
        counts = snapshot_db(src.db_path, db_copy, skip_dns_history=skip_dns_history)
        entries: dict[str, tuple[bytes, str]] = {"db": (db_copy.read_bytes(), "")}
        if src.config_path and os.path.isfile(src.config_path):
            entries["config"] = (Path(src.config_path).read_bytes(), "")
        if src.lease_file and os.path.isfile(src.lease_file):
            entries["leases"] = (Path(src.lease_file).read_bytes(), "")
        for name, path in src.extra_files.items():
            if path and os.path.isfile(path):
                entries[f"file:{name}"] = (Path(path).read_bytes(), path)
        manifest = {
            "format": BUNDLE_FORMAT,
            "created": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "source": source_info or {},
            "row_counts": counts,
            "entries": {k: {"sha256": _sha256(v[0]), "size": len(v[0]), "target": v[1]}
                        for k, v in entries.items()},
        }
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            def add(name: str, data: bytes) -> None:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = int(time.time())
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(data))
            add("manifest.json", json.dumps(manifest, indent=2).encode())
            for k, (data, _t) in entries.items():
                add(f"entries/{k.replace(':', '_')}", data)
        return buf.getvalue()


@dataclass
class StagedBundle:
    folder: Path
    manifest: dict[str, Any]
    warnings: list[str]

    @property
    def summary(self) -> dict[str, Any]:
        rc = self.manifest.get("row_counts", {})
        return {"users": rc.get("users", 0), "devices": rc.get("devices", 0),
                "static_leases": rc.get("static_leases", 0),
                "usage_rows": rc.get("usage_daily", 0),
                "dns_history_rows": rc.get("dns_history", 0),
                "warnings": self.warnings, "source": self.manifest.get("source", {})}


def _validate_rows(db: Path) -> list[str]:
    """Identifiers that reach nft/dnsmasq must be clean (golden rules 3+4)."""
    problems: list[str] = []
    con = sqlite3.connect(str(db))
    try:
        for (mac,) in con.execute("SELECT mac FROM devices"):
            if not _MAC_RE.match(str(mac or "")):
                problems.append(f"device with invalid MAC {mac!r}")
        try:
            for mac, ip in con.execute("SELECT mac, ip FROM static_leases"):
                if not _MAC_RE.match(str(mac or "")):
                    problems.append(f"reservation with invalid MAC {mac!r}")
                try:
                    ipaddress.IPv4Address(str(ip))
                except ValueError:
                    problems.append(f"reservation with invalid IP {ip!r}")
        except sqlite3.Error:
            pass
    finally:
        con.close()
    return problems


def stage_bundle(blob: bytes, staging_root: str | Path) -> StagedBundle:
    if len(blob) > MAX_BUNDLE:
        raise BundleError("bundle too large")
    folder = Path(staging_root) / f"stage-{int(time.time())}"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            members = {m.name: m for m in tar.getmembers()}
            if "manifest.json" not in members:
                raise BundleError("manifest missing")
            for m in members.values():
                if not m.isfile() or m.name.startswith("/") or ".." in m.name.split("/"):
                    raise BundleError(f"unsafe entry {m.name!r}")
            manifest = json.loads(tar.extractfile(members["manifest.json"]).read())
            if manifest.get("format") != BUNDLE_FORMAT:
                raise BundleError("unknown bundle format")
            for key, meta in manifest["entries"].items():
                name = f"entries/{key.replace(':', '_')}"
                if name not in members:
                    raise BundleError(f"entry {key} missing")
                data = tar.extractfile(members[name]).read()
                if _sha256(data) != meta["sha256"] or len(data) != meta["size"]:
                    raise BundleError(f"entry {key} hash mismatch")
                out = folder / key.replace(":", "_")
                out.write_bytes(data)
                os.chmod(out, 0o600)
    except (tarfile.TarError, OSError, ValueError, KeyError) as e:
        shutil.rmtree(folder, ignore_errors=True)
        raise BundleError(f"unreadable bundle: {e}") from e
    db = folder / "db"
    con = sqlite3.connect(str(db))
    try:
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        counts = _row_counts(con)
    finally:
        con.close()
    if ok != "ok":
        raise BundleError(f"database integrity check failed: {ok}")
    if counts != manifest.get("row_counts"):
        raise BundleError("row counts differ from the manifest")
    warnings = _validate_rows(db)
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return StagedBundle(folder=folder, manifest=manifest, warnings=warnings)


def _get(d: dict, path: tuple[str, ...]) -> Any:
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def _set(d: dict, path: tuple[str, ...], value: Any) -> None:
    for k in path[:-1]:
        d = d.setdefault(k, {})
    d[path[-1]] = value


def merge_config(imported_text: str, local_text: str) -> str:
    imported = yaml.safe_load(imported_text) or {}
    local = yaml.safe_load(local_text) or {}
    for path in LOCAL_CONFIG_KEYS:
        v = _get(local, path)
        if v is not None:
            _set(imported, path, v)
    head = ("# Matrix config - imported from the previous server by a take-over on "
            f"{_dt.datetime.now(_dt.timezone.utc):%Y-%m-%d %H:%M} UTC.\n"
            "# Paths and NIC names were kept from this box.\n")
    return head + yaml.safe_dump(imported, sort_keys=False)


def install_staged(staged: StagedBundle, *, db_path: str | Path, config_path: str = "",
                   lease_file: str = "") -> dict[str, str]:
    """Atomic swap. Returns what was written (and where the old copies went)."""
    db_path = Path(db_path)
    backups = db_path.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    done: dict[str, str] = {}
    if db_path.exists():
        shutil.copy2(db_path, backups / f"quota-before-takeover-{stamp}.db")
    tmp = db_path.with_name(db_path.name + ".incoming")
    shutil.copy2(staged.folder / "db", tmp)
    os.chmod(tmp, 0o600)
    for suffix in ("-wal", "-shm"):
        try:
            os.unlink(str(db_path) + suffix)
        except FileNotFoundError:
            pass
    os.replace(tmp, db_path)
    done["db"] = str(db_path)
    cfg_in = staged.folder / "config"
    if config_path and cfg_in.exists():
        local = Path(config_path).read_text(encoding="utf-8") if os.path.isfile(config_path) else ""
        if local:
            shutil.copy2(config_path, backups / f"config-before-takeover-{stamp}.yaml")
        merged = merge_config(cfg_in.read_text(encoding="utf-8"), local)
        tmpc = Path(config_path + ".incoming")
        tmpc.write_text(merged, encoding="utf-8")
        os.replace(tmpc, config_path)
        done["config"] = config_path
    leases = staged.folder / "leases"
    if lease_file and leases.exists():
        Path(lease_file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(leases, lease_file)
        done["leases"] = lease_file
    for key, meta in staged.manifest.get("entries", {}).items():
        if key.startswith("file:") and meta.get("target"):
            target = Path(meta["target"])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(staged.folder / key.replace(":", "_"), target)
            os.chmod(target, 0o600)
            done[key] = str(target)
    return done
