#!/usr/bin/env python3
"""Tiny state API for the Pokémon tracker so stats are shared (everyone sees the
same collection) but only someone who knows the edit password can write.

GET  /api/state            -> {"owned": {...}, "packs": {...}}   (public)
PUT  /api/state            -> write state; requires  Authorization: Bearer <EDIT_TOKEN>

EDIT_TOKEN is the shared edit password (e.g. "pokemon") — any computer that types
it in the browser gets write access. Not adversarial; just keeps viewers read-only.

State is a single JSON file (STATE_FILE). Single user, low traffic — Flask's
built-in server behind Caddy is plenty. Guardian restarts it if it dies.
"""
import base64, json, os, tempfile
from flask import Flask, request, jsonify

STATE_FILE = os.environ.get("STATE_FILE", os.path.join(os.path.dirname(__file__), "state.json"))
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")
EDIT_TOKEN = os.environ["EDIT_TOKEN"]          # required — no default, fail loud
DEFAULT = {"owned": {}, "packs": {}}

app = Flask(__name__)


def load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(DEFAULT)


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


@app.get("/api/value")
def get_value():
    """Collection worth, same math as the page's "Collection worth" (owned set cards +
    chase portfolio). finance reads total_usd daily."""
    with open(DATA_FILE) as f:
        data = json.load(f)
    overrides = load()["owned"]
    sets, gown = [], 0.0
    for s in data["sets"]:
        own = need = 0.0
        for c in s["cards"]:
            for v in c["variants"]:
                p = c["prices"].get(v) or 0
                if overrides.get(f"{s['id']}|{c['n']}|{v}", c["owned"].get(v, False)):
                    own += p
                else:
                    need += p
        sets.append({"name": s["name"], "owned_value": round(own, 2), "cost_to_finish": round(need, 2)})
        gown += own
    pf = [{"name": c["name"], "grade": c.get("rarity"), "price_usd": c.get("price") or 0}
          for c in data.get("portfolio", [])]
    pf_total = sum(c["price_usd"] for c in pf)
    return jsonify(as_of=data.get("prices_as_of"), total_usd=round(gown + pf_total, 2),
                   sets=sets, portfolio=pf, portfolio_total_usd=round(pf_total, 2))


SCAN_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["cards"],
               "properties": {"cards": {"type": "array", "items": {
                   "type": "object", "additionalProperties": False,
                   "required": ["name", "number", "finish"],
                   "properties": {"name": {"type": "string"}, "number": {"type": "string"},
                                  "finish": {"type": "string",
                                             "enum": ["normal", "reverse", "poke", "master"]}}}}}}
SCAN_PROMPT = ("Every Pokémon TCG card visible in this photo (could be one card, a table spread, "
               "or a binder page), in reading order. For each: the name exactly as printed "
               "(e.g. \"Charizard ex\"), the collector number before the slash at the bottom "
               "(\"199\" from \"199/165\"), and the finish: \"reverse\" if the holo shine is on "
               "the card body rather than the art, \"poke\" or \"master\" if that reverse foil "
               "has a Poké Ball or Master Ball pattern, else \"normal\". Skip cards you can't read.")


def match(data, name, number):
    num = number.lstrip("0")
    hits = [{"set": s["id"], "n": c["n"], "name": c["name"]}
            for s in data["sets"] for c in s["cards"] if num and c["n"].lstrip("0") == num]
    # ponytail: number-first, name breaks ties across sets; read the set symbol if this proves ambiguous
    return [h for h in hits if h["name"].lower() == name.lower()] or hits


@app.post("/api/scan")
def scan():
    """Photo of one or many cards -> Claude reads each name/number/finish -> matching
    cards in data.json. Editors only (each call costs API money)."""
    if request.headers.get("Authorization", "") != f"Bearer {EDIT_TOKEN}":
        return jsonify(error="unauthorized"), 401
    img = request.get_data()
    mtype = request.content_type or "image/jpeg"
    if not img or not mtype.startswith("image/") or len(img) > 5_000_000:
        return jsonify(error="send one image ≤5MB as the request body"), 400
    import anthropic  # lazy: the rest of the app doesn't need it
    resp = anthropic.Anthropic().beta.messages.create(
        model="claude-opus-5-5", max_tokens=8000,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCAN_SCHEMA}},
        betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": mtype,
                                         "data": base64.standard_b64encode(img).decode()}},
            {"type": "text", "text": SCAN_PROMPT}]}])
    if resp.stop_reason != "end_turn":
        return jsonify(error=f"couldn't read cards ({resp.stop_reason})"), 502
    got = json.loads(next(b.text for b in resp.content if b.type == "text"))["cards"]
    with open(DATA_FILE) as f:
        data = json.load(f)
    return jsonify(cards=[{"read": c, "matches": match(data, c["name"], c["number"])} for c in got])


@app.put("/api/state")
def put_state():
    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {EDIT_TOKEN}":
        return jsonify(error="unauthorized"), 401
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("owned"), dict) \
            or not isinstance(body.get("packs"), dict):
        return jsonify(error="bad body — need {owned:{}, packs:{}}"), 400
    save({"owned": body["owned"], "packs": body["packs"]})
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 7784)), threaded=True)
