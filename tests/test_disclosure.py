"""When the fixed opening counts as spoken. The pipeline side is in test_pipeline_wiring.py."""

import pytest

from leadagent.agent.disclosure import Disclosure, DisclosureState, opening_text, was_delivered
from leadagent.agent.prompt import build_system_prompt


@pytest.fixture
def run(settings, lead):
    """A Disclosure whose speech and results are logged."""
    spoken, results = [], []

    async def speak(text):
        spoken.append(text)

    async def on_result(delivered, attempt):
        results.append((delivered, attempt))

    disclosure = Disclosure(opening_text(settings, lead), speak, on_result)
    disclosure.spoken, disclosure.results = spoken, results
    return disclosure


def test_opening_says_everything_it_must(settings, lead):
    text = opening_text(settings, lead)
    for part in (settings.company_name, "AI", "artificial voice", "recorded", "opt out", "stop calling", "press 9"):
        assert part in text


def test_prompt_never_quotes_savings_over_years(session):
    prompt = build_system_prompt(session)
    assert "25-year" not in prompt and "25 year" not in prompt


@pytest.mark.parametrize("change, delivered", [
    (lambda t: t, True),
    (lambda t: t.upper().replace(",", ""), True),
    (lambda t: t[: t.index("To opt out")], False),
    (lambda t: t.replace("This call is recorded. ", ""), False),
    (lambda t: "", False),
])
def test_was_delivered(settings, lead, change, delivered):
    text = opening_text(settings, lead)
    assert was_delivered(change(text), text) is delivered


async def test_whole_opening_is_delivered_once(run):
    await run.start()
    assert not run.done
    await run.agent_stopped(run.text, False)
    await run.agent_stopped("Do you own the home?", False)
    assert run.done and run.results == [(True, 1)] and len(run.spoken) == 1


async def test_interruption_repeats_once_then_gives_up(run):
    await run.start()
    await run.lead_started()
    await run.agent_stopped("Hi Maria, this is", True)
    assert not run.done and len(run.spoken) == 1
    await run.lead_stopped()
    assert len(run.spoken) == 2
    await run.lead_started()
    await run.lead_stopped()
    assert run.state is DisclosureState.ABANDONED and run.done
    assert run.results == [(False, 1), (False, 2)] and len(run.spoken) == 2


async def test_partial_speech_without_an_interruption_is_not_delivery(run):
    await run.start()
    await run.agent_stopped("Hi Maria", False)
    assert run.results == [(False, 1)] and len(run.spoken) == 2
