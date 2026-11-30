"""python3 test_scan.py: scan matching picks the right card (needs flask; run on the VPS venv)."""
import os
os.environ.setdefault("EDIT_TOKEN", "x")
from server import match

data = {"sets": [
    {"id": "a", "cards": [{"n": "006", "name": "Charizard ex"}, {"n": "199", "name": "Charizard ex"}]},
    {"id": "b", "cards": [{"n": "199", "name": "Pikachu"}, {"n": "006", "name": "Ivysaur"}]}]}
assert match(data, "Charizard ex", "6") == [{"set": "a", "n": "006", "name": "Charizard ex"}]  # zero-pad
assert [m["set"] for m in match(data, "Pikachu", "199")] == ["b"]                              # name tiebreak
assert match(data, "Misread", "199") == []                                                     # no name hit -> look up elsewhere
assert match(data, "Charizardex", "199/165")[0]["set"] == "a"                                  # OCR slop
assert match(data, "Anything", "") == []
import server
server.set_total = lambda sid: {"a": "165", "b": "217", "c": "102"}.get(sid)
data["sets"].append({"id": "c", "cards": [{"n": "4", "name": "Charizard ex"}]})
data["sets"][0]["cards"].append({"n": "4", "name": "Charizard ex"})
assert server.match(data, "Charizard ex", "4", "102")[0]["set"] == "c"                         # total picks the set
assert server.match(data, "Charizard ex", "4", "165")[0]["set"] == "a"
# name-first: a garbled number still lands on the right print of that name
assert server.match(data, "Charizard ex", "70", "165")[0]["n"] == "006"                       # regular print
assert server.match(data, "Charizard ex", "198", "165")[0]["n"] == "199"                      # near a secret print -> secret
assert server.match(data, "Charizard ex", "240", "165")[0]["n"] == "006"                      # junk past the total -> regular
assert server.match(data, "Ivysaur", "", "", prefer=("b",))[0]["set"] == "b"                   # photo's set wins
assert server.match(data, "Charizard ex", "0736", "165", full_art=True)[0]["n"] == "199"       # full art -> the IR print
assert server.match(data, "Charizard ex", "247", "165", full_art=False)[0]["n"] == "006"       # window art -> regular
# worth: each card counts once — portfolio cards owned in a set add nothing, a slab of an
# owned set card adds graded minus raw, untracked extras add their price
wd = {"sets": [{"id": "a", "name": "A", "cards": [{"n": "1", "owned": {}, "variants": ["normal"], "prices": {"normal": 10}}]}],
      "portfolio": [{"id": "a", "n": "1", "name": "x", "price": 10}, {"id": "zz", "n": "9", "name": "y", "price": 5}]}
st = {"owned": {"a|1|normal": True}, "packs": {}, "extras": [
    {"name": "slab", "set": "a", "n": "1", "v": "normal", "grade": "PSA 10", "price": 50},
    {"name": "vintage", "card": "base1-10", "v": "normal", "grade": "", "price": 30}]}
assert server.worth(wd, st)["total_usd"] == 10 + 0 + 5 + 40 + 30
data["sets"][1]["cards"].append({"n": "032", "name": "N's Darumaka"})
data["sets"][2]["cards"].append({"n": "34", "name": "Darumaka"})
assert server.match(data, "Darumaka", "032", "217")[0]["name"] == "N's Darumaka"            # number+total beat a dropped prefix
r = server.resolve(data, [{"name": "Darumaka", "number": "999", "total": "217", "finish": "normal"}])[0]
assert r["matches"][0]["name"] == "N's Darumaka" and not r["sure"]                         # total keeps it in-set, still ask
r = server.resolve(data, [{"name": "Darumaka", "number": "34", "total": "102", "finish": "normal"}])[0]
assert r["matches"][0]["set"] == "c" and r["sure"]                                          # plain Darumaka when the total says so
# a name in two sets with no number is not sure; an owner prefix that got dropped still matches
data["sets"][0]["cards"].append({"n": "70", "name": "Weepinbell"})
data["sets"][1]["cards"].append({"n": "5", "name": "Erika's Weepinbell"})
r = server.resolve(data, [{"name": "Weepinbell", "number": "", "total": "217", "finish": "normal"}])[0]
assert r["matches"][0]["name"] == "Erika's Weepinbell"                                      # total 217 = set b
r = server.resolve(data, [{"name": "Ivysaur", "number": "", "total": "", "finish": "normal"}])[0]
assert r["sure"]                                                                             # unique name anywhere
data["sets"][2]["cards"].append({"n": "9", "name": "Ivysaur"})
r = server.resolve(data, [{"name": "Ivysaur", "number": "", "total": "", "finish": "normal"}])[0]
assert not r["sure"]                                                                         # now in two sets -> ask
data["sets"][2]["cards"].append({"n": "84", "name": "Voltaic Lightning Energy"})
assert server.match(data, "Voltaic ⚡ Energy", "", "")[0]["name"] == "Voltaic Lightning Energy"   # symbol in the name
assert server.match(data, "Voltaic Energy", "", "")[0]["name"] == "Voltaic Lightning Energy"     # dropped word
assert server.match(data, "Pikachu", "", "") and not server.match(data, "Raichu", "", "")         # no false widening
data["sets"][0]["cards"].append({"n": "17", "name": "Lampent"}); data["sets"][1]["cards"].append({"n": "37", "name": "Lampent"})
assert server.match(data, "Lampent", "017", "", prefer=("b",))[0]["set"] == "b"                # voted set beats a stray number
assert server.match(data, "Lampent", "017", "")[0]["set"] == "a"                                 # no vote: the number decides
# merge saves: a page's PUT only touches the cards it changed
import tempfile, json as _j
server.STATE_FILE = tempfile.mktemp()
server.save({"owned": {"x|1|normal": True, "y|2|normal": True}, "packs": {}, "extras": []})
c = server.app.test_client() if hasattr(server.app, "test_client") else None
if c:
    c.put("/api/state", json={"owned": {"y|2|normal": False}, "packs": {}, "merge": True},
          headers={"Authorization": "Bearer " + os.environ["EDIT_TOKEN"]})
    assert _j.load(open(server.STATE_FILE))["owned"] == {"x|1|normal": True, "y|2|normal": False}
data["sets"].append({"id": "gg", "cards": [{"n": "GG39", "name": "Lumineon V"}]})
assert server.match(data, "Lumineon V", "GG39", "GG70")[0]["n"] == "GG39"                    # prefixed numbers
# no OpenCV / no image: art leaves the result alone
r0 = {"read": {"name": "x"}, "matches": [{"set": "a", "n": "1", "name": "x"}], "ext": None, "sure": False}
assert server.apply_art(data, {"name": "x"}, r0) is r0
print("ok")

# tcgdex needs the exact spelling; a squashed tag-team name still finds its print
r = server.lookup("Blastoise&Piplup GX", "38", "236", "normal")
assert r and r["id"] == "sm12-38" and r["sure"], r
print("ok tag-team lookup")

# owner prefix missed on a full art: N's Reshiram SIR, not a plain Reshiram common
server.set_total = lambda sid: {"x": "159", "y": "217"}.get(sid)
data = {"sets": [{"id": "x", "cards": [{"n": "116", "name": "N's Reshiram"}, {"n": "167", "name": "N's Reshiram"}]},
                 {"id": "y", "cards": [{"n": "022", "name": "Reshiram"}, {"n": "154", "name": "N's Reshiram"}]}]}
m = server.match(data, "Reshiram", "100", "199", (), True)
assert m and (m[0]["set"], m[0]["n"]) == ("x", "167"), m[:3]
print("ok N's full art")

# top loaders: commons/uncommons drop out of the candidates
h = server.hits_only({"sets": [{"id": "x", "cards": [{"n": "022", "name": "Reshiram", "rarity": "Common"},
                                                       {"n": "167", "name": "N's Reshiram", "rarity": "Special illustration rare"}]}]})
assert [c["n"] for c in h["sets"][0]["cards"]] == ["167"]
print("ok hits only")

# growth excludes new cards: day 2 adds a $50 card and the held card goes 10 -> 11
rows = server.series([{"date": "d1", "total_usd": 10, "items": {"a": 10}},
                      {"date": "d2", "total_usd": 61, "items": {"a": 11, "b": 50}}])
assert rows[1]["added_usd"] == 50 and rows[1]["market_change_usd"] == 1 and rows[1]["cum_return_pct"] == 10, rows
print("ok growth series")

