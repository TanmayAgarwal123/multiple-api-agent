"""Which Claude to talk to: Amazon Bedrock if its key is set, otherwise Anthropic directly.

The only place that makes a client. Everything else names models the Anthropic way and asks `model_id` for the rest.
"""

from __future__ import annotations

import anthropic

from leadagent.config import Settings

BEDROCK_PREFIX = "anthropic."


def client(s: Settings) -> anthropic.AsyncAnthropic | anthropic.AsyncAnthropicBedrockMantle:
    if s.aws_bearer_token_bedrock:
        # Key and region are always passed, so an AWS login on this computer is never used by accident.
        return anthropic.AsyncAnthropicBedrockMantle(api_key=s.aws_bearer_token_bedrock, aws_region=s.bedrock_region)
    return anthropic.AsyncAnthropic(api_key=s.anthropic_api_key)


def model_id(s: Settings, name: str) -> str:
    return BEDROCK_PREFIX + name if s.aws_bearer_token_bedrock else name
