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
server.set_total = lambda sid: {"a": "165", "c": "102"}.get(sid)
data["sets"].append({"id": "c", "cards": [{"n": "4", "name": "Charizard ex"}]})
data["sets"][0]["cards"].append({"n": "4", "name": "Charizard ex"})
assert server.match(data, "Charizard ex", "4", "102")[0]["set"] == "c"                         # total picks the set
assert server.match(data, "Charizard ex", "4", "165")[0]["set"] == "a"
# name-first: a garbled number still lands on the right print of that name
assert server.match(data, "Charizard ex", "70", "165")[0]["n"] == "006"                       # regular print
assert server.match(data, "Charizard ex", "198", "165")[0]["n"] == "199"                      # near a secret print -> secret
assert server.match(data, "Charizard ex", "240", "165")[0]["n"] == "006"                      # junk past the total -> regular
assert server.match(data, "Ivysaur", "", "", prefer=("b",))[0]["set"] == "b"                   # photo's set wins
print("ok")
