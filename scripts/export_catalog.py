#!/usr/bin/env python3
"""
Exports the complete STS2 static catalog (ModelDb.AllCards base+upgraded,
AllRelics, AllPotions, AllEnchantments, Acts/Encounters) from the local
STS2_MCP read-only endpoint GET /api/v1/catalog.

Output defaults to .local/catalog_<build_id>.json (git-ignored).
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from sts2_auto.config import BASE_URL

# Bypass macOS system proxies for localhost
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))


def resolve_catalog_url(base_url: str = BASE_URL) -> str:
    if "/singleplayer" in base_url:
        return base_url.replace("/singleplayer", "/catalog")
    return f"{base_url.rstrip('/')}/catalog"


def fetch_catalog(
    catalog_url: str = "",
    item_type: str = "all",
    pool: str = "",
    timeout: int = 35,
) -> dict:
    url = catalog_url or resolve_catalog_url()
    params = {"type": item_type}
    if pool:
        params["pool"] = pool
    full_url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(full_url, headers={"User-Agent": "STS2-CatalogExporter"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise RuntimeError(f"Unexpected catalog response: {data}")
    return data


def summarize_catalog(data: dict) -> dict:
    cards = data.get("cards") or []
    pool_counts = {}
    for c in cards:
        if not isinstance(c, dict):
            continue
        p = str(c.get("pool") or ("COLORLESS" if c.get("is_colorless") else "UNKNOWN"))
        pool_counts[p] = pool_counts.get(p, 0) + 1
    return {
        "build_id": data.get("build_id") or "unknown",
        "mod_version": data.get("mod_version") or "unknown",
        "counts": data.get("counts") or {},
        "cards_by_pool": dict(sorted(pool_counts.items())),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Export full STS2 static ModelDb catalog via /api/v1/catalog")
    parser.add_argument("--url", default="", help="Override catalog endpoint URL")
    parser.add_argument("--type", default="all", choices=["all", "cards", "relics", "potions", "enchantments", "acts"])
    parser.add_argument("--pool", default="", help="Optional card pool filter (e.g. SILENT, COLORLESS)")
    parser.add_argument("--out", default="", help="Output JSON file path (default: .local/catalog_<build_id>.json)")
    args = parser.parse_args(argv)

    try:
        data = fetch_catalog(catalog_url=args.url, item_type=args.type, pool=args.pool)
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace") if hasattr(he, "read") else str(he)
        if he.code == 404:
            print(
                "[ERROR] HTTP 404 on /api/v1/catalog. Did you restart Slay the Spire 2 after deploying STS2_MCP?",
                file=sys.stderr,
            )
        else:
            print(f"[ERROR] HTTP {he.code}: {body}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[ERROR] Failed to connect to STS2_MCP catalog endpoint: {exc}", file=sys.stderr)
        return 1

    summary = summarize_catalog(data)
    build_tag = str(summary["build_id"]).replace(" ", "_").replace("/", "_")
    suffix = f"_{args.pool.lower()}" if args.pool else ""
    out_path = args.out or os.path.join(PROJECT_ROOT, ".local", f"catalog_{build_tag}{suffix}.json")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp_path = f"{out_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, indent=2, ensure_ascii=False)
    os.replace(tmp_path, out_path)

    print(f"[OK] Exported STS2 catalog -> {out_path}")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
