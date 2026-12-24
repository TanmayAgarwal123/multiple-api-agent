"""Deterministic opt-out detection. It does not depend on the model noticing anything.

English only. When a phrase is unclear it is treated as an opt-out: a lost lead costs less than an
unwanted call. Plain "not interested" is not an opt-out; the model ends that call as not_qualified.
"""

from __future__ import annotations

import re
from datetime import datetime
from itertools import groupby
from typing import Any

from leadagent import audit
from leadagent.audit import AuditKind
from leadagent.suppression import suppress

_CONTACT = (
    r"(?:call|calling|calls|phone|phoning|ring|ringing|dial|dialing|contact|contacting|text|texting|texts|"
    r"message|messaging|messages|bother|bothering|harass|harassing|pester|pestering|"
    r"robocall|robocalls|robocalling|spam|spamming|hound|hounding)"
)
_CONTACTED = r"(?:called|contacted|phoned|texted|messaged|bothered|robocalled)"
_DETERMINER = r"(?:me|us|my|our|the|these|this|those|all|any|with|your|making|sending|house|home|phone|sales|robo|damn)"
_MINE = r"(?:my|our|this|the) (?:(?:phone|cell|home|mobile) )?(?:name|number|info|information|contact|details|address)"
# "Don't call me before five" asks for another time, not for no more calls.
_TIME = (
    r"(?:before|after|until|till|tomorrow|today|tonight|during|right now|while|"
    r"on (?:mon|tues|wednes|thurs|fri|satur|sun)day|at (?:\d|noon|night|work|dinner|the office)|"
    r"in the (?:morning|afternoon|evening)|this (?:early|late|morning|afternoon|evening|week))"
)
_OTHER_TIME = rf"(?! (?:me |us |back )?{_TIME})"
# "Don't call me today or ever again" names a time and then takes it back.
_OR_EVER = re.compile(
    rf" {_TIME}(?: \w+){{0,3}}? (?:or|and|nor) (?:ever|any ?time|any(?: other)? (?:time|day|week)|"
    r"again(?! (?:until|before|after|on|at)\b))"
)
# "Why don't you call me tomorrow", "if you don't call me", "they don't call me": not an instruction to us.
_NOT_INSTRUCTION = r"(?<!why )(?<!they )(?<!if you )(?<!he )(?<!she )(?<!\bi )(?<!we )(?<!people )(?<!who )"
# "I did not call you", "why not call me tomorrow": not an instruction either.
_NOT_A_QUESTION = r"(?<!why )(?<!did )(?<!did you )(?<!does )(?<!do )(?<!could )(?<!would )(?<!they )(?<!have )"
_OFF_THE_LINE = r"(?! (?:the |of |this )?(?:speaker|speakerphone|hold|mute|bluetooth))"
_SO_STOP = rf"stop(?=$| (?:it|this|that|these|now|please|right now|immediately|{_CONTACT})\b)"
_CALLS = r"(?:(?:phone|sales|robo|spam|more|further|such|of these|of your) )*(?:calls|robocalls)"
_NOT_NEGATED = r"(?<!dont )(?<!never )(?<!didnt )(?<!not )(?<!wont )(?<!cant )"

# Matched against _normalise()d text: lower case, no punctuation, negations written dont / didnt / wont / cant.
_PATTERNS = [
    re.compile(p)
    for p in (
        rf"{_NOT_NEGATED}\b(?:stop|quit|cease)(?: {_DETERMINER}){{0,3}} {_CONTACT}\b",
        r"^(?:(?:please|just|no|ok|okay|hey) )*stop(?: it| this| please| now)*$",
        rf"{_NOT_INSTRUCTION}\b(?:dont|do not|never)(?: ever| you| please| bother| dare| even| think about| think of)* {_CONTACT}"
        rf"{_OTHER_TIME}(?= (?:me|us|here|again|anymore|any more|back|this|my|our|at all|ever)\b|$)",
        rf"\b(?:dont|do not|never|no longer) (?:want|need|wish)(?: for)?(?: you| anyone| anybody| people| your company)?"
        rf"(?: guys| all)?(?: to)?(?: keep| be| get| receive| getting| receiving| hear| hearing| ever)*"
        rf"(?: any| more| of| these| those| your| further| phone| sales)*"
        rf" (?:{_CONTACT}|called|contacted|from you){_OTHER_TIME}\b",
        rf"\bno more (?:phone |sales |of these |of your )?{_CONTACT}\b",
        rf"\bnot interested in (?:any |more |your |these |getting |receiving |further |phone |sales )*{_CONTACT}\b",
        rf"{_NOT_NEGATED}\b(?:take|get|pull|remove|delete|drop|strike|scratch|cross) (?:me|us|{_MINE})"
        rf" (?:off|from|out of)\b{_OFF_THE_LINE}",
        rf"{_NOT_NEGATED}\b(?:remove|delete|erase|lose|forget) {_MINE}\b",
        rf"{_NOT_NEGATED}\b(?:remove|delete|erase) (?:me|us)\b",
        rf"{_NOT_NEGATED}\bunsubscribe\b",
        rf"{_NOT_NEGATED}\bopt(?:ing|ed)?(?: me| us)? out\b"
        r"(?! of (?:the |a |any )?(?:contract|lease|loan|plan|program|agreement|warranty|financing))",
        r"\b(?:do not|dont|no) call (?:list|registry)\b",
        rf"{_NOT_NEGATED}\b(?:want|like|need|get|take|put|be|me|us) off (?:of )?(?:this|that|your|the|all your)"
        r" (?:\w+ )?(?:list|lists|database)\b",
        r"\b(?:stop|quit|enough)(?: it)? (?:with|of) (?:the|these|those|this|your|all)(?: \w+){0,2} (?:calls|calling|phoning)\b",
        r"\bleave (?:me|us) alone\b",
        rf"{_NOT_NEGATED}\b(?:revok(?:e|ed|es|ing)|withdr(?:aw|awn|aws|awing|ew)|rescind(?:ed|ing)?)"
        r"(?: my| our| the| that| any| all| prior| previous| written)* (?:consent|permission)\b",
        rf"{_NOT_A_QUESTION}\bnot (?:to )?(?:ever |please |be )*{_CONTACT}{_OTHER_TIME}"
        r" (?:me|us|here|this (?:number|house|phone|line)|again|anymore|any more|at all)\b",
        rf"\b(?:told|asked|said|telling|asking|saying|warned)(?: you| them| you guys| you people| your company)?"
        rf" not to(?: ever)? {_CONTACT}{_OTHER_TIME}(?=$| (?:me|us|here|again|anymore)\b)",
        rf"\bnot to (?:be {_CONTACTED}|(?:get|receive)(?: any| more| these)* {_CALLS}){_OTHER_TIME}\b",
        rf"\b(?:rather|prefer|wish|appreciate|like)(?: it)?(?: if)?"
        rf" (?:you|nobody|no one|your company)(?: guys| all| people)?"
        rf" (?:didnt|did not|wouldnt|would not|wont|dont|not|never|stopped|would stop|no longer)(?: ever)?"
        rf" (?:{_CONTACT}|{_CONTACTED}){_OTHER_TIME}"
        r"(?=$| (?:me|us|here|again|anymore|any more|back|this|at all|ever)\b)",
        rf"\b(?:rather|prefer|prefer to) not (?:to )?"
        rf"(?:be {_CONTACTED}|(?:get|receive|have)(?: any| more| these)* {_CALLS})"
        rf"{_OTHER_TIME}\b",
        rf"{_NOT_NEGATED}\b(?:want|wanted|need|like|love|ask|asked|asking|request|requested|requesting|wish|prefer)"
        rf" to (?:be|get) (?:removed|taken off|deleted|unsubscribed)\b{_OFF_THE_LINE}",
        rf"{_NOT_NEGATED}\b(?:have|get) (?:me|us|{_MINE}) (?:removed|taken off|deleted)\b{_OFF_THE_LINE}",
        rf"{_NOT_NEGATED}\b(?:want|told|telling|asked|asking|need|begging|like)"
        rf" (?:you|this|it|them|these calls|the calls)(?: guys| all| people)? to {_SO_STOP}",
        rf"(?<!do )(?<!did )\byou(?:ve)?(?: guys| all| people)? (?:really |just )?"
        rf"(?:need to|have to|have got to|got to|gotta|must|should|better) {_SO_STOP}",
        rf"^(?:(?:please|just|and|ok|okay|look|hey|sorry|i said|i want|we want) )*no {_CALLS}"
        r"(?=$| (?:please|thank|thanks|ever|at all|again|anymore|any more|to (?:me|us|this|my|our))\b)",
        rf"\b(?:want|wanted|asked for|requested) (?:absolutely )?no {_CALLS}{_OTHER_TIME}\b",
        rf"\b(?:dont|didnt|did not|never|no longer) (?:consent|consented|agree|agreed) to"
        rf"(?: any| more| further| these| this| your| the| phone| sales| automated| get| getting| receive| receiving"
        rf"| be| being)*"
        rf" (?:{_CONTACT}|{_CONTACTED})\b(?! (?:being |to be |is |getting )?record)",
    )
]


def _normalise(text: str) -> str:
    text = text.lower().replace("\u2019", "'")
    text = re.sub(r"\b(do|did|wo|ca|does|would|should)n'?t\b", r"\1nt", text)
    text = re.sub(r"\bdo not\b(?! call (?:list|registry))", "dont", text)
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.replace("'", "")).split())


def detect(text: str) -> str | None:
    """The opt-out phrase found in a lead's words, or None."""
    parts = [_normalise(part) for part in (text, *re.split(r"[.!?]+", text))]
    parts += [_OR_EVER.sub(" ever", part) for part in parts if _OR_EVER.search(part)]
    return next((m.group(0).strip() for p in _PATTERNS for part in parts if (m := p.search(part))), None)


def detect_in(transcript: list[dict[str, Any]]) -> str | None:
    """The first opt-out by the lead, also when one sentence was split over consecutive entries."""
    for role, entries in groupby(transcript, key=lambda t: t.get("role")):
        if role != "lead":
            continue
        texts = [str(t.get("text", "")) for t in entries]
        if phrase := next(filter(None, map(detect, [*texts, " ".join(texts)])), None):
            return phrase
    return None


def apply_backstop(
    call_id: str, phone: str, transcript: list[dict[str, Any]], disposition: str, *, now: datetime | None = None
) -> bool:
    """Suppress the number if the finished call contains any opt-out. Idempotent.

    True if the call contains an opt-out, even when the number was already suppressed; the caller then
    stores disposition 'dnc_request'.
    """
    phrase = detect_in(transcript)
    if phrase is None and disposition != "dnc_request":
        return False
    if suppress(phone, "requested on a call", "backstop", call_id, now=now):
        audit.append(AuditKind.OPT_OUT_DETECTED, phone=phone, call_id=call_id,
                     data={"source": "backstop", "phrase": phrase or ""}, now=now)
    return True
