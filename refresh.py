#!/usr/bin/env python3
"""Nightly price refresh: re-pull tcgdex pricing for every card in data.json and
rewrite its prices in place. Runs on the VPS (no xlsx needed — data.json is the
source of truth there). Hand-priced graded/manual portfolio entries are left alone.
Raw extras (untracked singles scanned into the portfolio) get today's price too, written
to data.json's extra_prices so this job never writes state.json under the live server.

Run: python3 refresh.py   (pokemon-refresh.timer, daily)
"""
import json, os, tempfile, datetime, urllib.request
from concurrent.futures import ThreadPoolExecutor
from build import fetch, price_for

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data.json")
STATE = os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))


def pricing(setid, n):
    try:  # ponytail: one bad card shouldn't sink the whole nightly run; it keeps yesterday's price
        d = fetch(f"https://api.tcgdex.net/v2/en/cards/{setid}-{n}")
    except RuntimeError:
        return None
    return (d or {}).get("pricing")


def main():
    data = json.load(open(DATA))
    jobs = [(s["id"], c) for s in data["sets"] for c in s["cards"]]
    pf = [c for c in data.get("portfolio", []) if not c.get("graded") and c.get("n")]
    try:
        with open(STATE) as f:
            extras = [e for e in json.load(f).get("extras", []) if e.get("card") and not e.get("grade")]
    except (FileNotFoundError, ValueError):
        extras = []
    with ThreadPoolExecutor(max_workers=16) as ex:
        res = list(ex.map(lambda j: pricing(j[0], j[1]["n"]), jobs))
        pfres = list(ex.map(lambda c: pricing(c["id"], c["n"]), pf))
        xres = list(ex.map(lambda e: pricing(*e["card"].rsplit("-", 1)), extras))

    changed = 0
    for (_, c), p in zip(jobs, res):
        if p is None:
            continue
        for v in c["variants"]:
            new = price_for(v, p)
            if new is not None and new != c["prices"].get(v):
                c["prices"][v] = new
                changed += 1
    for c, p in zip(pf, pfres):
        new = price_for("ex", p) if p else None
        if new is not None and new != c.get("price"):
            c["price"] = new
            changed += 1

    xp = data.setdefault("extra_prices", {})
    for e, p in zip(extras, xres):
        new = price_for(e.get("v") or "normal", p) if p else None
        if new is not None:
            xp[f"{e['card']}|{e.get('v')}"] = new

    data["prices_as_of"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    fd, tmp = tempfile.mkstemp(dir=HERE)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o644)  # mkstemp is 0600; Caddy serves this file
    os.replace(tmp, DATA)
    missed = sum(p is None for p in res + pfres)
    try:  # today's history row for the growth chart (server owns state.json)
        urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:7788/api/value/snapshot", method="POST"), timeout=60)
    except OSError as e:
        print("snapshot failed:", e)
    print(f"refreshed {len(jobs)} cards + {len(pf)} portfolio, {changed} prices changed, {missed} fetch misses")


if __name__ == "__main__":
    main()
