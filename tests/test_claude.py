"""Claude through Amazon Bedrock: the right address, key and model names, everywhere Claude is used."""

import json
from functools import partial

import anthropic
import httpx2
import pytest
import respx
from pydantic import ValidationError

from leadagent import claude, costs, keys
from leadagent.config import Settings
from leadagent.summarize import summarize

KEY = "bedrock-secret-key"
MESSAGES = "https://bedrock-mantle.us-west-2.api.aws/anthropic/v1/messages"


@pytest.fixture
def bedrock(settings, monkeypatch):
    # Another AWS login on the computer must not be used.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAOTHER")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "other")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    return settings.model_copy(update={"aws_bearer_token_bedrock": KEY, "bedrock_region": "us-west-2",
                                       "anthropic_api_key": "sk-ant-other", "force_mocks": False})


async def test_the_summary_runs_on_bedrock_even_if_an_anthropic_key_is_set(bedrock, monkeypatch):
    requests = []

    def reply(request):
        requests.append(request)
        text = json.dumps({"summary": "Fine.", "qualified": False, "score": 10, "homeowner": "no",
                           "monthly_bill_usd": None, "next_action": "None."})
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "stop_sequence": None,
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1000, "output_tokens": 100}})

    http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(reply))
    monkeypatch.setattr(anthropic, "AsyncAnthropicBedrockMantle",
                        partial(anthropic.AsyncAnthropicBedrockMantle, http_client=http))
    usage = {}
    result = await summarize(bedrock, [{"role": "lead", "text": "I rent."}], {}, {}, "not_qualified", usage)
    assert result.source == "claude"
    (request,) = requests
    assert str(request.url) == MESSAGES and request.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content)["model"] == "anthropic.claude-sonnet-5-5"
    usd, unknown = costs.price(usage)
    assert unknown == [] and usd == {"claude": pytest.approx((1000 * 2 + 100 * 10) / 1e6)}


def test_without_a_bedrock_key_nothing_changes(settings):
    settings.anthropic_api_key = "sk-ant-x"
    assert type(claude.client(settings)) is anthropic.AsyncAnthropic
    assert claude.model_id(settings, "claude-haiku-5-5") == "claude-haiku-5-5"


def test_a_bedrock_key_alone_is_enough_for_voice(settings):
    settings.deepgram_api_key = settings.cartesia_api_key = "x"
    assert not settings.voice_ready
    settings.aws_bearer_token_bedrock = KEY
    assert settings.voice_ready


@pytest.mark.parametrize("region", ["evil.example.com/", "us-east-1.evil", "", "US-EAST-1"])
def test_a_region_cannot_send_the_key_somewhere_else(region):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, bedrock_region=region)


@respx.mock
@pytest.mark.parametrize("status, hint", [(200, "works"), (401, "expired"), (403, "CallWithBearerToken"),
                                          (404, "not available")])
def test_the_key_check_explains_a_refusal_and_shows_no_key(bedrock, status, hint):
    route = respx.post(MESSAGES).respond(status, json={"message": KEY})
    ok, detail = keys.check_bedrock(bedrock)
    assert ok is (status == 200) and hint in detail and KEY not in detail
    assert json.loads(route.calls.last.request.content)["model"] == "anthropic.claude-haiku-5-5"


@respx.mock
@pytest.mark.parametrize("line, shown, hidden", [
    ("AWS_BEARER_TOKEN_BEDROCK=" + "k" * 50, "Amazon Bedrock", "Anthropic"),
    ("ANTHROPIC_API_KEY=sk-ant-x", "Anthropic", "Amazon Bedrock")])
def test_one_of_the_two_keys_is_enough(tmp_path, monkeypatch, capsys, line, shown, hidden):
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    respx.route().respond(200, json={})
    (tmp_path / ".env").write_text(line + "\n")
    monkeypatch.setattr(keys, "SERVICES", keys.SERVICES[:2])
    assert keys.main(["--check"], tmp_path / ".env") == 0
    out = capsys.readouterr().out
    assert shown in out and hidden not in out
