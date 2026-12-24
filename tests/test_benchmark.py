"""The published comparison must match what Ava does today, and the page must match the results."""

import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
RIVALS = ROOT / "benchmarks" / "rivals"
RESULTS = json.loads((RIVALS / "results.json").read_text())
COLUMNS = ("ava", "dograh_configured", "dograh_as_installed", "vocode", "bolna")


def test_ava_still_gives_the_published_answers():
    spec = importlib.util.spec_from_file_location("run_ava", RIVALS / "run_ava.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    now = {name: r["dialed"] for name, r in module.main().items()}
    assert now == {name: r["ava"]["dialed"] for name, r in RESULTS["results"].items()}


def test_scores_add_up():
    for name in COLUMNS:
        right = sum(r[name]["dialed"] == r["should_dial"] for r in RESULTS["results"].values())
        assert right == RESULTS["score"][name]


def test_the_page_shows_the_results():
    page = (ROOT / "site" / "index.html").read_text()
    cells = re.findall(r'data-case="(\w+)" data-who="(\w+)" class="(ok|no)">(Dials|Refuses)<', page)
    assert len(cells) == 3 * RESULTS["of"]
    for case, who, verdict, text in cells:
        row = RESULTS["results"][case]
        assert (text == "Dials") == row[who]["dialed"]
        assert (verdict == "ok") == (row[who]["dialed"] == row["should_dial"])
