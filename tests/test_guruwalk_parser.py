"""Offline unit tests for scrapers/guruwalk_scraper date parsing and dedup.

All names and texts are invented; the fragment order mirrors the live cards
(verified 2026-12-31).

Run directly:
    .venv/bin/python tests/test_guruwalk_parser.py
or under pytest:
    pytest tests/test_guruwalk_parser.py
"""

import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scrapers"))

import guruwalk_scraper as gw  # noqa: E402

TODAY = date(2026, 12, 31)


def _card(when, *body):
    return ["Traveler A", "3", "reviews", "Guided by Someone", "Traveled as couple", when, *body]


def test_month_names_short_and_long():
    assert gw._iso_month("Sep 2026", TODAY) == "2026-09"
    assert gw._iso_month("September 2026", TODAY) == "2026-09"
    assert gw._iso_month("May 2026", TODAY) == "2026-05"


def test_relative_dates():
    for raw, want in {
        "today": "2026-12", "Yesterday": "2026-12", "3 hours ago": "2026-12",
        "4 days ago": "2026-12", "1 week ago": "2026-12", "a week ago": "2026-12",
        "5 weeks ago": "2026-11", "Last month": "2026-12", "2 months ago": "2026-11",
    }.items():
        assert gw._iso_month(raw, TODAY) == want, raw
    assert gw._iso_month("3 days ago", date(2027, 1, 2)) == "2026-12"  # year rollover


def test_non_dates_are_blank():
    for raw in ("", "Booking verified", "Hello 2026", "we went 2 days ago", "in October 2026"):
        assert gw._iso_month(raw, TODAY) == "", raw


def test_card_splits_date_and_text():
    assert gw.parse_card(_card("4 days ago", "Loved it", "Read more"), TODAY) == ("2026-12", "Loved it")
    assert gw.parse_card(_card("October 2026", "Great"), TODAY) == ("2026-10", "Great")
    assert gw.parse_card(_card("1 week ago"), TODAY) == ("2026-12", "")


def test_dates_inside_the_review_are_ignored():
    text = "We did this in June 2026, or two days ago"
    assert gw.parse_card(_card("1 week ago", text), TODAY) == ("2026-12", text)


def test_unknown_date_format_is_blank_not_guessed():
    assert gw.parse_card(_card("31/12/26", "Great"), TODAY) == ("", "")


def _review(name="Traveler A", month="2026-11", text="Really great walk", tour="T"):
    return {"platform": "guruwalk", "tour_name": tour, "reviewer_name": name,
            "review_date": month, "review_text": text}


def test_seen_reviews():
    seen = gw.SeenReviews(pd.DataFrame([
        _review(month="September 2026", text=""),      # raw long-form row on file
        _review(name="Traveler B", month="2026-11"),
        _review(name="Traveler C", month="", text=""),  # row broken since 2026-10-07
    ]))
    assert _review(month="2026-09", text="") in seen               # same month, other spelling
    assert _review(name="Traveler B", month="2026-12") in seen     # re-dated, same text
    assert _review(name="Traveler B", month="2026-12", text="Another one") not in seen
    assert _review(name="Traveler B", tour="Other") not in seen
    assert _review(name="Traveler C", month="2026-12") not in seen  # can be recovered


# ---------------------------------------------------------------------------
# Minimal runner
# ---------------------------------------------------------------------------

def _run_all():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL  {t.__name__}: {exc!r}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return failures


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
