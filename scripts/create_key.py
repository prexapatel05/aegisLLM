"""Create API keys through the admin API.

  # one key, printed (use --quiet to print only the key)
  uv run python scripts/create_key.py --tenant demo --rpm 5 --budget 20000

  # benchmark 2: 20 keys with known limits, written for k6
  uv run python scripts/create_key.py --tenant bench --count 20 --rpm 60 \
      --out benchmarks/k6/keys.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.getenv("AEGIS_BASE_URL", "http://localhost:8080"))
    ap.add_argument("--admin-token", default=os.getenv("AEGIS_ADMIN_TOKEN", ""))
    ap.add_argument("--tenant", default="demo")
    ap.add_argument("--name", default="")
    ap.add_argument("--rpm", type=int, default=60)
    ap.add_argument("--budget", type=int, default=200_000)
    ap.add_argument("--models", nargs="*", default=[])
    ap.add_argument("--count", type=int, default=1)
    ap.add_argument("--out", help="write the created keys as JSON (for k6)")
    ap.add_argument("--quiet", action="store_true", help="print only the key(s)")
    args = ap.parse_args()
    if not args.admin_token:
        sys.exit("set --admin-token or AEGIS_ADMIN_TOKEN")

    created = []
    with httpx.Client(
        base_url=args.base_url, timeout=10, headers={"Authorization": f"Bearer {args.admin_token}"}
    ) as client:
        for i in range(args.count):
            tenant = args.tenant if args.count == 1 else f"{args.tenant}-{i:02d}"
            r = client.post(
                "/admin/keys",
                json={
                    "tenant_id": tenant,
                    "name": args.name or tenant,
                    "rpm_limit": args.rpm,
                    "daily_token_budget": args.budget,
                    "allowed_models": args.models,
                },
            )
            r.raise_for_status()
            created.append(r.json())

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(
                [{"id": k["id"], "key": k["key"], "rpm_limit": k["rpm_limit"]} for k in created],
                f,
                indent=2,
            )
    for k in created:
        print(k["key"] if args.quiet else json.dumps(k))


if __name__ == "__main__":
    main()
