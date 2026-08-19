"""
Google Maps Business Scraper - Lowest-Rating-Sort version
=============================================================

Kya karta hai:
1. "input.txt" se businesses (Query/Name/Rating/Link blocks) parhta hai.
2. 5-star rating wali businesses ko REMOVE kar deta hai.
3. Baqi bachi businesses ko queue mein daal deta hai.
4. 3 browsers ek sath launch hote hain, har browser ke andar 5 tabs
   parallel chalte hain (max 15 businesses ek waqt processing).
5. Har business ke liye:
     - Phone / Website nikalta hai
     - Agar website mile, uspar se Email dhoondhta hai
     - Reviews tab open karta hai
     - Sort button click karta hai -> "Lowest rating" option click karta hai
       (is se saari reviews lowest-rating-first order mein aa jati hain)
     - Panel ko scroll karta hai taake zyada reviews load hon
     - Jab tak rating <= 3 milti rahe, unko collect karta raha hai
     - Jaise hi koi review rating > 3 mile (ya scroll khatam ho jaye),
       ruk jata hai - kyunke ascending sort mein uske baad sab reviews
       already >3 hongi
6. Agar kam-se-kam 1 review rating <=3 mili, business FINAL result mein
   jati hai, sath us ki saari <=3 wali reviews (rating + date + text
   snippet) bhi likhi jati hain.
7. Final result "final_result.txt" mein likha jata hai.

REQUIREMENTS (apne computer par):
    pip install playwright
    playwright install chromium

USAGE:
    python scrape_businesses.py

NOTE:
Google Maps apna HTML structure kabhi kabhi change karta hai. Selectors
mein multiple fallback options rakhe gaye hain, lekin agar phir bhi kaam
na kare to selectors dobara "Inspect Element" se check karne padenge.
"""

import re
import asyncio
from dataclasses import dataclass, field
from typing import Optional

from playwright.async_api import async_playwright, TimeoutError as PWTimeout


# -----------------------------------------------------------------------
# CONFIG
# -----------------------------------------------------------------------
BROWSERS_COUNT = 3          # kitne browsers ek sath open hon ge
TABS_PER_BROWSER = 5        # har browser ke andar kitne tabs parallel chalen ge
RATING_CEILING = 3          # is se kam/barabar rating wali reviews chahiye
RECENT_DAYS_WINDOW = 31      # sirf itne din pehle tak ki reviews chahiye (~1 month)
NAVIGATION_DELAY_SECONDS = 2
PAGE_GOTO_TIMEOUT_MS = 60000
MAX_RETRIES_PER_BUSINESS = 2
MAX_SCROLL_ATTEMPTS = 20    # kitni dafa scroll try karna hai reviews load karne ke liye
HEADLESS = True             # False karo taake browser dikhe (debugging ke liye)
INPUT_FILE = "input.txt"
OUTPUT_FILE = "final_result.txt"

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")


def load_businesses_from_file(filepath: str) -> list[dict]:
    """
    input.txt format (blocks '---' se separate):

        Query: auto mechanic in Slough
        Name: The Swallow Motor Co
        Rating: 4.7
        Link: https://www.google.com/maps/place/...
        ------------------------------------------------------------
        ...
    """
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()

    blocks = re.split(r"-{5,}", content)
    businesses = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue

        name_match = re.search(r"Name:\s*(.+)", block)
        rating_match = re.search(r"Rating:\s*([\d.]+)", block)
        link_match = re.search(r"Link:\s*(\S+)", block)

        if not (name_match and rating_match and link_match):
            print(f"Warning: block skip kiya (Name/Rating/Link missing):\n{block[:100]}...")
            continue

        businesses.append({
            "name": name_match.group(1).strip(),
            "rating": float(rating_match.group(1)),
            "link": link_match.group(1).strip(),
        })

    return businesses


def parse_relative_review_date_to_days(text: str) -> Optional[int]:
    """
    Google review dates aise dikhte hain: 'a day ago', '2 weeks ago',
    'a month ago', '3 months ago' etc. Ye "kitne din pehle" (integer)
    return karta hai.
    """
    text = text.lower().strip()

    if "hour" in text or "minute" in text or "today" in text or "just now" in text:
        return 0
    if "yesterday" in text:
        return 1

    match = re.search(r"(\d+|a|an)\s+(day|week|month|year)s?\s+ago", text)
    if not match:
        return None

    qty_raw, unit = match.groups()
    qty = 1 if qty_raw in ("a", "an") else int(qty_raw)

    if unit == "day":
        return qty
    if unit == "week":
        return qty * 7
    if unit == "month":
        return qty * 30
    if unit == "year":
        return qty * 365
    return None


@dataclass
class ReviewInfo:
    rating: int
    date_text: str
    snippet: str
    review_link: str = ""
    reviewer_link: str = ""


@dataclass
class BusinessResult:
    name: str
    rating: float
    link: str
    phone: Optional[str] = None
    website: Optional[str] = None
    email: Optional[str] = None
    low_rating_reviews: list = field(default_factory=list)  # list[ReviewInfo]
    passes_filter: bool = False


async def handle_cookie_consent(page):
    """Google ka cookie-consent screen aaye to "Accept all" jaisa button click kar deta hai."""
    try:
        if "consent.google.com" in page.url:
            for text in ["Accept all", "I agree", "Accept", "Reject all"]:
                btn = page.locator(f'button:has-text("{text}")').first
                if await btn.count() > 0:
                    await btn.click(timeout=5000)
                    await page.wait_for_load_state("domcontentloaded", timeout=15000)
                    return
    except Exception:
        pass


async def extract_contact_info(page) -> dict:
    """Business ke Google Maps page se phone/website nikalta hai."""
    info = {"phone": None, "website": None}

    try:
        phone_el = await page.query_selector('[data-item-id^="phone"]')
        if phone_el:
            label = await phone_el.get_attribute("aria-label")
            info["phone"] = label or (await phone_el.inner_text())
    except Exception:
        pass

    try:
        site_el = await page.query_selector('[data-item-id="authority"]')
        if site_el:
            href = await site_el.get_attribute("href")
            info["website"] = href or (await site_el.inner_text())
    except Exception:
        pass

    return info


async def find_email_on_website(context, website_url: str) -> Optional[str]:
    """Website open karke email dhoondhta hai (mailto: ya plain text pattern)."""
    if not website_url:
        return None

    candidate_paths = ["", "contact", "contact-us", "about", "about-us"]
    page = await context.new_page()
    found_email = None

    try:
        for path in candidate_paths:
            url = website_url.rstrip("/") + ("/" + path if path else "")
            try:
                await page.goto(url, timeout=15000, wait_until="domcontentloaded")
            except Exception:
                continue

            html = await page.content()

            mailto_match = re.search(r'mailto:([^"\'>?]+)', html)
            if mailto_match:
                found_email = mailto_match.group(1)
                break

            text_match = EMAIL_REGEX.search(html)
            if text_match:
                found_email = text_match.group(0)
                break
    finally:
        await page.close()

    return found_email


async def open_reviews_sorted_by_lowest(page):
    """
    Reviews tab open karta hai, Sort button click karta hai, phir
    "Lowest rating" option select karta hai.
    """
    # --- Reviews tab open karo ---
    reviews_tab_selectors = [
        'button[aria-label*="Reviews"]',
        'button[role="tab"]:has-text("Reviews")',
        'div[role="tab"]:has-text("Reviews")',
        'button[jsaction*="reviewChart"]',
    ]
    for sel in reviews_tab_selectors:
        try:
            tab = await page.query_selector(sel)
            if tab:
                await tab.click()
                await asyncio.sleep(2)
                break
        except Exception:
            continue

    # --- Sort button click karo ---
    sort_button_selectors = [
        'button[aria-label*="Sort"]',
        'button[data-value="Sort"]',
        'button:has-text("Sort")',
    ]
    sort_clicked = False
    for sel in sort_button_selectors:
        try:
            sort_button = await page.query_selector(sel)
            if sort_button:
                await sort_button.click()
                await asyncio.sleep(1)
                sort_clicked = True
                break
        except Exception:
            continue

    if not sort_clicked:
        return

    # --- "Lowest rating" option click karo ---
    lowest_option_selectors = [
        'div[role="menuitemradio"]:has-text("Lowest rating")',
        'li:has-text("Lowest rating")',
        'div:has-text("Lowest rating")[role="menuitemradio"]',
    ]
    for sel in lowest_option_selectors:
        try:
            opt = await page.query_selector(sel)
            if opt:
                await opt.click()
                await asyncio.sleep(2)
                return
        except Exception:
            continue


def get_review_block_selector_candidates():
    return [
        'div.jftiEf',
        'div[data-review-id]',
        'div[jsaction*="review"]',
        'div.jJc9Ad',
    ]


async def extract_rating_from_block(block) -> Optional[int]:
    rating_el = await block.query_selector('span.kvMYJc')
    if not rating_el:
        rating_el = await block.query_selector('span[role="img"][aria-label*="star"]')
    if not rating_el:
        rating_el = await block.query_selector('span[aria-label*="stars"]')
    if not rating_el:
        rating_el = await block.query_selector('[aria-label*="star"]')
    if not rating_el:
        return None

    label = (await rating_el.get_attribute("aria-label")) or ""
    match = re.search(r"(\d+)", label)
    if not match:
        return None
    return int(match.group(1))


async def extract_date_from_block(block) -> str:
    date_el = await block.query_selector('span.rsqaWe')
    if not date_el:
        date_el = await block.query_selector('span[class*="date"]')
    if not date_el:
        spans = await block.query_selector_all('span')
        for s in spans:
            txt = (await s.inner_text()).strip().lower()
            if "ago" in txt:
                date_el = s
                break
    if not date_el:
        return ""
    return (await date_el.inner_text()).strip()


async def extract_text_from_block(block) -> str:
    text_el = await block.query_selector('span.wiI7pd')
    if not text_el:
        return ""
    try:
        text = await text_el.inner_text()
        return text.strip().replace("\n", " ")[:200]  # snippet, zyada lamba na ho
    except Exception:
        return ""


async def extract_reviewer_link_from_block(block) -> str:
    """
    Reviewer ke profile ka link (agar block ke andar koi <a href> mile) -
    ye us review ka apna link NAHI hai, sirf reviewer ke profile ka hai.
    """
    try:
        a_el = await block.query_selector('a[href]')
        if a_el:
            href = await a_el.get_attribute("href")
            return href or ""
    except Exception:
        pass
    return ""


async def extract_review_permalink(page, block) -> str:
    """
    Us specific review ka apna direct link nikalta hai - Google Maps mein
    ye sirf review ke 3-dot ("More options") menu ke andar "Copy link to
    review" option se milta hai, jo link ko clipboard mein copy kar deta
    hai. Hum menu click karte hain, "Copy link" click karte hain, phir
    clipboard se link read karte hain.
    """
    more_btn_selectors = [
        'button[aria-label^="Actions for"][aria-label*="review"]',
        'button[aria-label*="More"]',
        'button[jsaction*="pane.review.moreReview"]',
        'button[data-value="More"]',
    ]
    more_btn = None
    for sel in more_btn_selectors:
        more_btn = await block.query_selector(sel)
        if more_btn:
            break

    if not more_btn:
        return await extract_review_share_link(page, block)

    try:
        await more_btn.scroll_into_view_if_needed(timeout=5000)
        await more_btn.click(force=True)
        await asyncio.sleep(0.6)

        copy_link_selectors = [
            '[role="menuitem"]:has-text("Copy link")',
            '[role="menuitem"]:has-text("Copy link to review")',
            '[role="menuitemradio"]:has-text("Copy link")',
            'li:has-text("Copy link")',
            'div:has-text("Copy link to review")',
            'div:has-text("Copy link")',
        ]
        copy_link_item = None
        for sel in copy_link_selectors:
            copy_link_item = await page.query_selector(sel)
            if copy_link_item:
                break

        if not copy_link_item:
            await page.keyboard.press("Escape")
            return await extract_review_share_link(page, block)

        await copy_link_item.click()
        await asyncio.sleep(0.4)

        link = await page.evaluate("navigator.clipboard.readText()")
        if link:
            return link
    except Exception:
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        return await extract_review_share_link(page, block)

    return ""


async def extract_review_share_link(page, block) -> str:
    """Review ke Share dialog se Google ka real permalink read karta hai."""
    try:
        # Current Google Maps flow: review actions -> Share review -> Copy Link.
        action_button = await block.query_selector('button[aria-label^="Actions for"]')
        if action_button:
            await action_button.scroll_into_view_if_needed(timeout=5000)
            await action_button.click(force=True)
            await asyncio.sleep(0.4)

        share_review = page.locator(
            '[role="menuitemradio"]:has-text("Share review"), '
            '[role="menuitem"]:has-text("Share review")'
        ).last
        if await share_review.count() > 0:
            await share_review.click(force=True)
        else:
            share_button = await block.query_selector('button[aria-label*="Share"]')
            if not share_button:
                return ""
            await share_button.scroll_into_view_if_needed(timeout=5000)
            await share_button.click(force=True)
        await asyncio.sleep(0.6)

        copy_button = page.locator(
            '[role="dialog"] button:has-text("Copy Link"), '
            'button:has-text("Copy Link")'
        ).last
        if await copy_button.count() > 0:
            await copy_button.click(force=True)
            await asyncio.sleep(0.4)
            link = await page.evaluate("navigator.clipboard.readText()")
            if link and ("goo.gl" in link or "google.com/maps" in link):
                await page.keyboard.press("Escape")
                return link

        for selector in [
            'input[type="text"]',
            'input[aria-label*="link"]',
            'textarea',
        ]:
            field = await page.query_selector(selector)
            if field:
                value = await field.input_value()
                if value and "google.com/maps" in value:
                    await page.keyboard.press("Escape")
                    return value

        for selector in ['a[href*="google.com/maps"]', '[role="dialog"] a[href]']:
            link_el = await page.query_selector(selector)
            if link_el:
                href = await link_el.get_attribute("href")
                if href and "google.com/maps" in href:
                    await page.keyboard.press("Escape")
                    return href
    except Exception:
        pass

    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass
    return ""


async def collect_low_rating_reviews(page) -> list:
    """
    Reviews ko (pehle se Lowest-rating-sorted) scroll karke collect karta
    hai. Jaise hi koi review rating > RATING_CEILING mile, ruk jata hai
    (kyunke ascending order mein uske aage sab already >ceiling hongi).

    Scroll ke liye generic container dhoondhne ke bajaye, last loaded
    review ko "scroll into view" karte hain - browser khud sahi
    scrollable ancestor dhoondh leta hai, ye zyada reliable hai.
    """
    review_block_selectors = get_review_block_selector_candidates()

    # Pehle review blocks ke render hone ka wait karo (sort/click ke baad
    # DOM update hone mein thoda waqt lagta hai)
    for sel in review_block_selectors:
        try:
            await page.wait_for_selector(sel, timeout=8000)
            break
        except Exception:
            continue

    collected: list[ReviewInfo] = []
    prev_block_count = -1

    for attempt in range(MAX_SCROLL_ATTEMPTS):
        review_blocks = []
        for sel in review_block_selectors:
            review_blocks = await page.query_selector_all(sel)
            if review_blocks:
                break

        boundary_found = False
        temp_collected: list[ReviewInfo] = []

        for block in review_blocks:
            rating_val = await extract_rating_from_block(block)
            if rating_val is None:
                continue

            if rating_val <= RATING_CEILING:
                date_text = await extract_date_from_block(block)
                days_ago = parse_relative_review_date_to_days(date_text)

                # Sirf 1-month (31 din) ke andar wali reviews chahiye.
                # Agar date parse na ho paye to safe side lete hue skip
                # kar dete hain (include nahi karte).
                if days_ago is not None and days_ago <= RECENT_DAYS_WINDOW:
                    snippet = await extract_text_from_block(block)
                    reviewer_link = await extract_reviewer_link_from_block(block)
                    review_link = await extract_review_permalink(page, block)
                    temp_collected.append(ReviewInfo(
                        rating=rating_val,
                        date_text=date_text,
                        snippet=snippet,
                        review_link=review_link,
                        reviewer_link=reviewer_link,
                    ))
            else:
                boundary_found = True
                break

        collected = temp_collected

        if boundary_found:
            print(f"    -> Boundary review (>{RATING_CEILING} star) mil gaya, scroll rok diya.")
            break

        current_block_count = len(review_blocks)
        if current_block_count == prev_block_count:
            print(f"    -> Aur reviews load nahi hui, scroll rok diya (total blocks: {current_block_count}).")
            break
        prev_block_count = current_block_count

        # Last loaded review ko view mein scroll karo - is se container
        # khud-ba-khud scroll ho jata hai bina exact selector jane.
        if review_blocks:
            try:
                await review_blocks[-1].scroll_into_view_if_needed(timeout=5000)
            except Exception:
                pass
            # Extra nudge: mouse wheel bhi try karo, kuch panels ismein
            # better respond karte hain
            try:
                await page.mouse.wheel(0, 1200)
            except Exception:
                pass

        await asyncio.sleep(1.8)

    return collected


async def process_single_business(context, biz: dict, browser_id: int, tab_id: int) -> BusinessResult:
    """Ek business ko ek tab mein process karta hai (retry ke sath)."""
    result = BusinessResult(name=biz["name"], rating=biz["rating"], link=biz["link"])
    print(f"[Browser {browser_id} | Tab {tab_id}] Processing: {biz['name']}")

    last_error = None

    for attempt in range(1, MAX_RETRIES_PER_BUSINESS + 1):
        page = await context.new_page()
        try:
            await page.goto(biz["link"], timeout=PAGE_GOTO_TIMEOUT_MS, wait_until="domcontentloaded")

            await handle_cookie_consent(page)

            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass

            await asyncio.sleep(NAVIGATION_DELAY_SECONDS)

            contact = await extract_contact_info(page)
            result.phone = contact["phone"]
            result.website = contact["website"]

            if result.website:
                result.email = await find_email_on_website(context, result.website)

            await open_reviews_sorted_by_lowest(page)
            low_reviews = await collect_low_rating_reviews(page)
            result.low_rating_reviews = low_reviews
            result.passes_filter = len(low_reviews) > 0

            last_error = None
            break

        except Exception as e:
            last_error = e
            print(f"[Browser {browser_id} | Tab {tab_id}] Attempt {attempt} failed on {biz['name']}: {e}")
        finally:
            await page.close()

    if last_error:
        print(f"[Browser {browser_id} | Tab {tab_id}] FINAL ERROR on {biz['name']} "
              f"after {MAX_RETRIES_PER_BUSINESS} attempts: {last_error}")

    print(f"[Browser {browser_id} | Tab {tab_id}] Done: {biz['name']} "
          f"(passes_filter={result.passes_filter}, low_reviews_count={len(result.low_rating_reviews)})")
    print(f"    -> Phone: {result.phone}")
    print(f"    -> Website: {result.website}")
    print(f"    -> Email: {result.email}")
    return result


async def tab_worker(context, queue: asyncio.Queue, browser_id: int, tab_id: int, results: list):
    while True:
        try:
            biz = queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        result = await process_single_business(context, biz, browser_id, tab_id)
        results.append(result)
        queue.task_done()


async def browser_worker(playwright, queue: asyncio.Queue, browser_id: int, results: list):
    browser = await playwright.chromium.launch(headless=HEADLESS)
    context = await browser.new_context(
        locale="en-GB",
        timezone_id="Europe/London",
        permissions=["clipboard-read", "clipboard-write"],
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
    )

    tab_tasks = [
        tab_worker(context, queue, browser_id, tab_id, results)
        for tab_id in range(1, TABS_PER_BROWSER + 1)
    ]
    await asyncio.gather(*tab_tasks)

    await context.close()
    await browser.close()


def write_final_result(results: list):
    final_results = [r for r in results if r.passes_filter]

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        if not final_results:
            f.write("Koi bhi business filter criteria pura nahi karti.\n")
        for r in final_results:
            f.write(f"Name: {r.name}\n")
            f.write(f"Rating: {r.rating}\n")
            f.write(f"Phone: {r.phone or 'N/A'}\n")
            f.write(f"Website: {r.website or 'N/A'}\n")
            f.write(f"Email: {r.email or 'N/A'}\n")
            f.write(f"Low rating (<= {RATING_CEILING} star, last {RECENT_DAYS_WINDOW} days) reviews count: {len(r.low_rating_reviews)}\n")
            for i, review in enumerate(r.low_rating_reviews, start=1):
                f.write(f"  {i}. Rating: {review.rating} star | Date: {review.date_text} | \"{review.snippet}\"\n")
                f.write(f"     Review link: {review.review_link or 'N/A'}\n")
                f.write(f"     Reviewer link: {review.reviewer_link or 'N/A'}\n")
            f.write(f"Link: {r.link}\n")
            f.write("-" * 60 + "\n")

    print(f"\nDone. {len(final_results)} / {len(results)} businesses "
          f"'{OUTPUT_FILE}' mein likhi gayin.")


async def main():
    all_businesses = load_businesses_from_file(INPUT_FILE)
    print(f"'{INPUT_FILE}' se {len(all_businesses)} businesses parhi gayin.")

    filtered_businesses = [b for b in all_businesses if b["rating"] < 5.0]
    print(f"5-star hatane ke baad {len(filtered_businesses)} businesses bachi hain.")
    print(f"{BROWSERS_COUNT} browsers x {TABS_PER_BROWSER} tabs = "
          f"{BROWSERS_COUNT * TABS_PER_BROWSER} max parallel processing.\n")

    queue: asyncio.Queue = asyncio.Queue()
    for b in filtered_businesses:
        queue.put_nowait(b)

    results: list[BusinessResult] = []

    async with async_playwright() as p:
        browser_tasks = [
            browser_worker(p, queue, browser_id, results)
            for browser_id in range(1, BROWSERS_COUNT + 1)
        ]
        await asyncio.gather(*browser_tasks)

    write_final_result(results)


if __name__ == "__main__":
    asyncio.run(main())