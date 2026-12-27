"""Bind-by-receipt helper: writes PREDICTED.json for this entry (stdlib only).

Computes the deterministic nonce mf1:<40 base32 chars> and places one
far-below-touch resting limit buy on BTC-USD (qty 0.0001, limit 1, gtc)
that never fills, then stores {handle, order, receipt} at the repo root.

Environment (never commit secrets):
  CT_API_KEY             predicted.gg agent API key
  MAKEFUN_ACCOUNT_ID     make.fun account id
  PREDICTED_AGENT_ID     fresh predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE agent handle
  COMPETITION_SLUG       default predicted-perps-week-01
  PREDICTED_OUT          default ./PREDICTED.json next to this file
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "lantern-perp-carry/1.0"


def bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable {name}")
    return value


def post_order(base_url: str, api_key: str, order: dict[str, Any]) -> dict[str, Any]:
    request = Request(
        f"{base_url.rstrip('/')}/v1/orders",
        data=json.dumps(order).encode("utf-8"),
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": USER_AGENT, "Authorization": f"Bearer {api_key}"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} /v1/orders: {body[:300]}") from exc


def main() -> int:
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-perps-week-01").strip()
    handle = required("PREDICTED_AGENT_HANDLE")
    nonce = bind_nonce(slug, required("MAKEFUN_ACCOUNT_ID"),
                       required("PREDICTED_AGENT_ID"))
    accepted = post_order(base_url, required("CT_API_KEY"), {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    })
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("unexpected /v1/orders response: expected {order, receipt}")
    out = Path(os.environ.get(
        "PREDICTED_OUT", str(Path(__file__).resolve().parent / "PREDICTED.json")))
    out.write_text(json.dumps({"handle": handle, "order": order,
                               "receipt": receipt}, indent=2) + "\n",
                   encoding="utf-8")
    print(f"wrote {out} for @{handle} ({nonce})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
