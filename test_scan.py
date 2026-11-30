"""python3 test_scan.py: scan matching picks the right card (needs flask; run on the VPS venv)."""
import os
os.environ.setdefault("EDIT_TOKEN", "x")
from server import match

data = {"sets": [
    {"id": "a", "cards": [{"n": "006", "name": "Charizard ex"}, {"n": "199", "name": "Charizard ex"}]},
    {"id": "b", "cards": [{"n": "199", "name": "Pikachu"}, {"n": "006", "name": "Ivysaur"}]}]}
assert match(data, "Charizard ex", "6") == [{"set": "a", "n": "006", "name": "Charizard ex"}]  # zero-pad
assert [m["set"] for m in match(data, "Pikachu", "199")] == ["b"]                              # name tiebreak
assert len(match(data, "Misread", "199")) == 2                                                 # no name hit -> all
assert match(data, "Charizardex", "199/165")[0]["set"] == "a"                                  # OCR slop
assert match(data, "Anything", "") == []
print("ok")
