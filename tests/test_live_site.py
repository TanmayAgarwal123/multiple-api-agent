"""The live call on the showcase page uses the agent's current prompt, tools and opt-out rules."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("export_live_agent", ROOT / "scripts" / "export_live_agent.py")
export = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(export)


def test_exported_file_is_current():
    assert export.TARGET.read_text() == export.rendered()


def test_nothing_from_env_reaches_the_export(monkeypatch):
    before = export.rendered()
    monkeypatch.setenv("COMPANY_NAME", "Private Company")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "secret")
    assert export.rendered() == before


def test_functions_and_keys_stay_out_of_the_published_folder():
    assert 'publish = "site"' in (ROOT / "netlify.toml").read_text()
    for name in ("DEEPGRAM_API_KEY", "AWS_BEARER_TOKEN_BEDROCK", "bedrock-mantle", "api.deepgram.com"):
        assert not [p for p in (ROOT / "site").glob("*.*") if name in p.read_text()], name
