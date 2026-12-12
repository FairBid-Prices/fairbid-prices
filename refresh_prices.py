#!/usr/bin/env python3
"""Refresh the sealed-products price file for the FairBid app.

Re-pulls free public price data, rebuilds products.json, prints a summary.

Primary source (one request, already filtered to English sealed products):
    https://www.pallet.club/leaderboard/sealed.json
    -> TCGplayer Market Price, refreshed daily from TCGCSV's free mirror.
    -> Response carries prices_as_of (ISO timestamp) and a products list.

Fallback source (if Pallet.Club is unreachable, or its feed is stale
while TCGCSV already has a newer day -- Pallet lagged the Dec 11, 2026
TCGCSV build by hours, which would have skipped that day's refresh):
    https://tcgcsv.com  (free daily mirror of TCGplayer data, no key/account)
    - https://tcgcsv.com/last-updated.txt        (single build timestamp)
    - https://tcgcsv.com/tcgplayer/3/groups      (Pokemon groups/sets)
    - https://tcgcsv.com/tcgplayer/3/{groupId}/prices  (marketPrice per productId)
    Fallback mode updates prices for products already in products.json only;
    it cannot discover new products (prices carry no names) and cannot
    refresh set/type/era metadata.

MSRP is NOT in either feed. It is our own curated data (standard list prices
for current-era products) kept in msrp.json next to this script, keyed by
TCGplayer product id. New products get msrp=null until someone adds them.

Usage guidelines (from https://tcgcsv.com/docs - be a good neighbor):
  - Run at most once a day; TCGCSV rebuilds once daily ~20:00 UTC.
  - Check last-updated.txt / prices_as_of first; skip if unchanged.
  - Send a custom User-Agent; sleep 100ms between requests.
  - Never call these sources from the user-facing app; the app reads the
    static products.json this script produces instead.

Usage:
    python3 refresh_prices.py [--force] [--out products.json]

Exit code 0 on success (even if the feed is unchanged), 1 on failure.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(SCRIPT_DIR, "products.json")
MSRP_PATH = os.path.join(SCRIPT_DIR, "msrp.json")

PALLET_URL = "https://www.pallet.club/leaderboard/sealed.json"
PALLET_SOURCE = (
    "Pallet.Club Sealed Product Index, TCGplayer Market Price "
    "(via TCGCSV daily mirror)"
)
TCGCSV_BASE = "https://tcgcsv.com"
TCGCSV_SOURCE = "TCGCSV daily mirror of TCGplayer Market Price (fallback)"
USER_AGENT = "FairBidBackend/1.0 (daily backend refresh)"

# TCGplayer category id for Pokemon.
POKEMON_CATEGORY_ID = 3


def http_get_json(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def http_get_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8").strip()


def product_id_from_url(url):
    m = re.search(r"/product/(\d+)", url or "")
    return int(m.group(1)) if m else None


def load_msrp():
    """Curated MSRP map {str(product_id): price} or {} if missing."""
    try:
        with open(MSRP_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): float(v) for k, v in data.items()}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, ValueError):
        print(f"WARNING: {MSRP_PATH} unreadable; MSRP will be null.", file=sys.stderr)
        return {}


def load_existing(path):
    """Return (old_products_by_id, old_price_date) from a previous products.json."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        by_id = {}
        for p in data.get("products", []):
            by_id[p["id"]] = p
        return by_id, data.get("price_date")
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return {}, None


def fetch_pallet():
    """Primary: one JSON file, every sealed product with its market price."""
    data = http_get_json(PALLET_URL)
    as_of = data.get("prices_as_of") or ""
    price_date = as_of[:10]  # "2026-12-10T20:05:21.000Z" -> "2026-12-10"
    products = []
    for item in data.get("products", []):
        pid = product_id_from_url(item.get("tcgplayer_url", ""))
        if pid is None or item.get("price_usd") is None:
            continue
        products.append({
            "id": pid,
            "name": item.get("product"),
            "set": item.get("set"),
            "era": item.get("era"),
            "type": item.get("type"),
            "market_price": item.get("price_usd"),
            "tcgplayer_url": item.get("tcgplayer_url"),
        })
    return price_date, products, PALLET_SOURCE


def fetch_tcgcsv_fallback(known_ids):
    """Fallback: walk TCGCSV Pokemon groups, pull marketPrice per product.

    Only prices for products already known (known_ids) are returned.
    Returns (price_date, {product_id: market_price}).
    """
    last_updated = http_get_text(f"{TCGCSV_BASE}/last-updated.txt")
    price_date = last_updated[:10]
    groups = http_get_json(f"{TCGCSV_BASE}/tcgplayer/{POKEMON_CATEGORY_ID}/groups")
    prices = {}
    for group in groups.get("results", []):
        gid = group["groupId"]
        time.sleep(0.1)  # be a good neighbor (TCGCSV docs)
        try:
            page = http_get_json(
                f"{TCGCSV_BASE}/tcgplayer/{POKEMON_CATEGORY_ID}/{gid}/prices"
            )
        except Exception as exc:  # one bad group must not kill the sync
            print(f"WARNING: prices for group {gid} failed: {exc}", file=sys.stderr)
            continue
        for entry in page.get("results", []):
            pid = entry.get("productId")
            if pid in known_ids and entry.get("marketPrice") is not None:
                # Prefer the "Normal" subtype; sealed products have one row.
                if pid not in prices or entry.get("subTypeName") == "Normal":
                    prices[pid] = entry["marketPrice"]
    return price_date, prices


def tcgcsv_price_date():
    """Date of TCGCSV's latest daily build, or None if unreachable."""
    try:
        return http_get_text(f"{TCGCSV_BASE}/last-updated.txt")[:10] or None
    except Exception:
        return None


def fallback_feed(old_by_id):
    """TCGCSV prices over existing metadata.

    Returns (price_date, feed_products, source). Raises on failure.
    """
    price_date, price_map = fetch_tcgcsv_fallback(set(old_by_id))
    feed_products = []
    for pid, old in old_by_id.items():
        if pid in price_map:
            feed_products.append({
                "id": pid,
                "name": old["name"],
                "set": old["set"],
                "era": old["era"],
                "type": old["type"],
                "market_price": price_map[pid],
                "tcgplayer_url": old["tcgplayer_url"],
            })
    return price_date, feed_products, TCGCSV_SOURCE


def build_products(feed_products, msrp, old_by_id, price_date, source):
    """Merge feed rows with MSRP + old data; return (products, stats)."""
    products = []
    changed = []
    added = []
    for row in feed_products:
        pid = row["id"]
        old = old_by_id.get(pid)
        new_price = row["market_price"]
        if old is not None and old.get("market_price") != new_price:
            changed.append((row["name"], old.get("market_price"), new_price))
        if old is None:
            added.append(row["name"])
        products.append({
            "id": pid,
            "name": row["name"],
            "set": row["set"],
            "era": row["era"],
            "type": row["type"],
            "market_price": new_price,
            "msrp": msrp.get(str(pid)),
            "tcgplayer_url": row["tcgplayer_url"],
            "price_date": price_date,
        })
    return products, changed, added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true",
                        help="rebuild even if the feed date is unchanged")
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help="output path (default: products.json next to this script)")
    args = parser.parse_args()

    msrp = load_msrp()
    old_by_id, old_date = load_existing(args.out)

    # --- fetch ------------------------------------------------------------
    try:
        price_date, feed_products, source = fetch_pallet()
        fallback = False
        # Pallet can lag TCGCSV's daily build by hours. If TCGCSV already
        # has a newer day than both Pallet and our file, take prices from
        # TCGCSV now instead of skipping until tomorrow's run.
        tcg_date = tcgcsv_price_date() if old_by_id else None
        if tcg_date and tcg_date > price_date and tcg_date > (old_date or ""):
            print(f"Pallet.Club feed is stale ({price_date}); TCGCSV has "
                  f"{tcg_date}, using TCGCSV fallback.", file=sys.stderr)
            try:
                price_date, feed_products, source = fallback_feed(old_by_id)
                fallback = True
            except Exception as exc:
                print(f"WARNING: TCGCSV fallback failed ({exc}); "
                      f"keeping Pallet.Club {price_date} data.",
                      file=sys.stderr)
    except Exception as exc:
        print(f"Pallet.Club fetch failed ({exc}); trying TCGCSV fallback...",
              file=sys.stderr)
        if not old_by_id:
            print("ERROR: no existing products.json, cannot use TCGCSV fallback "
                  "(it only updates prices for known products).", file=sys.stderr)
            return 1
        try:
            price_date, feed_products, source = fallback_feed(old_by_id)
        except Exception as exc2:
            print(f"ERROR: TCGCSV fallback also failed: {exc2}", file=sys.stderr)
            return 1
        fallback = True

    if not price_date:
        print("ERROR: feed gave no price date.", file=sys.stderr)
        return 1

    # --- never go backwards -----------------------------------------------
    # Dec 11, 2026: the manual run published Dec 11 TCGCSV prices, then
    # the delayed scheduled run fetched Pallet.Club's still-Dec-10 feed.
    # The TCGCSV fallback only triggers when TCGCSV is newer than the
    # existing file (it was equal), and the skip check below only
    # catches an equal date -- so the run overwrote the Dec 11 file
    # with Dec 10 data. Refuse to publish an older price_date.
    if old_date and price_date < old_date and not args.force:
        print(f"Feed date {price_date} is older than existing file "
              f"({old_date}); keeping existing prices, nothing written.")
        return 0

    # --- skip if nothing new ----------------------------------------------
    if price_date == old_date and not args.force and not fallback:
        print(f"No new data: feed is still dated {price_date} "
              f"({len(old_by_id)} products, nothing changed).")
        return 0

    products, changed, added = build_products(
        feed_products, msrp, old_by_id, price_date, source
    )

    # Products that vanished from the feed: keep them at their last price
    # so the app never loses an entry; their price_date stays old.
    feed_ids = {p["id"] for p in products}
    missing = []
    for pid, old in old_by_id.items():
        if pid not in feed_ids:
            missing.append(old["name"])
            stale = dict(old)  # keeps old market_price and old price_date
            products.append(stale)
    products.sort(key=lambda p: (p["market_price"] is None, -(p["market_price"] or 0)))

    out = {
        "price_date": price_date,
        "source": source,
        "product_count": len(products),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "products": products,
    }

    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, args.out)

    # --- summary -----------------------------------------------------------
    print(f"Source:      {source}")
    print(f"Price date:  {price_date} (previous: {old_date or 'none'})")
    print(f"Products:    {len(products)} "
          f"({len(feed_products)} in feed, {len(missing)} kept from before)")
    print(f"MSRP on:     {sum(1 for p in products if p.get('msrp') is not None)}")
    print(f"Changed:     {len(changed)} price(s) vs previous file")
    for name, was, now in changed[:20]:
        print(f"  {name}: ${was} -> ${now}")
    if len(changed) > 20:
        print(f"  ... and {len(changed) - 20} more")
    if added:
        print(f"New:         {len(added)} product(s) added from feed")
        for name in added[:20]:
            print(f"  + {name}")
    if missing:
        print(f"Missing:     {len(missing)} product(s) gone from feed, kept at last price")
        for name in missing[:20]:
            print(f"  ! {name}")
    print(f"Wrote:       {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
