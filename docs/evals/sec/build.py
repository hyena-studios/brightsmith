"""Build index.html from template.html and the CSVs in data/.

Run: python3 build.py
"""
import csv
import json
from pathlib import Path

ROOT = Path(__file__).parent
NAMES = ["followup", "accuracy", "other", "categories", "companies", "hypotheses", "rerun"]

data = {}
for name in NAMES:
    with open(ROOT / "data" / f"{name}.csv", newline="") as f:
        data[name] = list(csv.DictReader(f))

template = (ROOT / "template.html").read_text()
marker = "/*DATA*/null"
assert template.count(marker) == 1, "template must contain the data marker once"
payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
(ROOT / "index.html").write_text(template.replace(marker, payload))
print("wrote index.html")
