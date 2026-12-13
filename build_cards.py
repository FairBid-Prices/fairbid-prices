#!/usr/bin/env python3
"""Build the singles (cards) catalog for the FairBid app from TCGCSV.

Source: https://tcgcsv.com (free daily mirror of TCGplayer data, no
key/account). English Pokemon = category 3. A product counts as a card
when its extendedData carries a collector "Number" (sealed products do
not). One output row per (product, price subtype): Normal / Holofoil /
Reverse Holofoil / 1st Edition etc. each get their own market price.
TCGCSV has NO per-condition prices (no SKU data), so each row carries a
single market price -- the NM/LP/PSA grid needs a licensed source later
(see ../CARDS-PHASE-PLAN.md).

Usage guidelines (from https://tcgcsv.com/docs - be a good neighbor):
  - Run at most once a day; TCGCSV rebuilds once daily ~20:00 UTC.
  - Check last-updated.txt first; skip if unchanged.
  - Send a custom User-Agent; sleep 100ms between requests.
  - Never call TCGCSV from the user-facing app; the app reads the
    static cards.json.gz this script produces instead.

Downloads are cached under .cache/cards/<price_date>/ so re-runs on the
same day (and format tweaks) do not re-hit TCGCSV. Use --force to
refetch anyway.

Output (compact columnar JSON, gzipped twin for the app/repo):
  {
    "price_date": "2026-12-11",
    "source": "...",
    "card_count": N,          # rows (product x subtype)
    "product_count": M,       # distinct card products
    "sets":     [[groupId, name, abbreviation, publishedOn], ...],
    "rarities": ["Common", ...],
    "variants": ["Normal", "Holofoil", ...],
    "attacks":  ["Shred|Rampaging Thunder", ...],  # interned combos
    "cards":    [[id, name, setIdx, number, rarityIdx, variantIdx,
                  marketCentsOrNull, hpOrNull, attackComboIdx], ...]
  }
Columns 7-8 (v1.4.2): HP + attack/ability names from extendedData
(present on ~81% of card products; null/-1 when TCGCSV lacks them).
Overlay raw-front matching corroborates name reads with the HP and
attack text printed on the card. Appended columns only, so older
parsers (Dart/web index access) ignore them safely.
Card image URL is derivable from id (TCGplayer CDN), not stored:
  https://tcgplayer-cdn.tcgplayer.com/product/{id}_200w.jpg

Usage:
    python3 build_cards.py [--force] [--out cards.json]

Exit code 0 on success (even if unchanged), 1 on failure.
"""

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(SCRIPT_DIR, "cards.json")
CACHE_ROOT = os.path.join(SCRIPT_DIR, ".cache", "cards")

TCGCSV_BASE = "https://tcgcsv.com"
SOURCE = "TCGCSV daily mirror of TCGplayer Market Price (singles)"
USER_AGENT = "FairBidBackend/1.0 (daily backend refresh)"
POKEMON_CATEGORY_ID = 3


def http_get_json(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def http_get_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8").strip()


def fetch_cached(cache_dir, name, url, force):
    """GET JSON with a per-day on-disk cache; 100ms neighbor sleep on
    real network fetches only."""
    path = os.path.join(cache_dir, name)
    if not force and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    time.sleep(0.1)
    data = http_get_json(url)
    os.makedirs(cache_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    return data


def clean_card_name(name, number):
    """'Masquerain - 003/103' -> 'Masquerain'. Only strips the exact
    trailing ' - <number>' TCGplayer appends; variant brackets stay."""
    if number:
        suffix = f" - {number}"
        if name.endswith(suffix):
            return name[: -len(suffix)].strip()
    return name.strip()


def attack_names(ext):
    """Attack/ability names from extendedData, e.g.
    '[CCC] Shred (70)<br> This attack...' -> 'Shred'. Ability names
    come from CardText ('Ability — Toxic Powder'). Names only --
    the overlay OCR reads the printed attack name, not its text."""
    names = []
    for key in ("Attack 1", "Attack 2", "Attack 3", "Attack 4"):
        raw = ext.get(key) or ""
        raw = re.sub(r"^\s*\[[^\]]*\]\s*", "", raw)
        raw = raw.split("<")[0]
        raw = re.sub(r"\(\d+x?\+?\)\s*$", "", raw).strip()
        raw = re.sub(r"\s+", " ", raw)
        if raw and len(raw) <= 40 and len(raw.split()) <= 5 \
                and raw not in names:
            names.append(raw)
    text = ext.get("CardText") or ""
    for m in re.finditer(r"Ability\s*[—-]\s*([^<\r\n]+)", text):
        name = re.sub(r"\s+", " ", m.group(1)).strip()
        if name and len(name) <= 40 and len(name.split()) <= 5 \
                and name not in names:
            names.append(name)
    return names


def build(price_date, groups, products_by_group, prices_by_group):
    sets = []
    set_index = {}
    rarities = []
    rarity_index = {}
    variants = []
    variant_index = {}
    attacks = []
    attack_index = {}
    cards = []
    product_ids = set()

    def intern(table, index, value):
        if value not in index:
            index[value] = len(table)
            table.append(value)
        return index[value]

    for group in groups:
        gid = group["groupId"]
        products = products_by_group.get(gid, [])
        # Card products only: extendedData carries a collector Number.
        card_products = {}
        for p in products:
            ext = {e["name"]: e["value"] for e in p.get("extendedData", [])}
            number = ext.get("Number")
            if not number:
                continue
            hp_raw = str(ext.get("HP") or "").strip()
            hp = int(hp_raw) if hp_raw.isdigit() else None
            combo = "|".join(attack_names(ext))
            card_products[p["productId"]] = (
                p, number, ext.get("Rarity"), hp,
                intern(attacks, attack_index, combo) if combo else -1,
            )
        if not card_products:
            continue
        sidx = intern(
            sets,
            set_index,
            gid,
        )
        # intern() stored the id; replace with the full set row once.
        if isinstance(sets[sidx], int):
            # JP groups name the set code as a prefix
            # ("S12a: VSTAR Universe"); abbreviation is often
            # empty there. Code is printed bottom-left on JP
            # cards and is the exact-match key (v1.4.25).
            gname = group.get("name") or ""
            abbrev = group.get("abbreviation") or ""
            if not abbrev and ":" in gname:
                abbrev = gname.split(":", 1)[0].strip()
            sets[sidx] = [
                gid,
                gname,
                abbrev,
                (group.get("publishedOn") or "")[:10],
            ]
        priced = set()
        for entry in prices_by_group.get(gid, []):
            pid = entry.get("productId")
            if pid not in card_products:
                continue
            p, number, rarity, hp, atk_idx = card_products[pid]
            market = entry.get("marketPrice")
            cards.append([
                pid,
                clean_card_name(p.get("name") or "", number),
                sidx,
                number,
                intern(rarities, rarity_index, rarity or ""),
                intern(variants, variant_index, entry.get("subTypeName") or "Normal"),
                None if market is None else round(market * 100),
                hp, atk_idx,
            ])
            priced.add(pid)
            product_ids.add(pid)
        # Cards with no price row at all still belong in the catalog
        # (searchable, honest "no price"), as a Normal-variant row.
        for pid, (p, number, rarity, hp, atk_idx) in card_products.items():
            if pid in priced:
                continue
            cards.append([
                pid,
                clean_card_name(p.get("name") or "", number),
                sidx,
                number,
                intern(rarities, rarity_index, rarity or ""),
                intern(variants, variant_index, "Normal"),
                None, hp, atk_idx,
            ])
            product_ids.add(pid)

    cards.sort(key=lambda c: (c[6] is None, -(c[6] or 0), c[1].lower()))
    return {
        "price_date": price_date,
        "source": SOURCE,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "card_count": len(cards),
        "product_count": len(product_ids),
        "sets": sets,
        "rarities": rarities,
        "variants": variants,
        "attacks": attacks,
        "cards": cards,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true",
                        help="refetch from TCGCSV even if today's cache exists")
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help="output path (default: cards.json next to this script)")
    parser.add_argument("--category", type=int,
                        default=POKEMON_CATEGORY_ID,
                        help="TCGCSV category (3=Pokemon EN, 85=Pokemon Japan)")
    parser.add_argument("--since", default="",
                        help="only groups published on/after YYYY-MM-DD")
    parser.add_argument("--min-rows", type=int, default=10000,
                        help="refuse to publish below this row count")
    args = parser.parse_args()

    try:
        last_updated = http_get_text(f"{TCGCSV_BASE}/last-updated.txt")
    except Exception as exc:
        print(f"ERROR: cannot reach TCGCSV last-updated.txt: {exc}",
              file=sys.stderr)
        return 1
    price_date = last_updated[:10]
    cache_dir = os.path.join(CACHE_ROOT, price_date,
                             str(args.category))

    # Never publish older than the existing file (same guard as sealed).
    if os.path.exists(args.out) and not args.force:
        try:
            with open(args.out, encoding="utf-8") as f:
                old_date = json.load(f).get("price_date")
            if old_date and price_date < old_date:
                print(f"Feed date {price_date} is older than existing file "
                      f"({old_date}); keeping existing catalog.")
                return 0
        except (json.JSONDecodeError, OSError):
            pass

    try:
        groups_page = fetch_cached(
            cache_dir, "groups.json",
            f"{TCGCSV_BASE}/tcgplayer/{args.category}/groups",
            args.force)
        groups = groups_page.get("results", [])
        if args.since:
            groups = [g for g in groups
                      if (g.get("publishedOn") or "")[:10] >= args.since]
        products_by_group = {}
        prices_by_group = {}
        for i, group in enumerate(groups):
            gid = group["groupId"]
            try:
                products_by_group[gid] = fetch_cached(
                    cache_dir, f"{gid}-products.json",
                    f"{TCGCSV_BASE}/tcgplayer/{args.category}/{gid}/products",
                    args.force).get("results", [])
                prices_by_group[gid] = fetch_cached(
                    cache_dir, f"{gid}-prices.json",
                    f"{TCGCSV_BASE}/tcgplayer/{args.category}/{gid}/prices",
                    args.force).get("results", [])
            except Exception as exc:
                print(f"WARNING: group {gid} failed: {exc}", file=sys.stderr)
            if (i + 1) % 50 == 0:
                print(f"  ...{i + 1}/{len(groups)} groups", file=sys.stderr)
    except Exception as exc:
        print(f"ERROR: TCGCSV fetch failed: {exc}", file=sys.stderr)
        return 1

    catalog = build(price_date, groups, products_by_group, prices_by_group)
    if catalog["card_count"] < args.min_rows:
        print(f"ERROR: only {catalog['card_count']} card rows built; "
              "refusing to publish a truncated catalog.", file=sys.stderr)
        return 1

    raw = json.dumps(catalog, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    tmp = args.out + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, args.out)
    gz_path = args.out + ".gz"
    with open(gz_path + ".tmp", "wb") as f:
        f.write(gzip.compress(raw, compresslevel=9, mtime=0))
    os.replace(gz_path + ".tmp", gz_path)

    priced = sum(1 for c in catalog["cards"] if c[6] is not None)
    print(f"Source:      {SOURCE}")
    print(f"Price date:  {price_date}")
    print(f"Sets:        {len(catalog['sets'])}")
    print(f"Products:    {catalog['product_count']} card products")
    print(f"Rows:        {catalog['card_count']} (product x variant), "
          f"{priced} priced")
    print(f"Variants:    {', '.join(catalog['variants'])}")
    print(f"Wrote:       {args.out} ({len(raw):,} bytes), "
          f"{gz_path} ({os.path.getsize(gz_path):,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
