"""A harness that runs the real call path against a misbehaving model, lead and network.

    python -m leadagent.evals              # every named scenario plus 500 seeded random runs
    python -m leadagent.evals --help

Real: CallService, the compliance gate, tools, session, disclosure, recording guard, opt-out detector, post-call
delivery, campaign runner, Twilio callback handlers (without the signature check) and the audit log.
Replaced: the model (policies.py), the audio, and every third-party service (world.py).
It checks that the rules in invariants.py hold. It does not measure how good a conversation is.
"""
