# -*- coding: utf-8 -*-
"""wb_schlen_snapshot.py — masked account snapshot export (no raw credentials)."""

import argparse
import hashlib
import json
import os
import time
import zipfile

SENSITIVE_PARTS = (
    "token", "secret", "password", "passwd", "apikey", "machineid",
    "sessionid", "privatekey", "credential",
)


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


def write_masked_snapshot(accounts_dir, out_zip):
    masked = masked_accounts(accounts_dir)
    meta = {
        "schemaVersion": 1,
        "mode": "masked",
        "secretsIncluded": False,
        "createdAt": int(time.time()),
        "files": sorted(masked.keys()),
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_zip)) or ".", exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("snapshot.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        for name, data in masked.items():
            zf.writestr("accounts/" + name, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    with open(out_zip, "rb") as fh:
        return {"path": out_zip, "files": len(masked),
                "sha256": hashlib.sha256(fh.read()).hexdigest(), "metadata": meta}


def main():
    parser = argparse.ArgumentParser(description="Export a masked WorkBuddy accounts snapshot")
    parser.add_argument("--accounts-dir", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    result = write_masked_snapshot(args.accounts_dir, args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
