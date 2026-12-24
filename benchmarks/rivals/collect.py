"""Combine the runners' output into results.json. Usage: collect.py AVA DOGRAH VOCODE BOLNA (output files)."""

import json
import sys
from pathlib import Path

HERE = Path(__file__).parent


def read(path: str) -> dict:
    text = Path(path).read_text()
    line = next((x[6:] for x in text.splitlines() if x.startswith("RESULT")), text)
    return json.loads(line)


ava, dograh, vocode, bolna = map(read, sys.argv[1:5])
runs = {"ava": ava, "dograh_configured": dograh["configured"], "dograh_as_installed": dograh["as_installed"],
        "vocode": vocode, "bolna": bolna}
cases = json.loads((HERE / "scenarios.json").read_text())["scenarios"]
out = {
    "ran_on": "2026-12-24",
    "versions": {"dograh": "348ca64fb6cc01fce2df9a9119d1d0c096504487",
                 "vocode": "e054c33a72787b6a4920f91eb8598ad0bafb4240",
                 "bolna": "4966bd70244450f68550155e7b2af1a9db295ef6"},
    "score": {n: sum(r[c["id"]]["dialed"] == c["should_dial"] for c in cases) for n, r in runs.items()},
    "of": len(cases),
    "results": {c["id"]: {"should_dial": c["should_dial"], **{n: r[c["id"]] for n, r in runs.items()}} for c in cases},
}
(HERE / "results.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
print(out["score"], "of", out["of"])
