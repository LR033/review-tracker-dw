"""
GuruWalk review scraper for Charing Cross Paris tours.

On GuruWalk the company operates as "Charing Cross Tours" (its Freetour.com
brand is Discover Walks -- same company, two brands).

Strategy:
1. Load the Paris search results and collect Charing Cross tour links,
   clicking "Load more" until results stop growing (selectors proven by
   the rankings tracker).
2. Visit each tour page and parse the review carousel inside
   [data-testid='reviews'] (re-verified against the live site on 2026-09-11;
   GuruWalk changed the card markup — the reviewer name moved from
   typography-body-large to typography-body-medium-emphasized, and the card's
   innerText is now concatenated without newlines):

     <div data-testid="reviews">        <- rendered twice; dedupe across both roots
       <button ...>                     <- one card per review
         <span role="img" aria-label="Jo">J</span>                 <- avatar (name in aria-label)
         <span class="typography-body-medium-emphasized">Jo</span> <- reviewer name
         <span ...>Guided by X</span> / "Booking verified"
         <span ...>Traveled as couple</span>
         <div ...>November 2026</div>    <- or "4 days ago" / "1 week ago"
         <svg><path d="m12 17.275...">   <- full star (partial/half: "m8.85 16.825")
         <p>...review text...</p>

   The date is relative for roughly the last month, then "Month YYYY"
   (re-verified 2026-12-31). The JS returns each card's text fragments in order
   and parse_card() finds the one that is *entirely* a date; everything after it
   is the review body. Before 2026-12-31 only "Mon YYYY" was understood, so from
   2026-10-07 recent reviews were stored with no date and no text.

3. Save new reviews via base_scraper.save_review() with platform="guruwalk".

Limitations:
- The carousel exposes only the ~5 most recent reviews per tour (the full
  history sits behind a modal with pagination -- not scraped yet).
- review_date is month granularity (e.g. "2026-09"); GuruWalk doesn't show
  the day. Relative dates are reduced to their month too, because the same
  review is shown as "November 2026" later on. Dedup key (name + month) can
  collide if the same first name reviews the same tour twice in one month.
- "2 weeks ago" can straddle two months, so the stored month may differ from
  the one GuruWalk shows later; SeenReviews catches that re-sighting.
- Per-review stars render only full and partial glyphs (no empty placeholders
  observed); the partial glyph is treated as a half star. DW's GuruWalk reviews
  are almost all 5★, so any half/empty ambiguity is negligible.

Run standalone:
    python scrapers/guruwalk_scraper.py
"""

import asyncio
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Allow "python scrapers/guruwalk_scraper.py" from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.async_api import async_playwright

from base_scraper import (
    existing_keys,
    find_bad_dates,
    find_tour_problems,
    load_existing_reviews,
    polite_delay,
    report_problems,
    retry,
    save_review,
)

SEARCH_URL = "https://www.guruwalk.com/a/search?vertical=free-tour&hub=paris&langs=en"
PLATFORM = "guruwalk"
PROVIDER_KEYWORD = "charing cross"

# JS evaluated on each tour page to extract the review cards as raw text
# fragments (one per element, in order); parse_card() interprets them. Star
# rating is derived from SVG path shapes.
EXTRACT_REVIEWS_JS = """
() => {
  const seen = new Set();
  const out = [];
  // The carousel is rendered inside two identical [data-testid='reviews'] roots;
  // iterate both and dedupe. Each review is a <button> whose reviewer name is in
  // span.typography-body-medium-emphasized (was typography-body-large pre-2026-09).
  for (const root of document.querySelectorAll("[data-testid='reviews']")) {
    const cards = Array.from(root.querySelectorAll('button'))
      .filter(b => b.querySelector('span.typography-body-medium-emphasized'));
    for (const c of cards) {
      const name = (
        c.querySelector('span.typography-body-medium-emphasized')?.innerText ||
        c.querySelector('[role="img"]')?.getAttribute('aria-label') || ''
      ).trim();
      // One fragment per element: consecutive text nodes of the same parent are
      // merged, so "4" + " days ago" still arrives as a single fragment.
      const parts = [];
      const walker = document.createTreeWalker(c, NodeFilter.SHOW_TEXT);
      let node, last = null;
      while ((node = walker.nextNode())) {
        if (!node.textContent.trim()) continue;
        if (node.parentElement === last) parts[parts.length - 1] += node.textContent;
        else parts.push(node.textContent);
        last = node.parentElement;
      }
      // Star rating from SVG path shapes: full star starts "m12 17.275",
      // the partial (half) star "m8.85 16.825". Only star glyphs use these.
      let full = 0, half = 0;
      for (const p of c.querySelectorAll('svg path')) {
        const d = p.getAttribute('d') || '';
        if (d.startsWith('m12 17.275')) full++;
        else if (d.startsWith('m8.85 16.825')) half++;
      }
      const key = name + '|' + parts.join('|');
      if (name && !seen.has(key)) {
        seen.add(key);
        out.push({ name, parts, full, half });
      }
    }
  }
  return out;
}
"""


_MONTH_YEAR_RE = re.compile(r"^[A-Z][a-z]{2,8} \d{4}$")
_RELATIVE_RE = re.compile(
    r"^(?:(?P<word>just now|today|yesterday)"
    r"|(?P<last>last) (?P<lunit>week|month)"
    r"|(?P<n>\d+|an?) (?P<unit>minute|hour|day|week|month|year)s? ago)$",
    re.IGNORECASE,
)
_UNIT_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}


def _iso_month(raw: str, today: date = None) -> str:
    """Month of a GuruWalk date: 'Jun 2026', 'June 2026' or '4 days ago' -> 'YYYY-MM'.

    Returns '' when ``raw`` is not a date, so the fail-loud check catches it.
    """
    raw = " ".join(raw.split())
    if _MONTH_YEAR_RE.match(raw):
        for fmt in ("%b %Y", "%B %Y"):
            try:
                return datetime.strptime(raw, fmt).strftime("%Y-%m")
            except ValueError:
                pass
        return ""
    m = _RELATIVE_RE.match(raw)
    if not m:
        return ""
    if m["word"]:
        days = 1 if m["word"].lower() == "yesterday" else 0
    elif m["last"]:
        days = _UNIT_DAYS[m["lunit"].lower()]
    else:
        n = int(m["n"]) if m["n"].isdigit() else 1
        days = n * _UNIT_DAYS[m["unit"].lower()]
    today = today or datetime.now(timezone.utc).date()
    return (today - timedelta(days=days)).strftime("%Y-%m")


def parse_card(parts: list, today: date = None) -> tuple:
    """Return ``(month, text)`` from a card's ordered text fragments.

    The date is the first fragment that is a date *in full*, so a review that
    merely mentions "two days ago" or "October 2026" can't be mistaken for it.
    """
    parts = [" ".join(p.split()) for p in parts]
    for i, part in enumerate(parts):
        month = _iso_month(part, today)
        if month:
            body = [p for p in parts[i + 1:] if p.lower() not in ("read more", "show less")]
            return month, " ".join(body)
    return "", ""


class SeenReviews:
    """GuruWalk reviews already on file, matched more loosely than the CSV key.

    The shared key includes the date, which GuruWalk shows differently over time.
    Here the same tour + reviewer counts as seen when the month matches (older
    rows hold "September 2026" as well as "2026-09") or the text does.
    """

    def __init__(self, existing):
        self._seen: set = set()
        for _, row in existing[existing["platform"] == PLATFORM].iterrows():
            self.add(row)

    @staticmethod
    def _keys(r) -> set:
        who = (r["tour_name"].strip().lower(), r["reviewer_name"].strip().lower())
        raw = r["review_date"].strip()
        month = raw if re.match(r"^\d{4}-\d{2}$", raw) else _iso_month(raw)
        text = re.sub(r"\W+", "", r["review_text"].lower())[:80]
        return {who + (kind, v) for kind, v in (("month", month), ("text", text)) if v}

    def __contains__(self, r) -> bool:
        return bool(self._keys(r) & self._seen)

    def add(self, r) -> None:
        self._seen |= self._keys(r)


async def find_charing_cross_tours(page) -> list:
    """Return [(title, url), ...] for Charing Cross tours in Paris."""
    print(f"Loading {SEARCH_URL} ...")
    await retry(lambda: page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=60_000))
    await page.wait_for_timeout(4_000)

    # Load all results (button disappears / count stops growing when done).
    while True:
        btn = page.locator('button:has-text("Load more")').first
        if await btn.count() == 0 or not await btn.is_visible():
            break
        prev = await page.evaluate(
            "() => document.querySelectorAll('[class*=\"group/card\"]').length"
        )
        await btn.scroll_into_view_if_needed()
        await btn.click()
        new = prev
        for _ in range(8):
            await page.wait_for_timeout(1_000)
            new = await page.evaluate(
                "() => document.querySelectorAll('[class*=\"group/card\"]').length"
            )
            if new > prev:
                break
        if new == prev:
            break

    tours = await page.evaluate(
        """(keyword) =>
        Array.from(document.querySelectorAll("[class*='group/card']"))
            .map(c => ({
                title: c.querySelector('.line-clamp-2')?.innerText?.trim() || '',
                provider: c.querySelector('.line-clamp-1')?.innerText?.trim() || '',
                href: c.querySelector('a')?.href || '',
            }))
            .filter(x => x.provider.toLowerCase().includes(keyword) && x.href)
        """,
        PROVIDER_KEYWORD,
    )

    seen, result = set(), []
    for t in tours:
        if t["title"] not in seen:
            seen.add(t["title"])
            result.append((t["title"], t["href"]))
            print(f"  Found tour: {t['title']}")
    return result


async def scrape_tour_reviews(page, title: str, url: str) -> list:
    """Scrape the visible review carousel on one tour page."""
    print(f"\nScraping reviews: {title}")
    print(f"  {url}")
    await retry(lambda: page.goto(url, wait_until="domcontentloaded", timeout=60_000))
    await page.wait_for_timeout(3_000)

    # Scroll down so the lazily rendered reviews section mounts.
    for _ in range(8):
        await page.evaluate("() => window.scrollBy(0, window.innerHeight)")
        await page.wait_for_timeout(600)

    raw = await page.evaluate(EXTRACT_REVIEWS_JS)
    if not raw:
        print("  No review cards found -- selectors may need updating.")
        return []
    print(f"  Found {len(raw)} review cards.")

    reviews = []
    for r in raw:
        month, text = parse_card(r["parts"])
        stars = r["full"] + 0.5 * r["half"]
        reviews.append(
            {
                "platform": PLATFORM,
                "tour_name": title,
                "rating": f"{stars:g}" if stars else "",
                "reviewer_name": r["name"],
                "review_text": text,
                "review_date": month,
                "url": url,
            }
        )
    print(f"  Parsed {len(reviews)} reviews.")
    return reviews


async def scrape() -> tuple:
    """Scrape reviews for every Charing Cross tour on guruwalk.com/paris.

    Returns ``(reviews, counts, errors)``: ``counts`` is reviews parsed per tour,
    ``errors`` the tours that could not be loaded at all.
    """
    all_reviews: list = []
    counts: dict = {}
    errors: list = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()

        tours = await find_charing_cross_tours(page)
        print(f"\nCharing Cross tours found: {len(tours)}")

        for title, url in tours:
            await polite_delay()
            try:
                reviews = await scrape_tour_reviews(page, title, url)
                counts[title] = len(reviews)
                all_reviews.extend(reviews)
            except Exception as exc:
                print(f"  Skipping tour after repeated failures: {exc}")
                counts[title] = -1  # listed, but not scraped
                errors.append(f"{title}: could not be scraped")

        await browser.close()
    return all_reviews, counts, errors


async def main() -> None:
    print("=" * 60)
    print("GuruWalk -- Charing Cross Review Scraper")
    print("=" * 60)

    existing = load_existing_reviews()
    keys = existing_keys(existing)
    print(f"Existing reviews on file: {len(existing)}")

    reviews, counts, errors = await scrape()

    bad_dates = find_bad_dates(reviews)
    failures, warnings = find_tour_problems(PLATFORM, counts, existing)
    failures += errors + bad_dates
    report_problems(failures, warnings)
    if bad_dates:
        print("\nFAIL: unusable dates, nothing was saved.")
        sys.exit(1)

    seen = SeenReviews(existing)
    new_count = 0
    for r in reviews:
        if r not in seen and save_review(r, keys):
            new_count += 1
        seen.add(r)
    print("\n--- Summary ---")
    print(f"  Reviews scraped: {len(reviews)}")
    print(f"  New reviews saved: {new_count}")
    print(f"  Duplicates skipped: {len(reviews) - new_count}")
    if failures:
        print("\nFAIL: some tours were not scraped (the good reviews were saved).")
        sys.exit(1)
    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
