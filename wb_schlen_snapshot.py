# -*- coding: utf-8 -*-
"""wb_schlen_snapshot.py — masked account snapshot export (no raw credentials).

Masked snapshots contain only irreversible ``***`` replacements for secret-like
fields. To move even that data between devices, the snapshot payload can be
encrypted into an authenticated envelope using a password-derived key
(scrypt + ChaCha20-Poly1305, implemented with the standard library only).
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import struct
import sys
import time
import zipfile

SENSITIVE_PARTS = (
    "token", "secret", "password", "passwd", "apikey", "machineid",
    "sessionid", "privatekey", "credential",
)

ENCRYPTED_FORMAT = "schlen-snapshot-encrypted"
AEAD_AAD = b"schlen-snapshot-v1"
DEFAULT_SCRYPT_N = 16384
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
DEFAULT_PBKDF2_ITERATIONS = 200000


def _normalized_key(key):
    return str(key or "").lower().replace("-", "").replace("_", "")


def _is_sensitive_key(key):
    normalized = _normalized_key(key)
    return any(part in normalized for part in SENSITIVE_PARTS)


def mask_value(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if _is_sensitive_key(key) and isinstance(item, str) and item:
                out[key] = "***"
            elif _is_sensitive_key(key) and isinstance(item, (dict, list)):
                out[key] = "***"
            else:
                out[key] = mask_value(item)
        return out
    if isinstance(value, list):
        return [mask_value(item) for item in value]
    return value


def masked_accounts(accounts_dir):
    """Return {filename: masked_json_object} for top-level JSON files."""
    out = {}
    if not os.path.isdir(accounts_dir):
        return out
    for name in sorted(os.listdir(accounts_dir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(accounts_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        out[name] = mask_value(data)
    return out


def snapshot_payload(accounts_dir):
    masked = masked_accounts(accounts_dir)
    return {
        "schemaVersion": 1,
        "mode": "masked",
        "secretsIncluded": False,
        "createdAt": int(time.time()),
        "files": sorted(masked.keys()),
        "accounts": masked,
    }


def write_masked_snapshot(accounts_dir, out_zip):
    payload = snapshot_payload(accounts_dir)
    meta = {
        "schemaVersion": payload["schemaVersion"],
        "mode": payload["mode"],
        "secretsIncluded": payload["secretsIncluded"],
        "createdAt": payload["createdAt"],
        "files": payload["files"],
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_zip)) or ".", exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("snapshot.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        for name, data in payload["accounts"].items():
            zf.writestr("accounts/" + name, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    with open(out_zip, "rb") as fh:
        return {"path": out_zip, "files": len(payload["accounts"]),
                "sha256": hashlib.sha256(fh.read()).hexdigest(), "metadata": meta}


# ---------------------------------------------------------------------------
# Minimal RFC 8439 ChaCha20-Poly1305 (standard library only)
# ---------------------------------------------------------------------------

_MASK32 = 0xffffffff


def _rotl32(value, bits):
    return ((value << bits) & _MASK32) | (value >> (32 - bits))


def _quarter_round(state, a, b, c, d):
    state[a] = (state[a] + state[b]) & _MASK32
    state[d] = _rotl32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotl32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & _MASK32
    state[d] = _rotl32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotl32(state[b] ^ state[c], 7)


def _chacha20_block(key, counter, nonce):
    constants = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
    key_words = struct.unpack("<8I", key)
    nonce_words = struct.unpack("<3I", nonce)
    initial = list(constants) + list(key_words) + [counter & _MASK32] + list(nonce_words)
    working = list(initial)
    for _ in range(10):
        _quarter_round(working, 0, 4, 8, 12)
        _quarter_round(working, 1, 5, 9, 13)
        _quarter_round(working, 2, 6, 10, 14)
        _quarter_round(working, 3, 7, 11, 15)
        _quarter_round(working, 0, 5, 10, 15)
        _quarter_round(working, 1, 6, 11, 12)
        _quarter_round(working, 2, 7, 8, 13)
        _quarter_round(working, 3, 4, 9, 14)
    out = [(working[i] + initial[i]) & _MASK32 for i in range(16)]
    return struct.pack("<16I", *out)


def _chacha20_xor(key, counter, nonce, data):
    out = bytearray(len(data))
    offset = 0
    block_counter = counter
    while offset < len(data):
        stream = _chacha20_block(key, block_counter, nonce)
        chunk = data[offset:offset + 64]
        for index, byte in enumerate(chunk):
            out[offset + index] = byte ^ stream[index]
        offset += len(chunk)
        block_counter += 1
    return bytes(out)


def _poly1305_mac(message, one_time_key):
    r = int.from_bytes(one_time_key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(one_time_key[16:32], "little")
    modulus = (1 << 130) - 5
    accumulator = 0
    for offset in range(0, len(message), 16):
        chunk = message[offset:offset + 16]
        number = int.from_bytes(chunk + b"\x01", "little")
        accumulator = ((accumulator + number) * r) % modulus
    return ((accumulator + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def _pad16(data):
    remainder = len(data) % 16
    return b"" if remainder == 0 else b"\x00" * (16 - remainder)


def _aead_tag(key, nonce, ciphertext, aad):
    one_time_key = _chacha20_block(key, 0, nonce)[:32]
    mac_data = (aad + _pad16(aad) + ciphertext + _pad16(ciphertext)
                + struct.pack("<QQ", len(aad), len(ciphertext)))
    return _poly1305_mac(mac_data, one_time_key)


def aead_encrypt(key, nonce, plaintext, aad=AEAD_AAD):
    ciphertext = _chacha20_xor(key, 1, nonce, plaintext)
    return ciphertext, _aead_tag(key, nonce, ciphertext, aad)


def aead_decrypt(key, nonce, ciphertext, tag, aad=AEAD_AAD):
    expected = _aead_tag(key, nonce, ciphertext, aad)
    if not hmac.compare_digest(expected, tag):
        raise ValueError("snapshot authentication failed")
    return _chacha20_xor(key, 1, nonce, ciphertext)


def _b64encode(data):
    return base64.b64encode(data).decode("ascii")


def _b64decode(text):
    return base64.b64decode(str(text or "").encode("ascii"))


def _password_bytes(password):
    if isinstance(password, bytes):
        return password
    return str(password or "").encode("utf-8")


def _derive_key(password, salt, kdf):
    name = str((kdf or {}).get("name") or "scrypt")
    raw = _password_bytes(password)
    if name == "scrypt":
        return hashlib.scrypt(
            raw, salt=salt, n=int(kdf.get("n") or DEFAULT_SCRYPT_N),
            r=int(kdf.get("r") or DEFAULT_SCRYPT_R), p=int(kdf.get("p") or DEFAULT_SCRYPT_P),
            dklen=32, maxmem=128 * 1024 * 1024)
    if name == "pbkdf2-sha256":
        return hashlib.pbkdf2_hmac(
            "sha256", raw, salt, int(kdf.get("iterations") or DEFAULT_PBKDF2_ITERATIONS), 32)
    raise ValueError("unsupported kdf: %s" % name)


def encrypt_snapshot_payload(payload, password, kdf_name="scrypt"):
    if not password:
        raise ValueError("snapshot password is required")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    if kdf_name == "pbkdf2-sha256":
        kdf = {"name": "pbkdf2-sha256", "iterations": DEFAULT_PBKDF2_ITERATIONS,
               "salt": _b64encode(salt)}
    else:
        kdf = {"name": "scrypt", "n": DEFAULT_SCRYPT_N, "r": DEFAULT_SCRYPT_R,
               "p": DEFAULT_SCRYPT_P, "salt": _b64encode(salt)}
    key = _derive_key(password, salt, kdf)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext, tag = aead_encrypt(key, nonce, plaintext)
    return {
        "schemaVersion": 1,
        "format": ENCRYPTED_FORMAT,
        "cipher": "chacha20-poly1305",
        "kdf": kdf,
        "aad": AEAD_AAD.decode("ascii"),
        "nonce": _b64encode(nonce),
        "ciphertext": _b64encode(ciphertext),
        "tag": _b64encode(tag),
    }


def decrypt_snapshot_envelope(envelope, password):
    if not isinstance(envelope, dict) or envelope.get("format") != ENCRYPTED_FORMAT:
        raise ValueError("unsupported snapshot envelope")
    kdf = envelope.get("kdf") or {}
    salt = _b64decode(kdf.get("salt"))
    nonce = _b64decode(envelope.get("nonce"))
    ciphertext = _b64decode(envelope.get("ciphertext"))
    tag = _b64decode(envelope.get("tag"))
    aad = str(envelope.get("aad") or AEAD_AAD.decode("ascii")).encode("utf-8")
    key = _derive_key(password, salt, kdf)
    plaintext = aead_decrypt(key, nonce, ciphertext, tag, aad=aad)
    return json.loads(plaintext.decode("utf-8"))


def encrypted_snapshot_payload(accounts_dir, password, kdf_name="scrypt"):
    payload = snapshot_payload(accounts_dir)
    return encrypt_snapshot_payload(payload, password, kdf_name=kdf_name), payload


def write_encrypted_snapshot(accounts_dir, out_path, password, kdf_name="scrypt"):
    envelope, payload = encrypted_snapshot_payload(accounts_dir, password, kdf_name=kdf_name)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(envelope, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    with open(out_path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    return {
        "path": out_path,
        "files": len(payload["accounts"]),
        "sha256": digest,
        "format": ENCRYPTED_FORMAT,
        "metadata": {
            "schemaVersion": payload["schemaVersion"],
            "mode": payload["mode"],
            "secretsIncluded": payload["secretsIncluded"],
            "files": payload["files"],
        },
    }


def main():
    parser = argparse.ArgumentParser(description="Export a masked WorkBuddy accounts snapshot")
    parser.add_argument("--accounts-dir", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--encrypt", action="store_true",
                        help="write an authenticated encrypted envelope instead of a masked ZIP")
    parser.add_argument("--password-env", default="SCHLEN_SNAPSHOT_PASSWORD",
                        help="environment variable holding the snapshot password")
    parser.add_argument("--kdf", choices=("scrypt", "pbkdf2-sha256"), default="scrypt")
    args = parser.parse_args()
    if args.encrypt:
        password = os.environ.get(args.password_env)
        if not password:
            if not sys.stdin.isatty():
                parser.error("set %s or run interactively" % args.password_env)
            import getpass
            password = getpass.getpass("Snapshot password: ")
        result = write_encrypted_snapshot(args.accounts_dir, args.out, password, kdf_name=args.kdf)
    else:
        result = write_masked_snapshot(args.accounts_dir, args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
