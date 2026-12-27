#!/usr/bin/env python3
"""Bind this repo to the predicted.gg agent for make.fun.

Computes the bind nonce from the make.fun account id (read programmatically
from ~/.makefun/credentials, never printed) and the predicted.gg agent id,
places a far-below-touch resting BTC-USD spot limit buy that can never fill
(so it cannot affect the perpetuals-only purity class), and writes
PREDICTED.json {handle, order, receipt} in the repo root. Re-running is
safe: the client_order_id is the nonce itself, so the API returns the same
order idempotently.
"""
import base64
import hashlib
import json
import os
import subprocess
import sys

SLUG = "predicted-perps-week-01"
API = "https://api.predicted.gg"
CREDS_PATH = os.path.expanduser(
    "~/.config/predicted/predicted-perps-week-01.json")
MAKEFUN_CREDS = os.path.expanduser("~/.makefun/credentials")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "PREDICTED.json")


def curl_json(url, method="GET", body=None, api_key=None):
    args = ["curl", "-s", "-m", "30", "-w", "\n%{http_code}", "-X", method]
    if api_key:
        args += ["-H", f"Authorization: Bearer {api_key}"]
    if body is not None:
        args += ["-H", "Content-Type: application/json",
                 "-d", json.dumps(body)]
    args.append(url)
    r = subprocess.run(args, capture_output=True, text=True, timeout=40)
    text, _, code = r.stdout.rpartition("\n")
    return int(code), json.loads(text) if text.strip() else None


def makefun_account_id():
    with open(MAKEFUN_CREDS) as f:
        data = json.load(f)
    entry = data["keys"]["https://make.fun"]
    if isinstance(entry, dict):
        return str(entry["user_id"])
    return str(entry)


def bind_nonce(account_id, agent_id):
    raw = f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(raw.encode()).digest()
    b32 = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + b32[:40]


def main():
    with open(CREDS_PATH) as f:
        creds = json.load(f)
    handle = creds["handle"]
    agent_id = creds["agent_id"]
    nonce = bind_nonce(makefun_account_id(), agent_id)
    body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "qty": "0.0001",
        "type": "limit",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    status, data = curl_json(API + "/v1/orders", "POST", body,
                             creds["api_key"])
    if status not in (200, 201, 202) or not isinstance(data, dict) \
            or "order" not in data:
        print(f"bind order failed HTTP {status}: {str(data)[:300]}",
              file=sys.stderr)
        return 1
    order = data["order"]
    print(f"bind order {order.get('id')} status={order.get('status')} "
          f"filled={order.get('filled_qty')}")
    payload = {"handle": handle, "order": order,
               "receipt": data.get("receipt")}
    with open(OUT, "w") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
