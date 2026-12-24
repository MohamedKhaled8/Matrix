"""Crypto helpers for discovery signatures and the pairing handshake.

Only ``cryptography`` primitives (already installed with ``webauthn``):
Ed25519 signatures, X25519 key agreement, HKDF-SHA256, AES-256-GCM.

Pairing (commit-then-reveal, like Bluetooth numeric comparison / ZRTP SAS):

1. new box  -> commit = SHA256(eph_pub_N || nonce_N)
2. old box  -> eph_pub_O, nonce_O
3. new box  -> eph_pub_N, nonce_N            (old box checks the commit)
4. both     -> key = HKDF(X25519, transcript); code = 8 digits from the same
               derivation. The old box SHOWS the code, the admin TYPES it on
               the new box. A man in the middle had to fix his key before
               seeing the other side's, so he gets one blind 1-in-10^8 guess.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey, X25519PublicKey)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from quota.migration.identity import load_public

PAIR_PROTO = "matrix-pair/1"
CODE_DIGITS = 8


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode()


def b64d(s: str, *, size: int | None = None) -> bytes:
    raw = base64.b64decode(str(s).encode(), validate=True)
    if size is not None and len(raw) != size:
        raise ValueError("bad field size")
    return raw


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def sign_message(key: Ed25519PrivateKey, body: dict) -> dict:
    out = dict(body)
    out.pop("sig", None)
    out["sig"] = b64e(key.sign(canonical(out)))
    return out


def verify_message(msg: dict, public_raw: bytes) -> bool:
    body = dict(msg)
    sig = body.pop("sig", None)
    if not isinstance(sig, str):
        return False
    try:
        load_public(public_raw).verify(b64d(sig), canonical(body))
        return True
    except (InvalidSignature, ValueError):
        return False


def commitment(eph_pub: bytes, nonce: bytes) -> bytes:
    return hashlib.sha256(b"matrix-commit" + eph_pub + nonce).digest()


@dataclass
class Ephemeral:
    priv: X25519PrivateKey
    pub: bytes
    nonce: bytes

    @classmethod
    def new(cls) -> "Ephemeral":
        p = X25519PrivateKey.generate()
        pub = p.public_key().public_bytes(serialization.Encoding.Raw,
                                          serialization.PublicFormat.Raw)
        return cls(p, pub, os.urandom(16))


@dataclass
class SessionSecrets:
    key: bytes          # 32-byte AES-256-GCM key for the transfer
    code: str           # "12345678"
    session_id: bytes   # 16 bytes, binds every message to this session


def derive(eph: Ephemeral, peer_eph_pub: bytes, *, new_id_pub: bytes,
           old_id_pub: bytes, new_eph_pub: bytes, old_eph_pub: bytes,
           new_nonce: bytes, old_nonce: bytes) -> SessionSecrets:
    shared = eph.priv.exchange(X25519PublicKey.from_public_bytes(peer_eph_pub))
    transcript = (PAIR_PROTO.encode() + new_id_pub + old_id_pub + new_eph_pub
                  + old_eph_pub + new_nonce + old_nonce)
    okm = HKDF(algorithm=hashes.SHA256(), length=32 + 8 + 16,
               salt=hashlib.sha256(transcript).digest(),
               info=b"matrix-pair-keys").derive(shared)
    key, code_raw, sid = okm[:32], okm[32:40], okm[40:56]
    code_int = struct.unpack("!Q", code_raw)[0] % (10 ** CODE_DIGITS)
    return SessionSecrets(key=key, code=f"{code_int:0{CODE_DIGITS}d}", session_id=sid)


def format_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}" if len(code) == 8 else code


def normalize_code(typed: str) -> str:
    return "".join(ch for ch in str(typed) if ch.isdigit())


def codes_match(expected: str, typed: str) -> bool:
    return hmac.compare_digest(expected.encode(), normalize_code(typed).encode())


def confirm_tag(key: bytes, label: str, session_id: bytes) -> str:
    return b64e(hmac.new(key, label.encode() + session_id, hashlib.sha256).digest())


class Sealer:
    """AES-256-GCM with a per-direction counter nonce: replayed, reordered or
    cross-session frames fail to open."""

    def __init__(self, key: bytes, session_id: bytes, direction: bytes):
        assert len(direction) == 1
        self._aead = AESGCM(key)
        self._sid = session_id
        self._dir = direction
        self._send = 0
        self._recv = 0

    def _nonce(self, direction: bytes, counter: int) -> bytes:
        return direction + self._sid[:3] + struct.pack("!Q", counter)

    def seal(self, data: bytes) -> bytes:
        n = self._nonce(self._dir, self._send)
        self._send += 1
        return self._aead.encrypt(n, data, self._sid)

    def open(self, blob: bytes, peer_direction: bytes) -> bytes:
        n = self._nonce(peer_direction, self._recv)
        out = self._aead.decrypt(n, blob, self._sid)   # raises InvalidTag
        self._recv += 1
        return out
