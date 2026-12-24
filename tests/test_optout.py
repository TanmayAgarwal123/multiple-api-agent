import pytest

from leadagent import db
from leadagent.compliance import evaluate_lead
from leadagent.optout import apply_backstop, detect

OPT_OUTS = [
    "stop calling",
    "I want off this list",
    "Get us off of your calling list",
    "Stop it with the calls",
    "Enough with these phone calls",
    "Don't you dare call me again",
    "Don't even think about calling me again",
    "Please stop calling me.",
    "Stop calling me!",
    "Can you quit calling my house?",
    "I said stop all these calls",
    "stop texting me",
    "Stop.",
    "Don't call me again.",
    "don\u2019t call me again",
    "Do not call me.",
    "Do not contact me",
    "Please don't call here anymore",
    "Don't ever call this number again",
    "Never call me again",
    "Don't call me back",
    "I don't want you to call me",
    "I don't want any more calls",
    "We do not want to be contacted",
    "I no longer want to receive calls",
    "I don't want to hear from you",
    "No more calls, please",
    "I'm not interested in any more calls",
    "Take me off your list",
    "Yeah, just get me off this list",
    "Take my name off the list please",
    "Remove me from your database",
    "Remove my number",
    "Could you delete my phone number?",
    "Lose my number",
    "unsubscribe",
    "I want to opt out",
    "Put me on your do not call list",
    "I'm on the do-not-call registry",
    "Leave me alone",
    "I revoke my consent",
    "Don't stop now, no wait, stop calling me",
    "Please not call me again",
    "Can you not call me anymore?",
    "I told you not to call me",
    "I asked you not to call me again",
    "I asked not to be called",
    "I asked not to receive calls",
    "You've got to stop",
    "I said no calls",
    "Stop. I want you to stop. Thanks.",
    "I don't want any robocalls",
    "I'd rather you didn't call",
    "I'd rather you did not call me",
    "I would prefer if you never called me",
    "I want to be removed",
    "I'd like to be taken off",
    "Please have me removed",
    "I want you to stop",
    "You need to stop",
    "You guys have to stop this",
    "No calls please",
    "Please, no calls",
    "I want no calls",
    "I want no more robocalls",
    "stop the robocalls",
    "Stop spamming me",
    "I'm revoking consent",
    "I am withdrawing my permission",
    "I don't consent to these calls",
    "Delete me",
    "Don't call me today or ever again",
    "Don't call me this week or ever",
    "Don't call me tomorrow or any other day",
]

NEAR_MISSES = [
    "Don't stop, go on",
    "don't stop",
    "Not interested in a battery",
    "I'm not interested",
    "Call me tomorrow instead",
    "Why don't you call me tomorrow?",
    "Don't call me before five, I'm at work",
    "Don't call me tomorrow, call me Friday",
    "Can you stop by on Tuesday?",
    "Take me off speaker for a second",
    "Don't lose my number",
    "They never called me back",
    "Don't hesitate to call me",
    "The bill never stops going up",
    "Can I opt out of the lease later?",
    "My phone number is the same",
    "I want to stop paying so much for power",
    "Sure, you can call me back",
    "We don't have a list of appliances",
    "If you don't call me by noon I'll be out",
    "Would the panels come off the roof?",
    "Why not call me tomorrow?",
    "Did you not call me yesterday?",
    "No, call me tomorrow",
    "No calls came through yesterday",
    "I want you to stop by my house",
    "I don't agree to this call being recorded",
    "I'd rather you didn't call before noon",
    "I'd rather not call my wife right now",
    "I want the old panels to be removed",
    "I want to be taken off hold",
    "Do you need to stop by the house?",
    "You need to stop by and see the roof",
    "I got no calls about it",
    "I'm not revoking anything",
    "I don't consent to being recorded",
    "Don't call me today. Did you ever put panels on my street?",
    "Don't call me tomorrow, call me again on Friday",
    "",
]


@pytest.mark.parametrize("text", OPT_OUTS)
def test_opt_out_phrases_match(text):
    assert detect(text)


@pytest.mark.parametrize("text", NEAR_MISSES)
def test_near_misses_do_not_match(text):
    assert detect(text) is None


def lead(text):
    return {"role": "lead", "text": text}


def test_backstop_finds_a_missed_phrase_and_is_idempotent(database):
    transcript = [{"role": "agent", "text": "Hi"}, lead("Remove my number")]
    for _ in range(2):
        assert apply_backstop("c", "+16025550142", transcript, "callback") is True
    assert db.dnc_phones() == {"+16025550142"}


def test_backstop_joins_a_sentence_split_over_two_turns(database):
    assert apply_backstop("c", "+16025550142", [lead("please stop"), lead("calling me")], "") is True


def test_backstop_trusts_a_dnc_disposition_without_a_phrase(database):
    assert apply_backstop("c", "+16025550142", [], "dnc_request") is True
    assert "+16025550142" in db.dnc_phones()


def test_backstop_ignores_the_agents_own_disclosure(database):
    transcript = [{"role": "agent", "text": "To opt out, say stop calling."}, lead("Not interested, thanks")]
    assert apply_backstop("c", "+16025550142", transcript, "not_qualified") is False
    assert db.dnc_phones() == set()


@pytest.mark.parametrize("text", ["Please not call me again", "I want you to stop", "No calls please",
                                  "Don't call me today or ever again"])
def test_a_phrase_only_the_backstop_sees_blocks_the_next_call(lead_row, give_consent, settings, frozen_clock, text):
    settings.dnc_registry_policy = "optional"
    give_consent(lead_row)
    db.update_call("call1", status=db.CallStatus.COMPLETED)
    assert evaluate_lead(lead_row, settings, now=frozen_clock(), mode="phone").allowed
    assert apply_backstop("call1", lead_row.phone, [lead(text)], "not_qualified", now=frozen_clock())
    assert not evaluate_lead(lead_row, settings, now=frozen_clock(), mode="phone").allowed


@pytest.fixture
def lead_row(request):
    return request.getfixturevalue("lead")  # this module has a helper called lead
