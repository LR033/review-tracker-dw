"""Offline tests for the fail-loud guards: a broken scrape must exit non-zero and
must never write undated reviews.

Run directly:
    .venv/bin/python tests/test_fail_loud.py
or under pytest:
    pytest tests/test_fail_loud.py
"""

import asyncio
import contextlib
import io
import sys
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scrapers"))

import base_scraper as base  # noqa: E402
import freetour_scraper as freetour  # noqa: E402
import getyourguide_scraper as gyg  # noqa: E402
import guruwalk_scraper as guruwalk  # noqa: E402


def _review(platform, tour="Tour 1", name="Traveler A", day="2026-12-01"):
    return {"platform": platform, "tour_name": tour, "rating": "5", "reviewer_name": name,
            "review_text": "Nice", "review_date": day, "url": "https://example.com"}


def _run(module, result, on_file=()):
    """Run module.main() with scrape() stubbed, against a temp CSV.

    Returns (exit code, rows added, stdout)."""
    real_file, real_scrape, real_argv = base.REVIEWS_FILE, module.scrape, sys.argv
    with tempfile.TemporaryDirectory() as tmp:
        base.REVIEWS_FILE = Path(tmp) / "reviews.csv"
        try:
            for r in on_file:
                base.save_review(r)
            before = len(base.load_existing_reviews())

            async def fake_scrape():
                return result

            module.scrape, sys.argv = fake_scrape, ["scraper"]
            out, code = io.StringIO(), 0
            with contextlib.redirect_stdout(out):
                try:
                    asyncio.run(module.main())
                except SystemExit as exc:
                    code = exc.code
            return code, len(base.load_existing_reviews()) - before, out.getvalue()
        finally:
            base.REVIEWS_FILE, module.scrape, sys.argv = real_file, real_scrape, real_argv


def test_good_scrape_saves_and_exits_zero():
    for m in (freetour, guruwalk):
        assert _run(m, ([_review(m.PLATFORM)], {"Tour 1": 1}, []))[:2] == (0, 1), m.PLATFORM
    assert _run(gyg, ([_review(gyg.PLATFORM)], []))[:2] == (0, 1)


def test_one_bad_date_saves_nothing():
    for bad in ("", "September 2026", "2 weeks ago"):
        for m in (freetour, guruwalk):
            rows = [_review(m.PLATFORM), _review(m.PLATFORM, name="Traveler B", day=bad)]
            assert _run(m, (rows, {"Tour 1": 2}, []))[:2] == (1, 0), (m.PLATFORM, bad)
        rows = [_review(gyg.PLATFORM), _review(gyg.PLATFORM, name="Traveler B", day=bad)]
        assert _run(gyg, (rows, []))[:2] == (1, 0), bad


def test_zero_reviews_or_tours_fails():
    for m in (freetour, guruwalk):
        assert _run(m, ([], {}, []))[0] == 1
        on_file = [_review(m.PLATFORM)]
        assert _run(m, ([], {"Tour 1": 0}, []), on_file)[0] == 1
    assert _run(gyg, ([], []))[0] == 1


def test_unreachable_tour_fails_but_keeps_good_reviews():
    for m in (freetour, guruwalk):
        result = ([_review(m.PLATFORM)], {"Tour 1": 1, "Tour 2": -1}, ["Tour 2: could not be scraped"])
        assert _run(m, result)[:2] == (1, 1), m.PLATFORM
    assert _run(gyg, ([_review(gyg.PLATFORM)], ["Tour 2: repeated request failures"]))[:2] == (1, 1)


def test_missing_or_new_empty_tour_only_warns():
    on_file = [_review("freetour", tour="Old tour", name="Traveler Z")]
    code, added, out = _run(freetour, ([_review("freetour")], {"Tour 1": 1, "Brand new": 0}, []), on_file)
    assert (code, added) == (0, 1)
    assert "::warning::Old tour" in out and "::warning::Brand new" in out


def test_messages_never_contain_reviewer_names():
    for m in (freetour, guruwalk):
        out = _run(m, ([_review(m.PLATFORM, name="Secret Person", day="")], {"Tour 1": 1}, []))[2]
        assert "Secret" not in out
    assert "Secret" not in _run(gyg, ([_review(gyg.PLATFORM, name="Secret Person", day="")], []))[2]


def test_find_tour_problems_is_per_platform():
    existing = pd.DataFrame([_review("freetour", tour="F"), _review("guruwalk", tour="G")])
    assert base.find_tour_problems("guruwalk", {"G": 3}, existing) == ([], [])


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
