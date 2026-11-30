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
import base64, difflib, functools, json, os, re, tempfile, threading, time, urllib.parse, urllib.request, uuid
from build import fetch, price_for
from flask import Flask, request, jsonify, send_from_directory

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
                   "required": ["name", "number", "total", "finish", "grader", "grade", "box"],
                   "properties": {"name": {"type": "string"}, "number": {"type": "string"},
                                  "total": {"type": "string"},
                                  "finish": {"type": "string",
                                             "enum": ["normal", "reverse", "poke", "master"]},
                                  "grader": {"type": "string",
                                             "enum": ["", "PSA", "BGS", "CGC", "TAG", "other"]},
                                  "grade": {"type": "string"},
                                  "box": {"type": "array", "items": {"type": "integer"},
                                          "minItems": 4, "maxItems": 4}}}}}}
SCAN_PROMPT = ("Every Pokémon TCG card visible in this photo (one card, a table spread, a binder "
               "page, or graded slabs), in reading order. For each: the name exactly as printed "
               "(e.g. \"Charizard ex\"); the collector number at the bottom split at the slash, "
               "number=\"199\" and total=\"165\" from \"199/165\" (total empty if there is no slash); "
               "the finish: \"reverse\" if the holo shine is on the card body rather than the art, "
               "\"poke\" or \"master\" if that reverse foil has a Poké Ball or Master Ball pattern, "
               "else \"normal\". If the card is sealed in a graded slab, grader is the company on "
               "the label (PSA, BGS, CGC, TAG, or other) and grade is the grade on the label "
               "(e.g. \"10\", \"9.5\"); otherwise both empty. box is the card's (or slab's) "
               "bounding box as [x1, y1, x2, y2] in 0-1000 coordinates relative to the image "
               "width and height. Skip cards you can't read.")


def _norm(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _num(x):
    m = re.match(r"\D*0*(\d+)", x or "")
    return m[1] if m else None


@functools.lru_cache(maxsize=2048)
def tcgdex(path):
    try:
        return fetch("https://api.tcgdex.net/v2/en/" + path)
    except RuntimeError:
        return None


def set_total(setid):
    return _num(str(((tcgdex("sets/" + setid) or {}).get("cardCount") or {}).get("official", "")))


def match(data, name, number, total=""):
    """Tracked-set cards with this collector number, best first: name similarity, then
    whether the printed set total agrees. Tolerates OCR slop: "181/167" -> 181,
    "Greedentex" ~ "Greedent ex". Empty when nothing tracked has this name+number."""
    num, tot = _num(number), _num(total)
    if not num:
        return []
    want = _norm(name)
    score = lambda nm: difflib.SequenceMatcher(None, want, _norm(nm)).ratio()
    hits = [{"set": s["id"], "n": c["n"], "name": c["name"], "_s": score(c["name"])}
            for s in data["sets"] for c in s["cards"] if c["n"].lstrip("0") == num]
    hits = [h for h in hits if h["_s"] >= 0.8]
    if tot and len(hits) > 1:
        hits.sort(key=lambda h: set_total(h["set"]) != tot)
    hits.sort(key=lambda h: -h["_s"])  # stable: total breaks name ties
    return [{k: v for k, v in h.items() if k != "_s"} for h in hits]


def lookup(name, number, total, finish):
    """Any English card on tcgdex (sets we don't track: vintage, slabs, promos)."""
    num, tot = _num(number), _num(total)
    briefs = [b for b in tcgdex("cards?name=" + urllib.parse.quote(name)) or []
              if _num(b.get("localId")) == num and "/tcgp/" not in (b.get("image") or "")]
    if not briefs:
        return None
    setid = lambda b: b["id"].rsplit("-", 1)[0]
    if tot:  # reprints share name+number; the printed total picks the set
        briefs.sort(key=lambda b: set_total(setid(b)) != tot)
    d = tcgdex("cards/" + briefs[0]["id"]) or {}
    return {"id": briefs[0]["id"], "name": d.get("name", name), "n": briefs[0]["localId"],
            "set_name": (d.get("set") or {}).get("name", setid(briefs[0])),
            "rarity": d.get("rarity", ""), "img": briefs[0].get("image"),
            "price": price_for("reverse" if finish != "normal" else "normal", d.get("pricing")),
            "alts": len(briefs)}


def resolve(data, c):
    m = match(data, c["name"], c["number"], c.get("total", ""))
    return {"read": c, "matches": m,
            "ext": None if m else lookup(c["name"], c["number"], c.get("total", ""), c["finish"])}


# Scans run on the homelab GPU (Ollama over Tailscale), which the TV also uses, so
# they're a queue: POST stores the photo and returns a job id, one worker thread
# drains jobs whenever the TV isn't on a GPU app, and the page polls the job.
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://100.67.232.59:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b")  # 40/40 singles, 35/36 in 3x3 spreads (bench 2026-11-29)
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


def read_cards(img):
    body = {"model": OLLAMA_MODEL, "stream": False, "think": False, "format": SCAN_SCHEMA,
            "keep_alive": "5m", "options": {"temperature": 0, "num_ctx": 8192},
            "messages": [{"role": "user", "content": SCAN_PROMPT,
                          "images": [base64.standard_b64encode(img).decode()]}]}
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(json.load(r)["message"]["content"])["cards"]


def scan_worker():
    while True:
        with jobs_lock:
            queued = sorted(j for j, v in JOBS.items() if v["status"] == "queued")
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
        jid, path = queued[0], os.path.join(SCAN_DIR, queued[0] + ".jpg")
        try:
            with open(path, "rb") as f:
                got = read_cards(f.read())
            with open(DATA_FILE) as f:
                data = json.load(f)
            res = {"status": "done", "cards": [resolve(data, c) for c in got]}
        except Exception as e:  # Ollama down/garbled: keep the photo, retry in a minute
            with jobs_lock:
                JOBS[jid]["why"] = f"homelab model unavailable ({type(e).__name__}), retrying"
            time.sleep(60)
            continue
        with jobs_lock:
            JOBS[jid] = res
        # keep the last 200 photos + what was read, for checking misreads (~1MB each)
        os.replace(path, os.path.join(DONE_DIR, jid + ".jpg"))
        with open(os.path.join(DONE_DIR, jid + ".json"), "w") as f:
            json.dump(res["cards"], f)
        for old in sorted(os.listdir(DONE_DIR))[:-400]:
            os.remove(os.path.join(DONE_DIR, old))


@app.post("/api/scan")
def scan():
    """Queue a photo of one or many cards. Editors only."""
    if request.headers.get("Authorization", "") != f"Bearer {EDIT_TOKEN}":
        return jsonify(error="unauthorized"), 401
    img = request.get_data()
    if not img or not (request.content_type or "").startswith("image/") or len(img) > 8_000_000:
        return jsonify(error="send one image ≤8MB as the request body"), 400
    jid = f"{time.time():.6f}-{uuid.uuid4().hex[:6]}"  # sortable = FIFO
    with open(os.path.join(SCAN_DIR, jid + ".jpg"), "wb") as f:
        f.write(img)
    with jobs_lock:
        JOBS[jid] = {"status": "queued", "why": ""}
    return jsonify(id=jid)


@app.get("/api/scan/<jid>")
def scan_status(jid):
    with jobs_lock:
        job = JOBS.get(jid)
        ahead = sum(1 for j, v in JOBS.items() if v["status"] == "queued" and j < jid)
    if job is None:
        return jsonify(error="unknown job"), 404
    return jsonify(**job, ahead=ahead)


@app.get("/api/scan/<jid>/photo")
def scan_photo(jid):
    # the page draws its pile circles over this; ids are unguessable and it's only cards
    return send_from_directory(DONE_DIR, jid + ".jpg")


os.makedirs(DONE_DIR, exist_ok=True)
for fn in os.listdir(SCAN_DIR):  # re-queue photos left over from before a restart
    if fn.endswith(".jpg"):
        JOBS[fn[:-4]] = {"status": "queued", "why": ""}
threading.Thread(target=scan_worker, daemon=True).start()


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
