"""Per-state calling rules, state timezones, federal holidays and area codes. Data plus lookups, no I/O.

The rows and their sources are listed in docs/COMPLIANCE.md. A state without a row gets DEFAULT_RULE.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta
from functools import lru_cache
from typing import Literal

SourceLevel = Literal["statute", "secondary", "default"]

CHECKED_ON = date(2026, 12, 23)


@dataclass(frozen=True)
class StateRule:
    start: time  # inclusive, lead-local
    end: time  # exclusive
    sunday: tuple[time, time] | None  # None: no Sunday calls
    holidays_allowed: bool
    source_url: str
    source_level: SourceLevel
    checked_on: date


# Applies to every state without a row in RULES.
DEFAULT_RULE = StateRule(
    start=time(9), end=time(19), sunday=None, holidays_allowed=False,
    source_url="docs/COMPLIANCE.md", source_level="default", checked_on=CHECKED_ON,
)


def _rule(start: int, end: int, url: str, level: SourceLevel, *, sunday: int | None, holidays: bool) -> StateRule:
    """`sunday` is the Sunday start hour, or None when Sundays are closed."""
    return StateRule(time(start), time(end), None if sunday is None else (time(sunday), time(end)), holidays, url,
                     level, CHECKED_ON)


_FL = "https://www.flsenate.gov/Laws/Statutes/2026/501.616"
_WA = "https://app.leg.wa.gov/RCW/default.aspx?cite=80.36.390"
_MD = "https://mgaleg.maryland.gov/2026RS/Statute_Web/gcl/14-4502.pdf"
_OK = "https://oklegislature.gov/cf_pdf/2021-22%20ENR/hB/HB3168%20ENR.PDF"  # the 2022 enrolled bill, not a code
_TX = "https://texas.public.law/statutes/tex._bus._and_com._code_section_301.051"
_PA = "https://www.consumerfinancialserviceslawmonitor.com/2026/09/pennsylvania-strengthens-telemarketing-protections/"
_TABLE = "https://www.trellus.ai/calling-laws"  # a vendor's table, not checked against statutes

RULES: dict[str, StateRule] = {
    "FL": _rule(8, 20, _FL, "statute", sunday=8, holidays=True),
    "WA": _rule(8, 20, _WA, "statute", sunday=8, holidays=True),
    "MD": _rule(8, 20, _MD, "statute", sunday=8, holidays=True),
    "OK": _rule(8, 20, _OK, "statute", sunday=8, holidays=True),
    "TX": _rule(9, 21, _TX, "statute", sunday=12, holidays=True),
    "PA": _rule(9, 19, _PA, "secondary", sunday=None, holidays=False),
    "AL": _rule(8, 20, _TABLE, "secondary", sunday=None, holidays=False),
    "LA": _rule(8, 20, _TABLE, "secondary", sunday=None, holidays=False),
    "MS": _rule(8, 20, _TABLE, "secondary", sunday=None, holidays=True),
    "CT": _rule(9, 20, _TABLE, "secondary", sunday=9, holidays=True),
    # The table gives 09:00-18:00 on weekdays and 10:00-17:00 on Saturdays. Both are narrower than the
    # default, so this row uses the hours that fit every day.
    "RI": _rule(10, 17, _TABLE, "secondary", sunday=None, holidays=False),
}

_EASTERN, _CENTRAL, _MOUNTAIN, _PACIFIC = (
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles")

# Every timezone a state uses; the first is the primary one.
STATE_TIMEZONES: dict[str, tuple[str, ...]] = {
    "AL": (_CENTRAL,),
    "AK": ("America/Anchorage", "America/Adak"),
    "AZ": ("America/Phoenix", _MOUNTAIN),  # the Navajo Nation observes daylight saving time
    "AR": (_CENTRAL,), "CA": (_PACIFIC,), "CO": (_MOUNTAIN,), "CT": (_EASTERN,), "DE": (_EASTERN,), "DC": (_EASTERN,),
    "FL": (_EASTERN, _CENTRAL),
    "GA": (_EASTERN,), "HI": ("Pacific/Honolulu",),
    "ID": ("America/Boise", _PACIFIC),
    "IL": (_CENTRAL,),
    "IN": ("America/Indiana/Indianapolis", _CENTRAL),
    "IA": (_CENTRAL,),
    "KS": (_CENTRAL, _MOUNTAIN),
    "KY": (_EASTERN, _CENTRAL),
    "LA": (_CENTRAL,), "ME": (_EASTERN,), "MD": (_EASTERN,), "MA": (_EASTERN,),
    "MI": ("America/Detroit", _CENTRAL),
    "MN": (_CENTRAL,), "MS": (_CENTRAL,), "MO": (_CENTRAL,), "MT": (_MOUNTAIN,),
    "NE": (_CENTRAL, _MOUNTAIN),
    "NV": (_PACIFIC, _MOUNTAIN),  # West Wendover
    "NH": (_EASTERN,), "NJ": (_EASTERN,), "NM": (_MOUNTAIN,), "NY": (_EASTERN,), "NC": (_EASTERN,),
    "ND": (_CENTRAL, _MOUNTAIN),
    "OH": (_EASTERN,), "OK": (_CENTRAL,),
    "OR": (_PACIFIC, "America/Boise"),
    "PA": (_EASTERN,), "RI": (_EASTERN,), "SC": (_EASTERN,),
    "SD": (_CENTRAL, _MOUNTAIN),
    "TN": (_CENTRAL, _EASTERN),
    "TX": (_CENTRAL, _MOUNTAIN),
    "UT": (_MOUNTAIN,), "VT": (_EASTERN,), "VA": (_EASTERN,), "WA": (_PACIFIC,), "WV": (_EASTERN,),
    "WI": (_CENTRAL,), "WY": (_MOUNTAIN,),
}


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


@lru_cache
def _holidays(year: int) -> frozenset[date]:
    memorial = date(year, 5, 31)
    fixed = [date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25),
             date(year + 1, 1, 1)]  # next New Year's Day can be observed on this December 31
    floating = [_nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3),
                memorial - timedelta(days=memorial.weekday()), _nth_weekday(year, 9, 0, 1),
                _nth_weekday(year, 10, 0, 2), _nth_weekday(year, 11, 3, 4)]
    shift = {5: -1, 6: 1}  # a Saturday holiday is observed on Friday, a Sunday one on Monday
    observed = [d + timedelta(days=shift.get(d.weekday(), 0)) for d in fixed]
    return frozenset(d for d in fixed + observed + floating if d.year == year)


def federal_holidays(year: int) -> set[date]:
    """Federal holidays and their observed days. State-only holidays are not covered."""
    return set(_holidays(year))


def is_federal_holiday(day: date) -> bool:
    return day in _holidays(day.year)


# Geographic area codes from the North American Numbering Plan, written by hand on CHECKED_ON and compared in part
# with Wikipedia's list. A new overlay may be missing. The gate only uses a match to apply a stricter rule.
_AREA_CODES = {
    "AL": "205 251 256 334 483 659 938",
    "AK": "907",
    "AZ": "480 520 602 623 928",
    "AR": "327 479 501 870",
    "CA": "209 213 279 310 323 341 350 357 369 408 415 424 442 510 530 559 562 619 626 628 650 657 661 669 707 714 738 "
          "747 760 805 818 820 831 837 840 858 909 916 925 949 951",
    "CO": "303 719 720 748 970 983",
    "CT": "203 475 860 959",
    "DE": "302",
    "DC": "202 771",
    "FL": "239 305 321 324 352 386 407 448 561 645 656 689 727 728 754 772 786 813 850 863 904 941 954",
    "GA": "229 404 470 478 678 706 762 770 912 943",
    "HI": "808",
    "ID": "208 986",
    "IL": "217 224 309 312 331 447 464 618 630 708 730 773 779 815 847 861 872",
    "IN": "219 260 317 463 574 765 812 930",
    "IA": "319 515 563 641 712",
    "KS": "316 620 785 913",
    "KY": "270 364 502 606 859",
    "LA": "225 318 337 457 504 985",
    "ME": "207",
    "MD": "227 240 301 410 443 667",
    "MA": "339 351 413 508 617 774 781 857 978",
    "MI": "231 248 269 313 517 586 616 679 734 810 906 947 989",
    "MN": "218 320 507 612 651 763 924 952",
    "MS": "228 601 662 769",
    "MO": "235 314 417 557 573 636 660 816 975",
    "MT": "406",
    "NE": "308 402 531",
    "NV": "702 725 775",
    "NH": "603",
    "NJ": "201 551 609 640 732 848 856 862 908 973",
    "NM": "505 575",
    "NY": "212 315 329 332 347 363 465 516 518 585 607 624 631 646 680 716 718 838 845 914 917 929 934",
    "NC": "252 336 472 704 743 828 910 919 980 984",
    "ND": "701",
    "OH": "216 220 234 283 326 330 380 419 436 440 513 567 614 740 937",
    "OK": "405 539 572 580 918",
    "OR": "458 503 541 971",
    "PA": "215 223 267 272 412 445 484 570 582 610 717 724 814 835 878",
    "RI": "401",
    "SC": "803 821 839 843 854 864",
    "SD": "605",
    "TN": "423 615 629 729 731 865 901 931",
    "TX": "210 214 254 281 325 346 361 409 430 432 469 512 621 682 713 726 737 806 817 830 832 903 915 936 940 945 956 "
          "972 979",
    "UT": "385 435 801",
    "VT": "802",
    "VA": "276 434 540 571 686 703 757 804 826 948",
    "WA": "206 253 360 425 509 564",
    "WV": "304 681",
    "WI": "262 274 353 414 534 608 715 920",
    "WY": "307",
}
AREA_CODE_STATE = {code: state for state, codes in _AREA_CODES.items() for code in codes.split()}


def area_code_state(phone: str) -> str | None:
    """The state an E.164 number's area code belongs to, or None if unknown. People move, so it is only a hint."""
    return AREA_CODE_STATE.get(phone[2:5]) if phone.startswith("+1") and len(phone) == 12 else None
