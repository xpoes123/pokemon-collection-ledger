#!/usr/bin/env python3
"""Build data.json for the Pokemon card tracker from the master-set xlsx + tcgdex.

Run: python3 build.py [path/to/Pokemon Master Sets.xlsx]
Card data is cached under cache/ so re-runs (e.g. after editing the sheet) are fast.
"""
import json, sys, os, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
XLSX = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else os.path.expanduser(
    "~/Downloads/Pokemon Master Sets.xlsx")

# sheet name -> tcgdex set id
SETS = {
    "151": "sv03.5", "Obsidian Flames": "sv03", "twm": "sv06",
    "Surging Sparks": "sv08", "Mega Evolutions": "me01", "Destined Rivals": "sv10",
    "SCR": "sv07", "Phantasmal Flames": "me02", "Journey Together": "sv09",
    "CRI": "me04", "POR": "me03", "PRE": "sv08.5", "BLK": "sv10.5b",
    "WHT": "sv10.5w", "Ascended Heros": "me02.5",
    # added after the sheet: no tab in the xlsx, start with nothing owned
    "Pitch Black": "me05", "30th Celebration": "30th", "Delta Reign": "me06",
    "Crown Zenith": "swsh12.5", "Crown Zenith GG": "swsh12.5gg",
    "30th Classic Collection": "30th-c",
    "Paldean Fates": "sv04.5",
}
# order the sets appear on the page (newest-ish / your call — just the dict order)
ORDER = list(SETS.keys())

# spreadsheet column header -> variant key. Unknown headers pass through lowercased.
COLMAP = {"normal": "normal", "reverse": "reverse", "ex": "ex",
          "poke": "poke", "ultra": "ultra", "master": "master", "cool": "cool"}
# extra reverse patterns tracked beyond the sheet's columns (Ascended Heroes has Poké Ball and
# Master Ball reverses like Prismatic; David tracks them as separate prints)
SPECIAL_EXTRA = {"me02.5": ["poke", "master"]}
# variants we can verify per-card from tcgdex; others are "special" (heuristic availability)
STANDARD = {"normal", "reverse", "ex"}


def fetch(url):
    import time
    for attempt in range(3):
        if attempt:
            time.sleep(2 * attempt)  # tcgdex throttles bursts; back off instead of hammering
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:
            pass
    raise RuntimeError("failed: " + url)


def safe_detail(setid, localid):
    """One card that won't load mustn't sink the set: it goes in priceless and the nightly
    refresh prices it."""
    try:
        return card_detail(setid, localid)
    except RuntimeError:
        print(f"  ! {setid}-{localid}: no details (will be priced by refresh)", flush=True)
        return None


def card_detail(setid, localid):
    """tcgdex card detail, cached to disk."""
    fn = os.path.join(CACHE, f"{setid}-{localid}.json")
    if os.path.exists(fn):
        return json.load(open(fn))
    d = fetch(f"https://api.tcgdex.net/v2/en/cards/{setid}-{localid}")
    if d is not None:
        json.dump(d, open(fn, "w"))
    return d


def price_for(variant, pricing):
    """Rough USD market price for a variant. tcgplayer (USD) first, else cardmarket EUR*1.08."""
    tcg = (pricing or {}).get("tcgplayer") or {}
    cm = (pricing or {}).get("cardmarket") or {}

    def tp(key):
        v = tcg.get(key)
        return v.get("marketPrice") if isinstance(v, dict) else None
    if variant == "reverse":
        p = tp("reverse-holofoil")
    elif variant == "ex":
        p = tp("holofoil") or tp("normal")
    elif variant == "normal":
        p = tp("normal") or tp("holofoil")
    else:  # special reverse patterns (poke/master/etc) — approximate
        p = tp("reverse-holofoil") or tp("normal") or tp("holofoil")
    if p is None and cm:  # ponytail: flat 1.08 EUR->USD, good enough for a rough total
        eur = (cm.get("avg-holo") if variant in ("ex", "reverse") else None) or cm.get("avg")
        if eur:
            p = round(eur * 1.08, 2)
    return round(p, 2) if p else None


def read_sheet_owned(ws_rows):
    """rows -> {localId(int): {variant_key: True}} from checkmarks, + column keys used."""
    header = [str(c).strip().lower() if c else "" for c in ws_rows[0]]
    cols = {i: COLMAP.get(h, h) for i, h in enumerate(header) if i > 0 and h}
    owned = {}
    for row in ws_rows[1:]:
        if not row or row[0] is None:
            continue
        try:
            cid = int(float(row[0]))
        except (ValueError, TypeError):
            continue
        marks = {cols[i]: True for i in range(1, len(row))
                 if i in cols and row[i] not in (None, "", " ")}
        if marks:
            owned[cid] = marks
    return owned, list(cols.values())


def build_set(sheet, setid, owned=None, special_cols=()):
    """One set's entry for data.json: every card from tcgdex with its variants, prices and
    owned marks (seeded from the sheet, if it has a tab)."""
    owned = owned or {}
    special_cols = list(special_cols) + [c for c in SPECIAL_EXTRA.get(setid, []) if c not in special_cols]
    setmeta = fetch(f"https://api.tcgdex.net/v2/en/sets/{setid}")
    briefs = setmeta["cards"]
    print(f"{sheet:20s} {setid:8s} {len(briefs)} cards, "
          f"{sum(len(v) for v in owned.values())} owned marks", flush=True)

    os.makedirs(CACHE, exist_ok=True)
    details = {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        for b, d in zip(briefs, ex.map(
                lambda b: safe_detail(setid, b["localId"]), briefs)):
            details[b["localId"]] = d

    cards = []
    for b in briefs:
        lid = b["localId"]
        try:
            n = int(lid)
        except ValueError:
            n = None  # non-numeric promo-ish id; still show, just won't seed
        d = details.get(lid) or {}
        name = d.get("name") or b.get("name") or lid
        rarity = d.get("rarity", "")
        tv = d.get("variants", {}) or {}
        is_ex = name.lower().endswith(" ex")

        avail = []
        if not is_ex:
            avail.append("normal")            # ex cards' only print is the ex holo
        # tcgdex's variant flags lag for new sets (Delta Reign said no reverses), but a
        # reverse-holofoil price on tcgplayer means the print exists
        has_rev = tv.get("reverse") or "reverse-holofoil" in (((d.get("pricing") or {}).get("tcgplayer")) or {})
        if has_rev:
            avail.append("reverse")
        if is_ex:
            avail.append("ex")
        # special reverse patterns (Poke/Master Ball etc): non-ex cards that have a reverse
        for sc in special_cols:
            if not is_ex and has_rev:
                avail.append(sc)

        seed = dict(owned.get(n, {})) if n is not None else {}
        # the sheet ticks "normal" and "ex" for the same print (one card, not two): fold the
        # stray one into the print this card has, or it's counted twice
        for a, b in (("normal", "ex"), ("ex", "normal")):
            if a in seed and a not in avail and b in avail:
                v = seed.pop(a)
                seed[b] = seed.get(b) or v
        # keep a seed even if we didn't mark that variant available (sheet wins)
        for k in seed:
            if k not in avail:
                avail.append(k)

        prices = {v: price_for(v, d.get("pricing")) for v in avail}
        cards.append({
            "n": lid,
            "name": name,
            "rarity": rarity,
            "img": b.get("image"),   # append /low.webp on the page
            "variants": avail,
            "owned": {k: True for k in seed},
            "prices": prices,
        })
    # the code printed on the cards (PBL, ASC, MEW...): the station labels KEEPs with it so
    # they go straight into that set's box. Crown Zenith's gallery (CRZ:GG) shares CRZ's box.
    code = ((setmeta.get("abbreviation") or {}).get("official") or "").split(":")[0]
    code = {"30th-c": "30CC"}.get(setid, code)   # shares 30th Celebration's "30C"; the box label must differ
    return {"sheet": sheet, "id": setid, "name": setmeta["name"], "code": code, "cards": cards}


def main():
    import openpyxl
    wb = openpyxl.load_workbook(XLSX, read_only=True, data_only=True)
    out = []
    for sheet in ORDER:
        owned, special_cols = {}, []
        if sheet in wb.sheetnames:
            owned, sheet_cols = read_sheet_owned(list(wb[sheet].iter_rows(values_only=True)))
            special_cols = [c for c in sheet_cols if c not in STANDARD]
        out.append(build_set(sheet, SETS[sheet], owned, special_cols))

    json.dump({"sets": out}, open(os.path.join(HERE, "data.json"), "w"))
    tot = sum(len(s["cards"]) for s in out)
    print(f"\nwrote data.json — {len(out)} sets, {tot} cards")


def add_sets(names, replace=False):
    """Append sets to the existing data.json without the xlsx (the VPS has only data.json):
    python3 build.py --add "Pitch Black" "Delta Reign". Leaves every other set, and the
    portfolio, untouched; ownership lives in state.json anyway."""
    path = os.path.join(HERE, "data.json")
    data = json.load(open(path))
    have = {s["id"] for s in data["sets"]}
    for name in names:
        if SETS[name] in have and not replace:
            print(f"{name}: already in data.json")
            continue
        new = build_set(name, SETS[name])
        if SETS[name] in have:  # --readd: rebuild in place (keeps its position; ownership is in state.json)
            data["sets"] = [new if x["id"] == SETS[name] else x for x in data["sets"]]
        else:
            data["sets"].append(new)
    tmp = path + ".tmp"
    json.dump(data, open(tmp, "w"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--add"]:
        add_sets(sys.argv[2:])
    elif sys.argv[1:2] == ["--readd"]:
        add_sets(sys.argv[2:], replace=True)
    else:
        main()
