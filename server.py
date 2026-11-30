#!/usr/bin/env python3
"""Tiny state API for the Pokémon tracker so stats are shared (everyone sees the
same collection) but only someone who knows the edit password can write.

GET  /api/state            -> {"owned": {...}, "packs": {...}, "extras": [...]}   (public)
PUT  /api/state            -> write owned+packs; requires  Authorization: Bearer <EDIT_TOKEN>
POST/PATCH/DELETE /api/extras[/<id>] -> portfolio cards outside the master sets (slabs,
                              untracked singles, extra copies); editors only
GET /api/gpu-claim         -> {claimed: bool}: the station holds the homelab GPU; other
                              projects' LLM queues should wait (like for the TV)

EDIT_TOKEN is the shared edit password (e.g. "pokemon") — any computer that types
it in the browser gets write access. Not adversarial; just keeps viewers read-only.

State is a single JSON file (STATE_FILE). Single user, low traffic — Flask's
built-in server behind Caddy is plenty. Guardian restarts it if it dies.
"""
import base64, collections, difflib, io, json, os, re, tempfile, threading, time, urllib.parse, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from build import fetch, price_for
from PIL import Image
from flask import Flask, request, jsonify, send_from_directory

STATE_FILE = os.environ.get("STATE_FILE", os.path.join(os.path.dirname(__file__), "state.json"))
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")
EDIT_TOKEN = os.environ["EDIT_TOKEN"]          # required — no default, fail loud
DEFAULT = {"owned": {}, "packs": {}, "extras": []}

app = Flask(__name__)


state_lock = threading.Lock()  # read-modify-write of state.json across request threads


def load():
    try:
        with open(STATE_FILE) as f:
            return {**DEFAULT, **json.load(f)}
    except (FileNotFoundError, json.JSONDecodeError):
        return json.loads(json.dumps(DEFAULT))


def authed():
    return request.headers.get("Authorization", "") == f"Bearer {EDIT_TOKEN}"


def save(state):
    # atomic write so a crash mid-write can't corrupt the file
    d = os.path.dirname(STATE_FILE) or "."
    fd, tmp = tempfile.mkstemp(dir=d)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


@app.get("/api/state")
def get_state():
    return jsonify(load())


def worth(data, state):
    """Collection worth, the same math as the page's "Collection worth" (index.html
    worth()). Every owned master-set card counts once at its raw price. The static chase
    portfolio and the extras then only add what isn't already counted: a portfolio card
    owned in its set adds nothing, and a slab of an owned master-set card adds its graded
    price minus the raw price already in the set."""
    owned = state["owned"]
    is_owned = lambda sid, c, v: owned.get(f"{sid}|{c['n']}|{v}", c["owned"].get(v, False))
    cards = {(s["id"], c["n"]): c for s in data["sets"] for c in s["cards"]}
    img = lambda u: (u if u.startswith("http") else "https://pokemon.djiang.xyz/" + u) if u else None
    sets, gown, items, held, extra_top = [], 0.0, {}, [], []
    for s in data["sets"]:
        own = need = 0.0
        have = total = 0
        for c in s["cards"]:
            for v in c["variants"]:
                p = c["prices"].get(v) or 0
                total += 1
                if is_owned(s["id"], c, v):
                    own += p
                    have += 1
                    items[f"{s['id']}|{c['n']}|{v}"] = p
                    held.append({"name": c.get("name", ""), "set": s.get("name", ""), "n": c["n"], "variant": v,
                                 "rarity": c.get("rarity", ""), "grade": "raw", "price_usd": p,
                                 "img": img(c.get("img")) and (img(c["img"]) + ("" if c["img"].startswith("img/") else "/low.webp"))})
                else:
                    need += p
        sets.append({"name": s.get("name", s["id"]), "code": s.get("code", ""), "owned_value": round(own, 2), "cost_to_finish": round(need, 2),
                     "owned_count": have, "total_count": total, "complete_pct": round(have / total * 100, 1) if total else 0})
        gown += own
    pf = []
    for c in data.get("portfolio", []):
        tc = cards.get((c.get("id"), c.get("n")))
        counted = bool(tc) and any(is_owned(c["id"], tc, v) for v in tc["variants"])
        pf.append({"name": c["name"], "grade": c.get("rarity"), "price_usd": 0 if counted else c.get("price") or 0})
        st = next((x for x in data["sets"] if x["id"] == c.get("id")), None)
        g = c.get("graded") and any(ch.isdigit() for ch in c.get("rarity") or "")
        extra_top.append({"name": c["name"], "set": c.get("setlabel") or (st or {}).get("name", ""), "n": c.get("n", ""),
                          "rarity": "" if g else c.get("rarity", ""), "grade": c["rarity"] if g else "raw",
                          "price_usd": pf[-1]["price_usd"], "img": img(c.get("img")) and (img(c["img"]) + ("" if c["img"].startswith("img/") else "/low.webp"))})
        items[f"pf|{c.get('id')}|{c.get('n')}|{c['name']}|{c.get('rarity')}"] = pf[-1]["price_usd"]
    xp = data.get("extra_prices", {})
    for e in state["extras"]:
        price = (xp.get(f"{e.get('card')}|{e.get('v')}") if not e.get("grade") else None) or e.get("price") or 0
        tc = cards.get((e.get("set"), e.get("n")))
        if e.get("grade") and tc and is_owned(e["set"], tc, e.get("v")):
            price = max(price - (tc["prices"].get(e.get("v")) or 0), 0)
        pf.append({"name": e["name"], "grade": e.get("grade") or "raw", "price_usd": round(price, 2)})
        u = e.get("img") or ""
        extra_top.append({"name": e["name"], "set": e.get("set_name", ""), "n": e.get("n", ""), "rarity": "",
                          "grade": e.get("grade") or "raw", "price_usd": pf[-1]["price_usd"],
                          "img": (u if u.endswith(".webp") else u + "/low.webp") if u.startswith("http") else None})
        items["x|" + e.get("id", "")] = pf[-1]["price_usd"]
    pf_total = sum(c["price_usd"] for c in pf)
    graded = sum(c["price_usd"] for c in pf if (c.get("grade") or "").split(" ")[0] in ("PSA", "CGC", "BGS", "TAG"))
    top = sorted(held + [c for c in extra_top if c["price_usd"]], key=lambda c: -c["price_usd"])[:25]
    return {"as_of": data.get("prices_as_of"), "total_usd": round(gown + pf_total, 2),
            "sets": sets, "portfolio": pf, "portfolio_total_usd": round(pf_total, 2),
            # additive fields for finance's detail view
            "breakdown": {"master_sets_usd": round(gown, 2), "graded_usd": round(graded, 2),
                          "other_singles_usd": round(pf_total - graded, 2)},
            "cards_owned": len(held) + sum(1 for c in pf if c["price_usd"]), "top_cards": top, "_items": items}


HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")


def series(rows):
    """Daily value with the growth split out: a day's return only counts cards held the day
    before (price moves), so cards added that day show up as added_usd, not as gain."""
    out, cum, prev = [], 1.0, None
    for r in rows:
        it = r["items"]
        row = {"date": r["date"], "total_usd": r["total_usd"], "added_usd": 0.0, "removed_usd": 0.0,
               "market_change_usd": 0.0, "daily_return_pct": 0.0}
        if prev:
            held = it.keys() & prev.keys()
            before, after = sum(prev[k] for k in held), sum(it[k] for k in held)
            row["added_usd"] = round(sum(v for k, v in it.items() if k not in prev), 2)
            row["removed_usd"] = round(sum(v for k, v in prev.items() if k not in it), 2)
            row["market_change_usd"] = round(after - before, 2)
            if before:
                row["daily_return_pct"] = round((after / before - 1) * 100, 3)
                cum *= after / before
        row["cum_return_pct"] = round((cum - 1) * 100, 3)
        out.append(row)
        prev = it
    return out


def snapshot():
    """Today's per-card values (run after the nightly price refresh). One row per day."""
    with open(DATA_FILE) as f:
        data = json.load(f)
    w = worth(data, load())
    try:
        with open(HISTORY_FILE) as f:
            rows = json.load(f)
    except (FileNotFoundError, ValueError):
        rows = []
    today = time.strftime("%Y-%m-%d")
    # ponytail: ~1.8k keys/day, ~25MB/yr of JSON; thin old rows to weekly if it ever matters
    rows = [r for r in rows if r["date"] != today] + [{"date": today, "total_usd": w["total_usd"], "items": w["_items"]}]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(HISTORY_FILE))
    with os.fdopen(fd, "w") as f:
        json.dump(rows, f)
    os.replace(tmp, HISTORY_FILE)
    return rows


@app.get("/api/value")
def get_value():
    """finance reads total_usd daily."""
    with open(DATA_FILE) as f:
        data = json.load(f)
    w = worth(data, load())
    w.pop("_items")
    return jsonify(w)


@app.get("/api/value/history")
def value_history():
    """Daily total + growth without new cards: [{date, total_usd, added_usd, removed_usd,
    market_change_usd, daily_return_pct, cum_return_pct}]. Rows start the day tracking began."""
    try:
        with open(HISTORY_FILE) as f:
            rows = json.load(f)
    except (FileNotFoundError, ValueError):
        rows = []
    return jsonify(series(rows))


@app.post("/api/value/snapshot")
def value_snapshot():
    """The nightly refresh calls this after new prices land; idempotent per day."""
    return jsonify(series(snapshot())[-1])


@app.get("/api/search")
def search_any():
    """Every English print of a name, any set: the ? sheet's "not listed?" box beyond the master sets."""
    q, n = request.args.get("q", "").strip()[:60], _num(request.args.get("n", ""))
    if len(q) < 3:
        return jsonify([])
    briefs = [b for b in _briefs(q) if not n or _num(b["localId"]) == n]
    return jsonify([{"id": b["id"], "name": b["name"], "n": b["localId"], "set": b["id"].rsplit("-", 1)[0].upper(),
                     "img": b.get("image")} for b in briefs[:24]])


@app.get("/api/card/<cid>")
def card_any(cid):
    b = tcgdex("cards/" + urllib.parse.quote(cid))
    if not b:
        return jsonify(error="unknown card"), 404
    return jsonify(_ext({"id": b["id"], "name": b["name"], "localId": b["localId"], "image": b.get("image")}, "normal", True))


@app.get("/api/check")
def check():
    """Is this edit password right? Lets the station stop before you deal anything."""
    return (jsonify(ok=True), 200) if authed() else (jsonify(error="unauthorized"), 401)


EXTRA_FIELDS = {"name": str, "set_name": str, "n": str, "card": str, "set": str, "v": str,
                "grade": str, "price": (int, float), "img": str}


@app.post("/api/extras")
def add_extra():
    if not authed():
        return jsonify(error="unauthorized"), 401
    body = request.get_json(silent=True) or {}
    e = {k: body[k] for k, t in EXTRA_FIELDS.items() if isinstance(body.get(k), t)}
    if not e.get("name"):
        return jsonify(error="need at least a name"), 400
    e.update(id=uuid.uuid4().hex[:10], added=time.strftime("%Y-%m-%d"))
    with state_lock:
        st = load()
        st["extras"].append(e)
        save(st)
    return jsonify(e)


@app.patch("/api/extras/<eid>")
def edit_extra(eid):
    if not authed():
        return jsonify(error="unauthorized"), 401
    body = request.get_json(silent=True) or {}
    with state_lock:
        st = load()
        e = next((x for x in st["extras"] if x["id"] == eid), None)
        if e is None:
            return jsonify(error="unknown"), 404
        e.update({k: body[k] for k in ("price", "grade") if isinstance(body.get(k), EXTRA_FIELDS[k])})
        save(st)
    return jsonify(e)


@app.delete("/api/extras/<eid>")
def delete_extra(eid):
    if not authed():
        return jsonify(error="unauthorized"), 401
    with state_lock:
        st = load()
        st["extras"] = [x for x in st["extras"] if x["id"] != eid]
        save(st)
    return jsonify(ok=True)


SCAN_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["cards"],
               "properties": {"cards": {"type": "array", "items": {
                   "type": "object", "additionalProperties": False,
                   "required": ["name", "number", "total", "full_art", "finish", "grader", "grade", "box"],
                   "properties": {"name": {"type": "string"}, "number": {"type": "string"},
                                  "total": {"type": "string"},
                                  "full_art": {"type": "boolean"},
                                  "finish": {"type": "string",
                                             "enum": ["normal", "reverse", "poke", "master"]},
                                  "grader": {"type": "string",
                                             "enum": ["", "PSA", "BGS", "CGC", "TAG", "other"]},
                                  "grade": {"type": "string"},
                                  "box": {"type": "array", "items": {"type": "integer"},
                                          "minItems": 4, "maxItems": 4}}}}}}
SCAN_PROMPT = ("Every Pokémon TCG card visible in this photo (one card, a table spread, a binder "
               "page, or graded slabs), in reading order. For each: the name exactly as printed "
               "(e.g. \"Charizard ex\"); the collector number printed small in the bottom-left "
               "corner (NOT the HP at the top right), split at the slash: number=\"199\" and "
               "total=\"165\" from \"199/165\" (total empty if there is no slash); full_art: true "
               "if the artwork covers the whole card (illustration rare, special art, gold) and "
               "false for a normal card with the picture in a window; "
               "the finish: \"reverse\" if the holo shine is on the card body rather than the art, "
               "\"poke\" or \"master\" if that reverse foil has a Poké Ball or Master Ball pattern, "
               "else \"normal\". If the card is sealed in a graded slab, grader is the company on "
               "the label (PSA, BGS, CGC, TAG, or other) and grade is the grade on the label "
               "(e.g. \"10\", \"9.5\"); otherwise both empty. box is the card's (or slab's) "
               "bounding box as [x1, y1, x2, y2] in 0-1000 coordinates relative to the image "
               "width and height. Skip cards you can't read.")


TILE_NOTE = " This is a crop of a bigger photo: skip any card cut off by the image edge."
# Station slots: one card per crop, and finish comes from the batch toggle, so a slimmer
# answer (no finish/box) — half the output tokens. Measured on a real 12-card batch:
# 25s -> 8.7s with this + 3 reads in flight, same names, more numbers right than smaller crops.
# (Benchmarks with the model already loaded; see OLLAMA_SLOT_MODEL for the reload trap.)
def slot_schema(slabs):
    keys = ("name", "number", "total", "full_art") + (("grader", "grade") if slabs else ())
    return {"type": "object", "additionalProperties": False, "required": list(keys),
            "properties": {k: {"type": "boolean" if k == "full_art" else "string"} for k in keys}}


# No concrete example numbers: when it can't read the number the model copied the example
# ("070/217") onto cards from other sets. Slabs are only asked about on the single-card layout
# (on the grid, two plain cards came back as "PSA 10" / "none none").
SLOT_PROMPT = ("Pokémon TCG card photo, one slot of a sorting grid. Report only the card closest "
               "to the centre; ignore other cards at the edges. name: exactly as printed at the top "
               "(empty if the name is cut off or unreadable). number/total: the small collector "
               "number in the bottom-left corner, NNN/TTT, split at the slash (NOT the HP); leave "
               "both empty if you can't read it, never guess. full_art: true if the artwork covers "
               "the whole card.")
SLAB_NOTE = (" If the card is sealed in a graded slab: grader is the label's company (PSA, BGS, "
             "CGC, TAG) and grade its grade; otherwise both empty.")
SLOT_PARALLEL = 3


# energy-type symbols printed in card names ("Voltaic ⚡ Energy" is Voltaic Lightning Energy)
_SYMBOLS = {"⚡": "lightning", "🔥": "fire", "💧": "water", "🌿": "grass", "🍃": "grass", "👊": "fighting",
            "✊": "fighting", "🔮": "psychic", "👁": "psychic", "🌙": "darkness", "⚫": "darkness",
            "⚙": "metal", "🐉": "dragon", "⭐": "colorless"}


def _norm(name):
    for sym, word in _SYMBOLS.items():
        name = name.replace(sym, " " + word + " ")
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _in_order(read, card):
    """Every word read appears in the card's name, in order ('Voltaic Energy' in 'Voltaic
    Lightning Energy'): a dropped word or an unknown symbol, not a different card."""
    want, have = re.findall(r"[a-z0-9]+", read.lower()), iter(re.findall(r"[a-z0-9]+", card.lower()))
    return len(want) >= 2 and all(w in have for w in want)


def _num(x):
    m = re.match(r"\D*0*(\d+)", x or "")
    return m[1] if m else None


_TCGDEX = {}


def tcgdex(path):
    """Cached tcgdex GET. Failures aren't cached (lru_cache kept a None from one hiccup or
    rate limit forever, silently breaking that card's lookup until a restart)."""
    if path not in _TCGDEX:
        try:
            got = fetch("https://api.tcgdex.net/v2/en/" + path)
        except RuntimeError:
            return None
        if len(_TCGDEX) > 4000:  # ponytail: crude bound, plenty for a sorting session
            _TCGDEX.clear()
        _TCGDEX[path] = got
    return _TCGDEX[path]


def set_total(setid):
    return _num(str(((tcgdex("sets/" + setid) or {}).get("cardCount") or {}).get("official", "")))


def _secret(h):
    """IR/SIR/gold prints are numbered past the set's official total."""
    st = int(set_total(h["set"]) or 0)
    return bool(st) and int(_num(h["n"]) or 0) > st


def _cands(data, name):
    """Every tracked card this name could be (similarity >= 0.8), with its score."""
    want, out = _norm(name), []
    for s in data["sets"]:
        for c in s["cards"]:
            cn = _norm(c["name"])
            sc = difflib.SequenceMatcher(None, want, cn).ratio()
            # the owner ("Erika's", "N's", "Team Rocket's") is small print above the name and
            # often missed: "Weepinbell" must still consider Erika's Weepinbell
            if len(want) >= 4 and cn.endswith(want) and "s" in cn[:-len(want)]:
                sc = max(sc, 0.95)   # "Reshiram" (0.89 vs N's Reshiram) must stay in the race
            elif sc < 0.8 and _in_order(name, c["name"]):
                sc = 0.9
            if sc >= 0.8:
                out.append({"set": s["id"], "n": c["n"], "name": c["name"], "_s": sc})
    return out


def match(data, name, number, total="", prefer=(), full_art=None):
    """Tracked-set cards for a read, best first. The name is the reliable part of a read
    (numbers get confused with HP on small/far cards), so: cards named like this, an
    exact number hit wins outright; otherwise narrow to the set whose official total was
    read (or the photo's majority set, `prefer`) and take the print nearest the read number
    on the same side of the total (regular vs secret/IR: the full_art read decides, else the
    number). Tolerates OCR slop: "181/167",
    "Greedentex" ~ "Greedent ex". Empty when nothing tracked has this name."""
    num, tot = _num(number), _num(total)
    cands = _cands(data, name)
    if not cands:
        return []
    # number + set total both agree: that beats a slightly better name (a read that
    # dropped "N's" from "N's Darumaka" must not land on plain Darumaka in another set)
    pinned = [h for h in cands if num and tot and _num(h["n"]) == num and set_total(h["set"]) == tot]
    # ...unless that set has a clearly better name: "N's Vanillite" read with N's Vanilluxe's
    # number is still N's Vanillite
    pinned = [h for h in pinned if h["_s"] >= max(c["_s"] for c in cands if c["set"] == h["set"]) - 0.05]
    if pinned:
        return [{k: v for k, v in h.items() if k != "_s"} for h in sorted(pinned, key=lambda h: -h["_s"])]
    # the printed total is read far more reliably than the number: if it names a set that
    # has a close name, stay in that set ("Zorua" read off N's Zorua must not jump to plain
    # Zorua in White Flare, whose total doesn't match)
    in_total = [h for h in cands if tot and set_total(h["set"]) == tot]
    if in_total:
        cands = in_total
    best = max(h["_s"] for h in cands)
    cands = [h for h in cands if h["_s"] >= best - 0.05]
    exact = [h for h in cands if num and _num(h["n"]) == num]
    # the batch clearly voted for a set that has this card: a number hit elsewhere is a misread
    # (Pitch Black's Lampent 037 read as 017 = White Flare's Lampent)
    if prefer and any(h["set"] in prefer for h in cands):
        exact = [h for h in exact if h["set"] in prefer]
    if exact:
        if tot and len(exact) > 1:
            exact.sort(key=lambda h: set_total(h["set"]) != tot)
        exact.sort(key=lambda h: -h["_s"])  # stable: total breaks name ties
        pool = exact
    else:
        in_set = [h for h in cands if tot and set_total(h["set"]) == tot] or \
                 [h for h in cands if h["set"] in prefer] or cands
        n = int(num) if num else 0

        # full art vs picture-in-a-window is easy to see, so it picks regular vs IR/secret.
        # Without it, a number past the total only counts when it lands within a few of a
        # real secret print: a junk read must not promote a common to a $100 card.
        secret = full_art if full_art is not None else \
            any(_secret(h) and abs(int(_num(h["n"]) or 0) - n) <= 3 for h in in_set)

        def key(h):
            return (_secret(h) != secret, abs(int(_num(h["n"]) or 0) - n))
        pool = sorted(in_set, key=key)
    return [{k: v for k, v in h.items() if k != "_s"} for h in pool]


def _briefs(name):
    """Every English print on tcgdex with this name (not Pocket)."""
    briefs = tcgdex("cards?name=" + urllib.parse.quote(name)) or []
    if not briefs and re.findall(r"[A-Za-z]{4,}", name):
        # tcgdex wants the exact spelling ("Blastoise&Piplup GX" finds nothing): search the
        # longest word and keep close names
        word = max(re.findall(r"[A-Za-z]{4,}", name), key=len)
        briefs = [b for b in tcgdex("cards?name=" + urllib.parse.quote(word)) or []
                  if difflib.SequenceMatcher(None, _norm(name), _norm(b["name"])).ratio() >= 0.8]
    return [b for b in briefs if "/tcgp/" not in (b.get("image") or "")]


def _ext(b, finish, sure, alts=1):
    d = tcgdex("cards/" + b["id"]) or {}
    return {"id": b["id"], "name": d.get("name", b["name"]), "n": b["localId"],
            "set_name": (d.get("set") or {}).get("name", b["id"].rsplit("-", 1)[0]),
            "rarity": d.get("rarity", ""), "img": b.get("image"),
            "price": price_for("reverse" if finish != "normal" else "normal", d.get("pricing")),
            "alts": alts, "sure": sure}


def lookup(name, number, total, finish, prefer=(), full_art=None):
    """Any English card on tcgdex (sets we don't track: a new set, vintage, promos). Same idea
    as match(): the name finds the prints, then the set the printed total (or the batch's
    vote, `prefer`) names, then the nearest number. sure only when the number agrees or the
    exact name has one print in that set."""
    num, tot = _num(number), _num(total)
    briefs = _briefs(name)
    if not any(b["id"].rsplit("-", 1)[0] in prefer for b in briefs):
        # misspelled read ("Crandidos"): fuzzy-match the names in the batch's set
        briefs += [b for sid in prefer for b in (tcgdex("sets/" + sid) or {}).get("cards", [])
                   if difflib.SequenceMatcher(None, _norm(name), _norm(b["name"])).ratio() >= 0.8]
    if not briefs:
        return None
    setid = lambda b: b["id"].rsplit("-", 1)[0]
    exact = [b for b in briefs if num and _num(b.get("localId")) == num]
    if tot and len(exact) > 1:  # reprints share name+number; the printed total picks the set
        exact.sort(key=lambda b: set_total(setid(b)) != tot)
    voted = [b for b in briefs if setid(b) in prefer]
    if exact and (setid(exact[0]) in prefer or not voted and
                  (len(exact) == 1 or not tot or set_total(setid(exact[0])) == tot)):
        # name + number agree: one such print anywhere (totals get misread) or the total agrees
        pool, sure = exact, len(exact) == 1 or set_total(setid(exact[0])) == tot
    else:
        in_set = [b for b in briefs if setid(b) in prefer] or \
                 [b for b in briefs if tot and set_total(setid(b)) == tot]
        if not in_set:  # nothing ties it to a set: only an exact number is worth showing
            if not exact:
                return None
            pool, sure = exact, False
        else:
            n = int(num or 0)
            secret = lambda b: int(_num(b.get("localId")) or 0) > int(set_total(setid(b)) or 10**6)
            pool = sorted(in_set, key=lambda b: ((secret(b) != bool(full_art)) if full_art is not None else 0,
                                                 abs(int(_num(b.get("localId")) or 0) - n)))
            twins = [b for b in in_set if _norm(b["name"]) == _norm(pool[0]["name"]) and
                     (full_art is None or secret(b) == secret(pool[0]))]
            sure = _norm(pool[0]["name"]) == _norm(name) and len(twins) == 1
    return _ext(pool[0], finish, sure, len(pool))


def resolve(data, cards, prefer=None, mixed=False, contending=()):
    """Match every card read from one photo/batch. Piles are usually one set: the set whose
    official total was read most often (else the set most confident cards landed in) breaks
    ties for the doubtful ones."""
    if prefer is None and len(cards) >= 3:
        # names survive blur that digits don't: three '/094' misreads of Pitch Black's '/084'
        # named Phantasmal Flames (94) while all 10 names were Pitch Black cards
        best, votes = name_vote(data, cards)
        # sets with a real share of the batch: a name they also have isn't settled by whichever
        # set wins (a Delta Reign Floragato in a mostly-Journey Together batch)
        contending = tuple(s for s, k in votes.items() if k >= max(2, 0.2 * len(cards)))
        if best:
            return resolve(data, cards, (best,), contending=contending)
    if prefer is None:
        totals = collections.Counter(_num(c.get("total", "")) for c in cards)
        prefer = ()
        # the most common non-blank total, if seen at least twice. If it's an untracked set's
        # (Pitch Black's 84), prefer stays empty and the confident-match vote below names it
        top = [(t, k) for t, k in totals.most_common() if t]
        if top and top[0][1] >= 2:
            prefer = tuple(s["id"] for s in data["sets"] if set_total(s["id"]) == top[0][0])
    out = []
    for c in cards:
        m = match(data, c["name"], c["number"], c.get("total", ""), prefer, c.get("full_art"))[:3]
        ext = None if m else lookup(c["name"], c["number"], c.get("total", ""), c["finish"],
                                    prefer, c.get("full_art"))
        tracked = {s["id"] for s in data["sets"]}
        tot = _num(c.get("total", ""))
        if mixed and not (m and _num(m[0]["n"]) == _num(c["number"]) and (not tot or set_total(m[0]["set"]) == tot)):
            # mixed singles (IRs/SIRs from anywhere): the card's own number + total can name any
            # print on tcgdex, tracked or not; that beats a same-name guess from a tracked set
            x = lookup(c["name"], c["number"], c.get("total", ""), c["finish"], (), c.get("full_art"))
            xs = x["id"].rsplit("-", 1)[0] if x else None
            if x and _num(x["n"]) == _num(c["number"]) and (not tot or set_total(xs) == tot):
                m, ext = ([{"set": xs, "n": x["n"], "name": x["name"]}], None) if xs in tracked else ([], x)
        # a batch from a set we don't track (Pitch Black): names like Fomantis also exist in
        # tracked sets, so when the batch votes for an untracked set, look there first
        tot_ok = not _num(c.get("total", "")) or set_total(m[0]["set"]) == _num(c.get("total", "")) if m else False
        if not mixed and m and any(p not in tracked for p in prefer) and not (_num(m[0]["n"]) == _num(c["number"]) and tot_ok):
            x = lookup(c["name"], c["number"], c.get("total", ""), c["finish"], prefer, c.get("full_art"))
            if x and x["id"].rsplit("-", 1)[0] in prefer:
                m, ext = [], x
        # sure = the number agrees, or the name is exact and only one print of it anywhere
        # is on the read's side (regular vs full art); the station asks about the rest
        tot = _num(c.get("total", ""))
        voted = bool(m) and m[0]["set"] in prefer
        # every print this read could be: same side of the total, any close name (plain
        # "Vanillite" could be N's Vanillite), within the batch's voted set when the card landed
        # there (Goldeen exists in four sets, once in Pitch Black), else across all sets
        twins = [h for h in (_cands(data, c["name"]) if m else [])
                 if h["_s"] >= 0.85 and _secret(h) == _secret(m[0]) and
                 (not voted or h["set"] in prefer or h["set"] in contending)]
        # a total that is some OTHER set's real total says the name is wrong ("Leavanny" /217 was
        # a cut-off Beautifly); a total no set has ('/099') is just a misread digit
        tot_ok = bool(m) and (not tot or set_total(m[0]["set"]) == tot or
                              not any(set_total(st["id"]) == tot for st in data["sets"]))
        # ...and a total one digit off another set that also has this card is a near-miss for
        # it: a 30th Celebration Tropius read '/129' (30th = 128) in a Pitch Black batch
        near = lambda a, b: bool(a and b) and len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1
        if tot_ok and tot and m and set_total(m[0]["set"]) != tot and any(near(tot, set_total(h["set"])) and h["set"] != m[0]["set"]
                                        for h in _cands(data, c["name"]) if h["_s"] >= 0.85):
            tot_ok = False
        sure = bool(m) and tot_ok and \
            (_num(m[0]["n"]) == _num(c["number"]) or _norm(m[0]["name"]) == _norm(c["name"]) and len(twins) == 1) or \
            bool(ext) and ext["sure"]
        if m and not sure and not ext and _num(c["number"]) and not any(_num(h["n"]) == _num(c["number"]) for h in m):
            # none of our prints has the number read, but some untracked print does (Paldean
            # Fates Raichu 019 vs our 151/Ascended Heroes Raichus): offer it in the "?" list
            x = lookup(c["name"], c["number"], c.get("total", ""), c["finish"], (), c.get("full_art"))
            if x and _num(x["n"]) == _num(c["number"]) and x["id"].rsplit("-", 1)[0] not in tracked:
                ext = {**x, "sure": False}
        out.append({"read": c, "matches": m, "ext": ext, "sure": sure})
    return out


# ---- artwork: different printings of a Pokémon almost always have different art, and art
# survives the blur/glare that makes the tiny set code and number unreadable. ORB features of
# the scanned crop vs each candidate print's official image (cached), RANSAC inliers = score.
# On David's verified crops the decisive picks (best >= 2x runner-up) were right, catching
# Floragato DLR-vs-JTG, Tropius 30th-vs-PBL, Charcadet PBL-vs-PFL; reprints that reuse art
# (Ralts MEG/ASC, Dreepy x3) tie and are left to the other signals.
ART_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "artcache")


def _art_ref(data_card):
    sid, c = data_card
    fn = os.path.join(ART_DIR, f"{sid}_{c['n']}.png")
    if not os.path.exists(fn):
        img = c.get("img") or ""
        url = img if img.startswith("http") else \
            "https://assets.tcgdex.net/en/" + img.split("en_")[1].rsplit(".", 1)[0].replace("_", "/") if "en_" in img else ""
        if not url:
            return None
        try:
            with urllib.request.urlopen(url + "/high.png", timeout=20) as r:
                raw = r.read()
        except Exception:
            return None
        os.makedirs(ART_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=ART_DIR)       # atomic: parallel reads never see half a file
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp, fn)
    return fn


def art_scores(crop, prints):
    """{(set, n): inliers} for each candidate print, or {} if OpenCV isn't available."""
    try:
        import cv2, numpy as np
    except ImportError:
        return {}
    orb, bf = cv2.ORB_create(1500), cv2.BFMatcher(cv2.NORM_HAMMING)

    def feats(g):
        g = cv2.resize(g, (int(g.shape[1] * 700 / g.shape[0]), 700))
        return orb.detectAndCompute(g, None)
    q = cv2.imdecode(np.frombuffer(crop, np.uint8), cv2.IMREAD_GRAYSCALE)
    if q is None:
        return {}
    qk, qd = feats(q)
    out = {}
    for sid, c in prints:
        fn = _art_ref((sid, c))
        g = cv2.imread(fn, cv2.IMREAD_GRAYSCALE) if fn else None
        if g is None and fn:  # broken download: drop it so the next card re-fetches
            os.remove(fn)
        if g is None or qd is None:
            continue
        k, d = feats(g)
        if d is None:
            continue
        good = [m for m, n in (p for p in bf.knnMatch(qd, d, k=2) if len(p) == 2) if m.distance < 0.75 * n.distance]
        score = len(good)
        if len(good) >= 8:
            src = np.float32([qk[m.queryIdx].pt for m in good])
            dst = np.float32([k[m.trainIdx].pt for m in good])
            _, mask = cv2.findHomography(src, dst, cv2.RANSAC, 6.0)
            score = int(mask.sum()) if mask is not None else 0
        out[(sid, c["n"])] = score
    return out


def apply_art(data, c, r):
    """Re-rank/confirm a resolved card by artwork when its name has several tracked prints."""
    if not c.get("_img") or not r["matches"]:
        return r
    cards = {(s["id"], x["n"]): x for s in data["sets"] for x in s["cards"]}
    cands = _cands(data, c["name"])
    best_s = max((h["_s"] for h in cands), default=0)
    # relative, not a fixed bar: a garbled read ("No. Zeroark EX") scores every N's Zoroark ~0.82
    prints = [(h["set"], cards[(h["set"], h["n"])]) for h in cands
              if h["_s"] >= best_s - 0.1 and (h["set"], h["n"]) in cards]
    if len(prints) < 2:
        return r
    sc = art_scores(c["_img"], prints)
    ranked = sorted(sc.items(), key=lambda kv: -kv[1])
    if not ranked or ranked[0][1] < 40:
        return r                                            # blurry/blank: art says nothing
    (bs, bn), best = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    top = lambda key: {"set": key[0], "n": key[1], "name": cards[key]["name"]}
    if best >= 2 * max(second, 1):                          # decisive: this artwork
        rest = [h for h in r["matches"] if (h["set"], h["n"]) != (bs, bn)]
        return {**r, "matches": [top((bs, bn))] + rest[:2], "ext": None, "sure": True, "art": best}
    tied = [k for k, v in ranked if v >= 0.85 * best]       # reprints sharing art: narrow, don't decide
    if (r["matches"][0]["set"], r["matches"][0]["n"]) not in tied:
        return {**r, "matches": [top(k) for k in tied[:3]], "sure": False, "art": best}
    return r


def apply_art_hits(data, c, r):
    """Top loaders come from any set, not just the master sets: compare the artwork with every
    English print of the name; the tracked-only art check is the fallback."""
    every = _briefs(c["name"]) if c.get("_img") else []
    briefs = [b for b in every if b.get("image")]

    def fallback():
        out = apply_art(data, c, r)
        # tcgdex has no images for recent promos (the UPC's Mega Charizard X, MEP 023), so art
        # can't find them: offer them on the "?" sheet to tap
        noimg = [b for b in every if not b.get("image")][:3]
        if noimg and not out["sure"]:
            out = {**out, "exts": [_ext(b, c.get("finish", "normal"), False) for b in noimg]}
        return out
    if not 0 < len(briefs) <= 60:   # ponytail: cap the image downloads; a 150-print Pikachu stays tracked-only
        return fallback()
    by_key = {(b["id"].rsplit("-", 1)[0], b["localId"]): b for b in briefs}
    sc = art_scores(c["_img"], [(k[0], {"n": k[1], "img": b["image"]}) for k, b in by_key.items()])
    ranked = sorted(sc.items(), key=lambda kv: -kv[1])
    if not ranked or ranked[0][1] < 40 or len(ranked) > 1 and ranked[0][1] < 2 * max(ranked[1][1], 1):
        return fallback()
    (sid, n), best = ranked[0]
    b = by_key[(sid, n)]
    if any(st["id"] == sid for st in data["sets"]):
        return {**r, "matches": [{"set": sid, "n": n, "name": b["name"]}], "ext": None, "sure": True, "art": best}
    return {**r, "matches": [], "ext": _ext(b, c.get("finish", "normal"), True), "sure": True, "art": best}


def hits_only(data):
    """Top-loader pile: everything in it is a hit, so commons/uncommons aren't candidates
    (a full-art N's Reshiram whose read lost "N's" must not land on a plain Reshiram common)."""
    low = {"common", "uncommon"}
    return {**data, "sets": [{**s, "cards": [c for c in s["cards"] if (c.get("rarity") or "").lower() not in low]}
                             for s in data["sets"]]}


def resolve_locked(data, cards, lock):
    """You told the station the pile is one set: match every card inside that set only. A card
    whose name isn't in the set gets the normal search, never sure."""
    st = next((x for x in data["sets"] if x["id"] == lock), None)
    if not st:
        return resolve(data, cards)
    only = {"sets": [st]}
    out = []
    for c in cards:
        cands = _cands(only, c["name"])
        if not cands:
            r = resolve(data, [c], ())[0]
            out.append({**r, "sure": False})
            continue
        m = match(only, c["name"], c["number"], "", (lock,), c.get("full_art"))[:3]
        best = max(h["_s"] for h in cands)
        twins = [h for h in cands if h["_s"] >= best - 0.05 and _secret(h) == _secret(m[0])]
        # inside one set the name is nearly always enough: sure if the number agrees, or the
        # name (as read, close enough) has a single print on its side of the set
        sure = _num(m[0]["n"]) == _num(c["number"]) or (best >= 0.9 and len(twins) == 1)
        out.append({"read": c, "matches": m, "ext": None, "sure": sure})
    return out


def name_vote(data, cards):
    """Which set (tracked or not) contains the most of these card names? A pile is usually one
    set, and names survive blur that numbers don't: all 10 cards of a real Pitch Black batch
    exist there (next best set: 4). Needs a clear majority, else no vote."""
    votes = collections.Counter()
    for c in cards:
        if not c.get("name"):
            continue
        sets = {h["set"] for h in match(data, c["name"], "", "")}
        sets |= {b["id"].rsplit("-", 1)[0] for b in tcgdex("cards?name=" + urllib.parse.quote(c["name"])) or []
                 if "/tcgp/" not in (b.get("image") or "")}
        votes.update(sets)
    if not votes:
        return None, votes
    top = votes.most_common(2)
    best, k = top[0]
    second = top[1][1] if len(top) > 1 else 0
    # a clear win only: a mixed pile (Pitch Black + 30th Celebration, which reprints many
    # names) narrowly voted Pitch Black and filed a 30th Tropius as Pitch Black's
    return (best if k >= max(3, len(cards) / 2) and k >= 1.5 * second else None), votes


# Scans run on the homelab GPU (Ollama over Tailscale), which the TV also uses, so
# they're a queue: POST stores the photo and returns a job id, one worker thread
# drains jobs whenever the TV isn't on a GPU app, and the page polls the job.
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://100.67.232.59:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b")  # whole photos: 20/20 on a real 20-card spread
# Station slots use finance's model at finance's context size: the 11GB GPU can't hold both
# models, and any other model or num_ctx forces a 20-27s reload (was ~40 swaps in 3h).
# On 12 real slot crops gemma4 read every name, 1.0s/card vs qwen's 1.5s.
OLLAMA_SLOT_MODEL = os.environ.get("OLLAMA_SLOT_MODEL", "gemma4:12b")
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "16384"))  # = finance's; homelab default
TV_ROUTER_URL = os.environ.get("TV_ROUTER_URL", "http://100.67.232.59:7790")
TV_GPU_APPS = {"wall", "youtube", "ambient", "news"}  # same list as finance/app/local_llm.py
SCAN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scans")
DONE_DIR = os.path.join(SCAN_DIR, "done")
JOBS = {}   # id -> {"status": queued|done|error, "why": str, "cards": [...]}
# ponytail: jobs live in memory + photos on disk; a restart re-queues the photos still on
# disk but forgets finished results (the page keeps those). One worker = one photo at a time.
jobs_lock = threading.Lock()


def tv_busy():
    try:
        with urllib.request.urlopen(f"{TV_ROUTER_URL}/healthz", timeout=3) as r:
            active = json.load(r).get("active")
    except Exception:
        return "TV router unreachable"
    return f"TV is using the GPU ({active})" if active in TV_GPU_APPS else None


def _read(img, note="", slot=False, slabs=False):
    body = {"model": OLLAMA_SLOT_MODEL if slot else OLLAMA_MODEL, "stream": False, "think": False,
            "format": slot_schema(slabs) if slot else SCAN_SCHEMA,
            "keep_alive": "30m", "options": {"temperature": 0, "num_ctx": OLLAMA_NUM_CTX},
            "messages": [{"role": "user", "content": SLOT_PROMPT + (SLAB_NOTE if slabs else "") if slot else SCAN_PROMPT + note,
                          "images": [base64.standard_b64encode(img).decode()]}]}
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        out = json.loads(json.load(r)["message"]["content"])
    if slot:
        out.setdefault("grader", ""), out.setdefault("grade", "")
        if out["grader"] not in ("PSA", "BGS", "CGC", "TAG"):  # "none", "N/A", ...
            out["grader"] = out["grade"] = ""
        return [{**out, "finish": "normal"}] if out.get("name") else []
    return out["cards"]


def read_cards(img):
    """Read a photo. A close-up or small spread reads fine whole; past 9 cards the numbers
    get too small, so re-read in overlapping tiles about 3 cards wide (sized from the first
    pass) and stitch: drop cards cut by a tile edge (a neighbour sees them whole), dedupe the
    overlaps by position, and drop reads far off the median card size (clutter "cards")."""
    cards = _read(img)
    if len(cards) <= 9:
        return cards
    im = Image.open(io.BytesIO(img)).convert("RGB")
    W, H = im.size
    sizes = sorted(max((c["box"][2] - c["box"][0]) * W, (c["box"][3] - c["box"][1]) * H) / 1000
                   for c in cards if len(c.get("box") or []) == 4)
    card = sizes[len(sizes) // 2] if sizes else min(W, H) / 4
    T, S = int(card * 3.2), int(card * 1.9)
    starts = lambda n: sorted({*range(0, max(n - T, 0) + 1, S), max(n - T, 0)})
    found = []
    for y in starts(H):
        for x in starts(W):
            tile = im.crop((x, y, min(x + T, W), min(y + T, H)))
            tw, th = tile.size
            buf = io.BytesIO()
            tile.save(buf, "JPEG", quality=90)
            for c in _read(buf.getvalue(), TILE_NOTE):
                b = c.get("box") or []
                if len(b) != 4 or (b[0] < 8 and x) or (b[1] < 8 and y) or \
                        (b[2] > 992 and x + tw < W) or (b[3] > 992 and y + th < H):
                    continue
                g = [x + b[0] * tw / 1000, y + b[1] * th / 1000, x + b[2] * tw / 1000, y + b[3] * th / 1000]
                cx, cy, w, h = (g[0] + g[2]) / 2, (g[1] + g[3]) / 2, g[2] - g[0], g[3] - g[1]
                if any(abs(cx - f[0]) < w / 2 and abs(cy - f[1]) < h / 2 for f, _ in found):
                    continue
                c["box"] = [round(g[0] / W * 1000), round(g[1] / H * 1000), round(g[2] / W * 1000), round(g[3] / H * 1000)]
                found.append(((cx, cy, max(w, h)), c))
    big = sorted(f[2] for f, _ in found)
    med = big[len(big) // 2] if big else card
    return [c for f, c in found if 0.6 < f[2] / med < 1.6]


def scan_worker():
    while True:
        with jobs_lock:
            queued = sorted(j for j, v in JOBS.items() if v["status"] in ("queued", "running"))
        if not queued:
            time.sleep(3)
            continue
        why = tv_busy()
        if why:
            with jobs_lock:
                for j in queued:
                    JOBS[j]["why"] = why
            time.sleep(60)
            continue
        jid = queued[0]
        path = next(os.path.join(SCAN_DIR, jid + ext) for ext in (".jpg", ".slots.json")
                    if os.path.exists(os.path.join(SCAN_DIR, jid + ext)))
        try:
            with open(DATA_FILE) as f:
                data = json.load(f)
            if path.endswith(".jpg"):
                with open(path, "rb") as f:
                    res = {"status": "done", "cards": resolve(data, read_cards(f.read()))}
            else:  # station batch: one crop per occupied grid slot, read as a single card
                with open(path) as f:
                    job = json.load(f)
                slots, slabs, mixed = job["slots"], bool(job.get("slabs")), bool(job.get("mixed"))
                if job.get("hits"):
                    data = hits_only(data)
                lock = job.get("lock") or ""
                base = (lambda rs: resolve_locked(data, rs, lock)) if lock else \
                       (lambda rs: resolve(data, rs, () if mixed else None, mixed))
                strip = lambda r: {**r, "read": {k: v for k, v in r["read"].items() if k != "_img"}}
                art = apply_art_hits if mixed else apply_art   # singles can be from any set
                res_of = lambda rs: [strip(art(data, c, r)) for c, r in zip(rs, base(rs))]
                reads, empty = [], []

                def one(sl):
                    raw = base64.b64decode(sl["img"])
                    got = _read(raw, slot=True, slabs=slabs)
                    if got:
                        got[0]["_img"] = raw                 # for the artwork check; not saved
                    with jobs_lock:
                        (reads if got else empty).append((sl["slot"], got[0] if got else None))
                        mine, gone = list(reads), [i for i, _ in empty]
                    # publish as each lands so the station lights slots up live. resolve() can hit
                    # tcgdex, so never under jobs_lock: status polls would hang behind it
                    part = [{"slot": i, **r} for (i, _), r in zip(mine, res_of([c for _, c in mine]))]
                    with jobs_lock:
                        if len(part) >= len(JOBS[jid].get("slots") or []):
                            JOBS[jid].update(status="running", slots=part, empty=gone)
                with ThreadPoolExecutor(SLOT_PARALLEL) as ex:
                    list(ex.map(one, slots))
                res = {"status": "done", "empty": [i for i, _ in empty],
                       "slots": [{"slot": i, **r} for (i, _), r in zip(reads, res_of([c for _, c in reads]))]}
        except Exception as e:  # Ollama down/garbled: keep the job, retry in a minute
            with jobs_lock:
                JOBS[jid]["why"] = f"homelab model unavailable ({type(e).__name__}), retrying"
            time.sleep(60)
            continue
        with jobs_lock:
            JOBS[jid] = res
        # keep the last ~200 jobs + what was read, for checking misreads
        os.replace(path, os.path.join(DONE_DIR, os.path.basename(path)))
        with open(os.path.join(DONE_DIR, jid + ".json"), "w") as f:
            json.dump(res.get("cards") or res.get("slots"), f)
        for old in sorted(os.listdir(DONE_DIR))[:-400]:
            os.remove(os.path.join(DONE_DIR, old))


@app.post("/api/scan")
def scan():
    """Queue a photo of one or many cards (image body), or a station batch: JSON
    {"slots": [{"slot": 0, "img": "<base64 jpeg>"}, ...]}. Editors only."""
    if not authed():
        return jsonify(error="unauthorized"), 401
    body = request.get_data()
    jid = f"{time.time():.6f}-{uuid.uuid4().hex[:6]}"  # sortable = FIFO
    if (request.content_type or "").startswith("application/json"):
        slots = (request.get_json(silent=True) or {}).get("slots")
        if not isinstance(slots, list) or not 0 < len(slots) <= 12 or len(body) > 16_000_000 or \
                not all(isinstance(x, dict) and isinstance(x.get("slot"), int) and isinstance(x.get("img"), str) for x in slots):
            return jsonify(error="need {slots: [{slot, img}]} with 1-12 slots"), 400
        with open(os.path.join(SCAN_DIR, jid + ".slots.json"), "w") as f:
            js = request.get_json(silent=True) or {}
            json.dump({"slots": slots, "slabs": bool(js.get("slabs")), "mixed": bool(js.get("mixed")),
                       "hits": bool(js.get("hits")), "lock": str(js.get("lock") or "")[:20],
                       "finish": str(js.get("finish") or "")[:10]}, f)   # kept for audits (normal vs reverse batch)
    elif not body or not (request.content_type or "").startswith("image/") or len(body) > 12_000_000:
        return jsonify(error="send one image ≤12MB as the request body"), 400
    else:
        with open(os.path.join(SCAN_DIR, jid + ".jpg"), "wb") as f:
            f.write(body)
    with jobs_lock:
        JOBS[jid] = {"status": "queued", "why": ""}
    return jsonify(id=jid)


@app.get("/api/scan/<jid>")
def scan_status(jid):
    with jobs_lock:
        job = JOBS.get(jid)
        ahead = sum(1 for j, v in JOBS.items() if v["status"] == "queued" and j < jid)
    if job is None:  # finished before a restart: the result is still on disk
        done = os.path.join(DONE_DIR, os.path.basename(jid) + ".json")
        if not os.path.exists(done):
            return jsonify(error="unknown job"), 404
        with open(done) as f:
            out = json.load(f)
        slots = os.path.exists(os.path.join(DONE_DIR, os.path.basename(jid) + ".slots.json"))
        return jsonify(status="done", ahead=0, **({"slots": out} if slots else {"cards": out}))
    return jsonify(**job, ahead=ahead)


# While the station is open it claims the homelab GPU, like the TV does: other projects'
# LLM queues (finance) check GET /api/gpu-claim and wait. The station renews every 30s;
# a claim lapses 90s after the last renewal, so a closed phone never holds the GPU.
GPU_CLAIM = {"until": 0.0}
CLAIM_TTL = 90


@app.get("/api/gpu-claim")
def gpu_claim():
    left = GPU_CLAIM["until"] - time.time()
    return jsonify(claimed=left > 0, by="pokemon-station" if left > 0 else None, expires_in=max(round(left), 0))


@app.post("/api/gpu-claim")
def claim_gpu():
    if not authed():
        return jsonify(error="unauthorized"), 401
    GPU_CLAIM["until"] = time.time() + CLAIM_TTL
    return gpu_claim()


@app.delete("/api/gpu-claim")
def release_gpu():
    if not authed():
        return jsonify(error="unauthorized"), 401
    GPU_CLAIM["until"] = 0.0
    return gpu_claim()


@app.post("/api/warm")
def warm():
    """The station calls this when it opens: load the slot model in the background so the
    first batch doesn't pay the 20-27s model load."""
    if not authed():
        return jsonify(error="unauthorized"), 401
    if tv_busy():
        return jsonify(ok=False)
    body = {"model": OLLAMA_SLOT_MODEL, "keep_alive": "30m", "options": {"num_ctx": OLLAMA_NUM_CTX}}
    req = urllib.request.Request(f"{OLLAMA_URL}/api/generate", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    threading.Thread(target=lambda: urllib.request.urlopen(req, timeout=120).close(), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/scan/<jid>/photo")
def scan_photo(jid):
    # the page draws its pile circles over this; ids are unguessable and it's only cards
    return send_from_directory(DONE_DIR, jid + ".jpg")


os.makedirs(DONE_DIR, exist_ok=True)
for fn in os.listdir(SCAN_DIR):  # re-queue jobs left over from before a restart
    if fn.endswith((".jpg", ".slots.json")):
        JOBS[fn.split(".jpg")[0].split(".slots.json")[0]] = {"status": "queued", "why": ""}
threading.Thread(target=scan_worker, daemon=True).start()


def _warm():  # set totals drive matching; fetch them once at startup, not mid-batch
    with open(DATA_FILE) as f:
        for st in json.load(f)["sets"]:
            set_total(st["id"])
threading.Thread(target=_warm, daemon=True).start()


@app.put("/api/state")
def put_state():
    if not authed():
        return jsonify(error="unauthorized"), 401
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("owned"), dict) \
            or not isinstance(body.get("packs"), dict):
        return jsonify(error="bad body — need {owned:{}, packs:{}}"), 400
    with state_lock:
        st = load()
        if body.get("merge"):  # current pages send only the cards they changed
            st["owned"].update(body["owned"])
        else:  # ponytail: legacy full overwrite for pages loaded before merge saves
            st["owned"] = body["owned"]
        save({**st, "packs": body["packs"]})
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 7784)), threaded=True)
