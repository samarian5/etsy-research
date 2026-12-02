#!/usr/bin/env python3
"""
Etsy keyword crawler — SeleniumBase CDP mode, headed under Xvfb.

Design decisions live in docs/adr/:
  0001  engine: sb_cdp.Chrome, warm persistent profile, concurrency 1
  0003  output shape: one occurrence row per (keyword, listing) carrying its snapshot

Runs inside GitHub Actions (ubuntu-latest + Xvfb). Never run two of these at once.

Output (written under --out):
  results.jsonl          one JSON object per occurrence, snapshot embedded
  payloads/<id>.json.gz   embedded page data per listing, for re-parsing
  html/<page>.html.gz     first N result pages, only until selectors are proven
  run.json               run metadata + counters + warnings

Usage:
  python crawler/etsy_crawl.py --keyword "t-shirt" --depth 20 --run-id 12345 --out out/
"""
from __future__ import annotations

import argparse
import faulthandler
import datetime as _dt
import gzip
import json
import os
import random
import re
import sys
import threading
import time
import traceback
from bs4 import BeautifulSoup
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlparse, parse_qs

SEARCH_URL = "https://www.etsy.com/search?q={q}&explicit=1&page={page}{extra}"

# Etsy has no public "bestseller" API, but the search page accepts the same filter
# the UI writes into its own URL. Star Seller is `shop_rel=star_seller`; the
# semantic sibling for bestsellers is `shop_rel=best_seller` — the trick from the
# design-research method: filter to proven sellers, then study what they sell.
FILTERS = {"none": "", "best": "&shop_rel=best_seller"}
LISTING_RE = re.compile(r"/listing/(\d+)")

# ────────────────────────────── small parsers ────────────────────────────────


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_money(text: str | None) -> float | None:
    """'$18.00' / 'US$18.00' / '18,00 €' -> float. Returns None if nothing numeric."""
    if not text:
        return None
    cleaned = re.sub(r"[^\d.,]", "", text)
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        # 1.234,56 -> 1234.56 ; 1,234.56 -> 1234.56
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        head, _, tail = cleaned.rpartition(",")
        if head and len(tail) in (1, 2):
            cleaned = head.replace(".", "") + "." + tail      # 18,00 -> 18.00
        else:
            cleaned = cleaned.replace(",", "")                # 1,234 -> 1234
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_count(text: str | None) -> int | None:
    """'1,234' -> 1234, '1.2k' -> 1200, '3K' -> 3000, '1.2m' -> 1200000."""
    if not text:
        return None
    m = re.search(r"([\d][\d.,]*)\s*([kKmM])?", text)
    if not m:
        return None
    raw, suffix = m.group(1), (m.group(2) or "").lower()
    raw = raw.replace(",", "")
    try:
        val = float(raw)
    except ValueError:
        return None
    if suffix == "k":
        val *= 1_000
    elif suffix == "m":
        val *= 1_000_000
    return int(round(val))


def first_number(patterns: list[str], text: str) -> int | None:
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            return parse_count(m.group(1))
    return None


# ──────────────────────────── block detection ───────────────────────────────


def looks_blocked(title: str, html: str) -> bool:
    """DataDome / interstitial detection. Conservative: only clear signals."""
    t = (title or "").lower()
    if "just a moment" in t or "access denied" in t or "are you a human" in t:
        return True
    if "datadome" in html[:200000].lower() and "captcha" in html[:200000].lower():
        return True
    # An Etsy search page always carries listing links; none at all is suspicious.
    if "etsy.com" in (title or "").lower() and "/listing/" not in html:
        return True
    return False


def human_delay(lo: float = 1.5, hi: float = 3.0) -> None:
    time.sleep(random.uniform(lo, hi))


# ──────────────────────────── search-page parsing ───────────────────────────

CARD_SELECTORS = [
    "div.v2-listing-card__info",       # verified in mdmintz/undetected-testing raw_cdp_etsy.py
    "div[data-listing-id]",
    "li.wt-list-unstyled div[data-palette-listing-image]",
]


def extract_cards(soup, page_no: int) -> list[dict]:
    """Return [{listing_id, url, title, price_text, position}] for one results page."""
    cards: list[dict] = []
    seen: set[str] = set()

    # Strategy 1: anchor scan — most robust against class renames.
    for a in soup.find_all("a", href=True):
        m = LISTING_RE.search(a["href"])
        if not m:
            continue
        lid = m.group(1)
        if lid in seen:
            continue
        seen.add(lid)
        cards.append({
            "listing_id": lid,
            "url": f"https://www.etsy.com/listing/{lid}/",
            "title": " ".join((a.get("title") or a.get_text(" ", strip=True))[:300].split()),
            "price_text": None,
            "position": len(cards) + 1,
            "page": page_no,
            "is_ad": None,
        })

    # Strategy 2: enrich from the known card containers (price/title per card).
    enriched = 0
    for sel in CARD_SELECTORS:
        for node in soup.select(sel):
            lid = None
            parent = node.find_parent(lambda t: t.name and t.get("data-listing-id"))
            if parent and parent.get("data-listing-id"):
                lid = parent["data-listing-id"]
            if not lid:
                a = node.find("a", href=LISTING_RE)
                if a:
                    lid = LISTING_RE.search(a["href"]).group(1)
            if not lid:
                continue
            for card in cards:
                if card["listing_id"] != lid:
                    continue
                title_node = node.select_one("h3") or node.select_one("[data-listing-card-title]")
                price_node = node.select_one("span.currency-value") or node.select_one(
                    "div.n-listing-card__price")
                if title_node:
                    t = " ".join(title_node.get_text(" ", strip=True).split())
                    if t and len(t) > len(card["title"]) - 1:
                        card["title"] = t[:300]
                if price_node:
                    card["price_text"] = " ".join(price_node.get_text(" ", strip=True).split())[:80]
                enriched += 1
        if enriched:
            break

    # Strategy 3: the sponsored label. Paid slots sit inside the organic list, so
    # "my listing is #4 for this keyword" is only true if #1-#3 were not ads.
    by_id = {c["listing_id"]: c for c in cards}
    for node in soup.select("[data-listing-id]"):
        card = by_id.get(node.get("data-listing-id"))
        if not card or card.get("is_ad") is not None or node.find("h3") is None:
            continue
        card["is_ad"] = bool(node.find(string=re.compile(r"^\s*Ad\s*$")))
    return cards


# ─────────────────────────── detail-page parsing ────────────────────────────


def _find_json_ld(soup) -> dict | None:
    import json as _json
    best = None
    for tag in soup.find_all("script", {"type": "application/ld+json"}):
        try:
            data = _json.loads(tag.string or "")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("@type") in ("Product", "IndividualProduct"):
                return item
            if isinstance(item.get("@graph"), list):
                for g in item["@graph"]:
                    if isinstance(g, dict) and g.get("@type") in ("Product", "IndividualProduct"):
                        best = g
    return best


def _breadcrumb_path(soup) -> str | None:
    """Etsy ships a BreadcrumbList JSON-LD block; join the names into one path."""
    import json as _json
    for tag in soup.find_all("script", {"type": "application/ld+json"}):
        raw = tag.string or ""
        if "BreadcrumbList" not in raw:
            continue
        try:
            data = _json.loads(raw)
        except Exception:
            continue
        items = data.get("itemListElement") if isinstance(data, dict) else None
        if not isinstance(items, list):
            continue
        names = []
        for it in sorted(items, key=lambda x: x.get("position", 0) if isinstance(x, dict) else 0):
            if not isinstance(it, dict):
                continue
            item = it.get("item")
            name = it.get("name") or (item.get("name") if isinstance(item, dict) else item)
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        if names:
            return " > ".join(names)[:400]
    return None


def _ld_product(soup) -> dict:
    """The Product block of Etsy's JSON-LD (pages ship Product + VideoObject + Breadcrumb)."""
    if not soup:
        return {}
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            d = json.loads(sc.string or "{}")
        except Exception:                                  # noqa: BLE001
            continue
        for it in (d if isinstance(d, list) else [d]):
            if isinstance(it, dict) and it.get("@type") == "Product":
                return it
    return {}


def scoped_badges(soup) -> dict:
    """Badges read from their element, never from the page text.

    Etsy prints the Star Seller *explainer* ("Star Sellers have an outstanding
    track record…") on listing pages, and labels related cards "Bestseller", so a
    whole-page regex reports badges that the listing does not have — the old code
    put 44% of all listings in "star seller".

    Verified against saved pages: the real badges are
      bestseller   <div id="bestseller"><clg-signal><clg-icon name="bestseller">
      star seller  <p class="wt-text-title-01">Star Seller</p>, outside any popover
    """
    out = {"is_bestseller": False, "is_star_seller": False}
    if not soup:
        return out
    if soup.select_one("div#bestseller clg-icon[name='bestseller']"):
        out["is_bestseller"] = True
    for p in soup.select("p.wt-text-title-01"):
        if "star seller" in p.get_text(" ", strip=True).lower():
            in_tooltip = (p.find_parent("clg-popover") is not None
                          or p.find_parent(class_="clg-popover") is not None)
            if not in_tooltip:
                out["is_star_seller"] = True
                break
    return out


def extract_related(soup, keyword: str, limit: int = 24) -> list[str]:
    """The "related searches" chips Etsy prints with the results.

    Free keyword research: the market naming its own adjacent niches, on a page
    that has already been downloaded. Pagination links are filtered out.
    """
    out: list[str] = []
    if not soup:
        return out
    kw = (keyword or "").strip().lower()
    for a in soup.select('a[href*="search?q="]'):
        t = " ".join(a.get_text(" ", strip=True).split())
        if not t or t.isdigit() or t.lower() in {"next", "previous", "back"}:
            continue
        if len(t) > 60 or t.lower() == kw or t in out:
            continue
        out.append(t)
        if len(out) >= limit:
            break
    return out



# ---------------------------------------------------------------------------
# Arrival window. Etsy prints dates ("Arrives Dec 5 - Dec 10"), not day counts,
# and its JSON-LD carries deliveryTime on only a small minority of listings. The
# dated range is the one delivery figure that is on essentially every page, so it
# is parsed here and converted to days-from-today.
# ---------------------------------------------------------------------------
_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_ARRIVAL = re.compile(
    r"(?:arrives?|arriving|delivery|deliver|estimated arrival)"
    r"(?:\s+by|\s+on|\s+in)?[^A-Za-z0-9]{0,6}"
    r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?"
    r"(?:(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+)?(\d{1,2})"
    r"(?:\s*(?:-|\u2013|\u2014|to)\s*"
    r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?"
    r"(?:(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+)?(\d{1,2}))?",
    re.I,
)


def _mkdate(today: _dt.date, mon: str, day: int) -> _dt.date | None:
    m = _MONTHS.get((mon or "")[:3].lower())
    if not m:
        return None
    for year in (today.year, today.year + 1):
        try:
            d = _dt.date(year, m, day)
        except ValueError:
            return None
        if (d - today).days >= -5:
            return d
    return None


def arrival_window(text: str, today: _dt.date | None = None) -> dict:
    """'Arrives Dec 5 - Dec 10' -> {'delivery_min_days': n, 'delivery_max_days': m}."""
    today = today or _dt.date.today()
    for m in _ARRIVAL.finditer(text or ""):
        d1 = int(m.group(2))
        start = _mkdate(today, m.group(1), d1) if m.group(1) else None
        if start is None:
            continue
        end = _mkdate(today, m.group(3) or m.group(1), int(m.group(4))) if m.group(4) else start
        if end is None or end < start:
            end = start
        lo, hi = (start - today).days, (end - today).days
        if -2 <= lo <= 90 and 0 <= hi <= 120:
            return {"delivery_min_days": max(0, lo), "delivery_max_days": hi}
    return {}


def extract_detail(html: str, soup, url: str) -> dict:
    """Layered extraction: JSON-LD -> embedded state -> DOM text. Records which fired."""
    out: dict = {
        "title": None, "price_usd": None, "price_original_usd": None,
        "price_min_usd": None, "price_max_usd": None, "is_on_sale": None,
        "discount_pct": None,
        "is_range": None, "currency": None, "favorites": None,
        "listing_review_count": None, "listing_rating": None,
        "shop_review_count": None, "shop_rating": None, "shop_name": None,
        "shop_url": None, "is_bestseller": None, "is_star_seller": None,
        "free_shipping": None, "variation_count": None, "images_count": None,
        "listing_date": None, "availability": None, "quantity": None,
        "shipping_origin": None,
        "delivery_min_days": None,
        "delivery_max_days": None,
        "processing_min_days": None,
        "processing_max_days": None,
        "category_path": None, "description": None, "description_html": None,
        "thumbnail_url": None, "gallery": None, "carts": None, "bought_24h": None,
        "extraction": {"jsonld": False, "embedded": False, "dom": False, "warnings": []},
    }
    ex = out["extraction"]

    # 1) JSON-LD
    ld = _find_json_ld(soup)
    if ld:
        ex["jsonld"] = True
        out["title"] = (ld.get("name") or "").strip() or out["title"]
        offers = ld.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if isinstance(offers, dict):
            out["price_usd"] = parse_money(str(offers.get("price"))) if offers.get("price") else None
            out["currency"] = offers.get("priceCurrency")
        agg = ld.get("aggregateRating") or {}
        if isinstance(agg, dict):
            out["listing_rating"] = float(agg.get("ratingValue")) if agg.get("ratingValue") else None
            out["listing_review_count"] = parse_count(str(agg.get("reviewCount"))) \
                if agg.get("reviewCount") else None
        desc = ld.get("description")
        if desc:
            out["description"] = " ".join(str(desc).split())[:20000]
        img = ld.get("image")
        # The whole gallery, not just the cover: the cover is a lifestyle mockup,
        # while one of the next few images is the flat artwork the DNA pass reads.
        if isinstance(img, list) and img:
            out["images_count"] = len(img)
            urls = []
            for it in img:
                u = it.get("contentURL") or it.get("url") if isinstance(it, dict) else it
                if isinstance(u, str) and u.startswith("http"):
                    urls.append(u.replace("\\/", "/"))
            if urls:
                out["gallery"] = urls[:10]
            img = img[0]
        if isinstance(img, dict):                      # Etsy ships ImageObject{"contentURL": ...}
            img = img.get("contentURL") or img.get("url")
        if isinstance(img, str):
            out["thumbnail_url"] = img

        # JSON-LD extras that the DOM only shows indirectly.
        off = ld.get("offers") or {}
        if isinstance(off, list):
            off = off[0] if off else {}
        if isinstance(off, dict):
            av = off.get("availability")
            if av:
                out["availability"] = str(av).rsplit("/", 1)[-1]
            if off.get("eligibleQuantity") is not None:
                try:
                    out["quantity"] = int(str(off["eligibleQuantity"]).split(".")[0])
                except ValueError:
                    pass
            ship = off.get("shippingDetails") or {}
            if isinstance(ship, list):
                ship = ship[0] if ship else {}
            if isinstance(ship, dict):
                origin = ship.get("shippingOrigin") or {}
                if isinstance(origin, dict):
                    bits = [origin.get("addressRegion"), origin.get("addressCountry")]
                    out["shipping_origin"] = "/".join(b for b in bits if b) or None

                # Etsy's own delivery estimate, as schema.org spells it:
                #   deliveryTime: {handlingTime: {...}, transitTime: {...}}
                # Each window is {minValue, maxValue, unitCode}. Days are the unit that
                # matters; HOUR units are rounded up so a 72-hour window reads as 3 days.
                dt = ship.get("deliveryTime") or {}
                if isinstance(dt, dict):
                    for key, lo_k, hi_k in (("handlingTime", "processing_min_days", "processing_max_days"),
                                            ("transitTime", "delivery_min_days", "delivery_max_days")):
                        win = dt.get(key) or {}
                        if not isinstance(win, dict):
                            continue
                        unit = str(win.get("unitCode") or "DAY").upper()
                        for src_k, dst_k in (("minValue", lo_k), ("maxValue", hi_k)):
                            v = win.get(src_k)
                            if v is None:
                                continue
                            try:
                                v = float(v)
                            except (TypeError, ValueError):
                                continue
                            days = int(-(-v // 24)) if unit.startswith("HOUR") else int(-(-v // 1))
                            if 0 <= days <= 120:
                                out[dst_k] = days

    # 2) Embedded state (Etsy ships a big JSON blob; keys survive markup redesigns)
    embedded_patterns = {
        "favorites": [r'"num_favorers"\s*:\s*(\d+)', r'"favorers_count"\s*:\s*(\d+)'],
        "listing_review_count": [r'"review_count"\s*:\s*(\d+)'],
        "listing_rating": [r'"rating_average"\s*:\s*([\d.]+)'],
        # verified key on a live listing page: "shop_reviews_count": 15362
        "shop_review_count": [r'"shop_reviews?_count"\s*:\s*(\d+)'],
        "shop_rating": [r'"shop_rating_average"\s*:\s*([\d.]+)',
                        r'"shop_review_average"\s*:\s*([\d.]+)'],
        "variation_count": [r'"variations_count"\s*:\s*(\d+)'],
        "images_count": [r'"image_count"\s*:\s*(\d+)'],
    }
    for field, pats in embedded_patterns.items():
        for pat in pats:
            m = re.search(pat, html)
            if m:
                val = m.group(1)
                out[field] = float(val) if field.endswith("rating") else parse_count(val)
                ex["embedded"] = True
                break

    # 3) DOM fallbacks
    page_text = soup.get_text(" ", strip=True) if soup else ""
    if out["favorites"] is None:
        out["favorites"] = first_number([r"([\d.,]+[kKmM]?)\s+favorites?\b"], page_text)
        ex["dom"] = out["favorites"] is not None or ex["dom"]
    if out["listing_review_count"] is None:
        out["listing_review_count"] = first_number([r"([\d.,]+[kKmM]?)\s+reviews?\b"], page_text)
    if out["shop_name"] is None:
        shop = soup.select_one('a[href*="/shop/"]') if soup else None
        if shop:
            out["shop_name"] = " ".join(shop.get_text(" ", strip=True).split())[:120] or None
            href = shop.get("href") or ""
            out["shop_url"] = href.split("?")[0]
    if soup:
        # Description: the rendered block is the authority; JSON-LD is the fallback.
        node = (soup.select_one('[data-product-details-description-text-content]')
                or soup.select_one('[data-id="description-text"]')
                or soup.select_one("#listing-description"))
        if node:
            out["description_html"] = str(node)
            dom_desc = node.get_text("\n", strip=True)[:20000]
            if dom_desc:
                out["description"] = dom_desc
            ex["dom"] = True

        # Variations: one <select id="variation-selector-N"> per variation type.
        vsel = soup.select('select[id^="variation-selector"]')
        if vsel:
            out["variation_count"] = sum(len(s.find_all("option")) for s in vsel)
            ex["dom"] = True

        # Gallery fallback. The JSON-LD Product node is not always first on the page
        # (a BreadcrumbList or an ItemList can take slot 0), and then `image` is not
        # a Product gallery at all — which is why 141 freshly crawled listings came
        # back with an image_count but no gallery. Every Etsy listing image shares
        # one CDN shape, so the page source itself is the reliable index: collect the
        # distinct image ids, keep the order they appear in, cap at 10.
        if not out["gallery"]:
            seen, urls = set(), []
            for m in re.finditer(r"https://i\.etsystatic\.com/[^\s\"'\\]+?/il_[a-z0-9]+\.(\d+)_[a-z0-9]+\.(?:jpg|jpeg|png|webp)",
                                 html or ""):
                url, img_id = m.group(0), m.group(1)
                if img_id in seen:
                    continue
                seen.add(img_id)
                urls.append(url)
                if len(urls) >= 10:
                    break
            if urls:
                out["gallery"] = urls

        # Thumbnail fallback: OpenGraph image is always present on listing pages.
        if not out["thumbnail_url"]:
            og = soup.find("meta", attrs={"property": "og:image"})
            if og and og.get("content"):
                out["thumbnail_url"] = og["content"]

        # Category path from the BreadcrumbList JSON-LD block.
        if not out["category_path"]:
            out["category_path"] = _breadcrumb_path(soup)
    # Badges must come from their element. The page text carries the Star Seller
    # explainer and labels on related cards, which is how 44% of listings ended up
    # flagged as star sellers.
    badges = scoped_badges(soup)
    out["is_bestseller"] = badges["is_bestseller"]
    out["is_star_seller"] = badges["is_star_seller"]

    # Free shipping belongs to the delivery block; the site-wide
    # "Free shipping on orders over $35" promo must not count.
    ship_blob = ""
    if soup:
        node = (soup.select_one('[data-selector="shipping-and-returns"]')
                or soup.select_one('[data-buy-box-region="shipping"]')
                or soup.select_one("#shipping-and-policies"))
        ship_blob = node.get_text(" ", strip=True) if node else page_text
    out["free_shipping"] = bool(re.search(r"\bfree shipping\b", ship_blob, re.I)) and not \
        bool(re.search(r"free shipping on orders? over", ship_blob, re.I))

    # 4) Fallback for the delivery window: some pages print "Arrives in 5-10 business days"
    # instead of a dated range, and JSON-LD is absent on a minority of pages.
    if out["delivery_max_days"] is None and ship_blob:
        m = re.search(r"(\d{1,2})\s*(?:-|\u2013|to)\s*(\d{1,2})\s*(?:business\s+|working\s+)?days",
                      ship_blob, re.I)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if 0 < lo <= hi <= 120:
                out["delivery_min_days"], out["delivery_max_days"] = lo, hi

    # 5) Last resort, and in practice the most common source: the dated arrival range.
    if out["delivery_max_days"] is None and ship_blob:
        win = arrival_window(ship_blob)
        if win:
            out["delivery_min_days"] = win["delivery_min_days"]
            out["delivery_max_days"] = win["delivery_max_days"]

    # "Listed on Nov 3, 2026" — verified identical across three separate crawls of
    # the same listing, so it is the listing's date, not the page's render date.
    if soup and not out["listing_date"]:
        # "Listed on Nov 3, 2026", "Re-listed on ...", and dozens of non-breaking
        # spaces around the day number on some page variants: normalise first,
        # then match, or the date silently disappears on ~40% of pages.
        flat = (page_text or "").replace("\u00a0", " ").replace("\u2009", " ").replace("\u202f", " ")
        flat = re.sub(r"\s+", " ", flat)
        m = re.search(r"(?:re-)?listed on (?:([A-Z][a-z]{2,8}) (\d{1,2}),? (\d{4})|"
                      r"(\d{1,2}) ([A-Z][a-z]{2,8}) (\d{4}))", flat, re.I)
        if m:
            raw = (f"{m.group(1)} {m.group(2)}, {m.group(3)}" if m.group(1)
                   else f"{m.group(5)} {m.group(4)}, {m.group(6)}")
            for fmt in ("%b %d, %Y", "%B %d, %Y"):
                try:
                    out["listing_date"] = datetime.strptime(raw, fmt).date().isoformat()
                    break
                except ValueError:
                    continue

    # Urgency counters. These are Etsy's own statements about recent demand and the
    # closest public substitute for the sales numbers EverBee estimates:
    #   "16 people bought this in the last 24 hours."
    #   "12 people have this in their carts right now."
    if page_text:
        flat0 = re.sub(r"\s+", " ", page_text.replace("\u00a0", " "))
        m = re.search(r"([\d,.]+[kKmM]?)\s+people bought this\b", flat0)
        if m:
            out["bought_24h"] = parse_count(m.group(1))
        m = re.search(r"([\d,.]+[kKmM]?)\s+(?:people|others)\s+(?:have|has) this in (?:their|someone's) carts?",
                      flat0) or re.search(r"In ([\d,.]+[kKmM]?) (?:carts?|baskets?)", flat0)
        if m:
            out["carts"] = parse_count(m.group(1))

    # Shop reviews as printed in the shop card: "(2.3k reviews)".
    if soup and out["shop_review_count"] is None:
        m = re.search(r"\(([\d.,]+[kKmM]?)\s+reviews?\)", page_text)
        if m:
            out["shop_review_count"] = parse_count(m.group(1))

    # Favorites fallback: the OpenGraph description states it when the listing has
    # any ("... has 1,100 favorites from Etsy shoppers"). When the clause is absent
    # the count is UNKNOWN, not zero. Writing 0 here is what put 1,349 phone cases
    # and 5,856 listings at "0 favourites", which drags every median towards zero and
    # makes a niche look dead when the page simply did not print the number.
    if out["favorites"] is None and soup:
        og = soup.find("meta", attrs={"property": "og:description"})
        if og and og.get("content"):
            m = re.search(r"has\s+([\d.,]+[kKmM]?)\s+favorites", og["content"])
            if m:
                out["favorites"] = parse_count(m.group(1))
                ex["dom"] = True

    # Price range / sale inference from the visible price block
    price_block = soup.select_one('[data-buy-box-region="price"]') if soup else None
    if price_block:
        block_text = " ".join(price_block.get_text(" ", strip=True).split())
        prices = re.findall(r"(?:US\$|\$|€|£)\s?([\d.,]+)", block_text)
        if len(prices) >= 2:
            vals = [parse_money(p) for p in prices]
            vals = [v for v in vals if v is not None]
            if vals:
                out["price_min_usd"], out["price_max_usd"] = min(vals), max(vals)
                out["is_range"] = len(set(vals)) > 1
                if out["is_on_sale"] is None:
                    out["is_on_sale"] = bool(re.search(r"was price|original price|sale price",
                                                       block_text, re.I))

        # The struck-through price is the only honest "was" price on the page:
        #   <span class="wt-text-strikethrough lp_toffers_v2_original_price">$14.79+</span>
        # Reading it (instead of guessing from a second number) turns "50% off"
        # marketing into a measured discount against the list price.
        if out["price_original_usd"] is None:
            was = (price_block.select_one("span.wt-text-strikethrough")
                   or price_block.select_one('[class*="original_price"]'))
            if was:
                m = re.search(r"(?:US\$|\$|€|£)\s?([\d.,]+)", was.get_text(" ", strip=True))
                if m:
                    out["price_original_usd"] = parse_money(m.group(1))
        if out["price_original_usd"] and out["price_min_usd"]:
            try:
                cut = 1 - (float(out["price_min_usd"]) / float(out["price_original_usd"]))
                if 0.005 < cut < 0.95:
                    out["discount_pct"] = round(cut * 100, 1)
            except (TypeError, ValueError):
                pass
    if out["currency"] and out["currency"] != "USD":
        ex["warnings"].append(f"currency_not_usd:{out['currency']}")
    if out["favorites"] is None:
        ex["warnings"].append("favorites_missing")
    if out["price_usd"] is None:
        ex["warnings"].append("price_missing")
    return out


def extract_payload(html: str) -> str | None:
    """Grab the largest inline JSON blob for re-parsing later (bounded to 400 KB)."""
    best = None
    for m in re.finditer(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', html, re.S):
        blob = m.group(1)
        if best is None or len(blob) > len(best):
            best = blob
    if best is None:
        m = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});', html, re.S)
        if m:
            best = m.group(1)
    return best[:400_000] if best else None


def build_payload(html: str, soup, detail: dict, url: str) -> dict:
    """Everything needed to re-derive a row without re-crawling (ADR 0003).

    Etsy no longer ships a fat <script type="application/json"> block on listing
    pages, so the payload is assembled from the three tiers we actually use:
    JSON-LD, OpenGraph/meta, and the description HTML block.
    """
    import json as _json

    meta = {}
    if soup:
        for tag in soup.find_all("meta"):
            k = tag.get("property") or tag.get("name")
            v = tag.get("content")
            if k and v:
                meta[k] = v
    jsonld = None
    if soup:
        for tag in soup.find_all("script", {"type": "application/ld+json"}):
            try:
                jsonld = _json.loads(tag.string or "")
                break
            except Exception:
                continue
    return {
        "url": url,
        "html_length": len(html),
        "jsonld": jsonld,
        "meta": meta,
        "blob": extract_payload(html),
        "description_html": detail.get("description_html"),
    }



# ──────────────────────────────── the crawl ─────────────────────────────────


class Crawl:
    def __init__(self, args):
        self.args = args
        self.out = Path(args.out)
        (self.out / "payloads").mkdir(parents=True, exist_ok=True)
        (self.out / "html").mkdir(parents=True, exist_ok=True)
        self.results_fh = open(self.out / "results.jsonl", "a", encoding="utf-8")
        self.budget_left = args.max_requests
        self.challenges = 0
        self.consecutive_blocks = 0
        self.stopped_reason = None
        # Stall protection. SeleniumBase's CDP get() retries navigation with no
        # timeout when asyncio.wait_for's cancellation surfaces as RuntimeError
        # (vendor/sb_cdp.py, get(): "except RuntimeError: self.loop.run_until_complete(
        # self.page.get(url))"). That path produced a silent 4h12m hang on
        # 2026-11-04, so navigation gets its own deadline and the process has a
        # watchdog that cannot be blocked by it.
        self.last_progress = time.time()
        self.progress_note = "startup"
        self.nav_timeouts = 0
        self.solve_failures = 0   # consecutive solver attempts that did not clear
        self.pages_done = 0
        self.started_at = time.time()
        # A session that keeps getting challenged is not worth thousands of retries:
        # past this many challenges the run stops, keeps its rows, and lets the chain
        # retry the chunk once with a cold profile.
        self.challenge_budget = int(os.environ.get("MAX_CHALLENGES") or 6)
        self.occurrences = 0
        self.seen: dict[str, dict] = {}   # listing_id -> card (first sighting wins)
        self.related: dict[str, int] = {}  # search suggestions Etsy printed, with counts
        # Listings already collected earlier in this chain: they still count as
        # "seen" so a chunk never pays for a page load it already made, and the
        # coverage stop keeps working across chunk boundaries.
        for lid in [x for x in (self.args.skip_ids or "").split(",") if x.strip()]:
            self.seen[lid.strip()] = {"listing_id": lid.strip(), "carried": True}

    # -- browser ------------------------------------------------------------
    def launch(self):
        from seleniumbase import sb_cdp
        kwargs = dict(
            user_data_dir=self.args.user_data_dir,
            incognito=False,              # ADR 0001: warm profile, not cold
            headless=False,               # slider needs a real pointer
            ad_block=True,
            lang="en-US",
            tzone="America/New_York",     # US locale -> Etsy serves USD
        )
        # CI containers: Chromium's sandbox needs unprivileged user namespaces,
        # which GitHub's kernel config and AppArmor deny.
        if os.environ.get("CI"):
            kwargs["sandbox"] = False
        if self.args.browser_executable_path:
            kwargs["browser_executable_path"] = self.args.browser_executable_path
        if self.args.proxy:
            kwargs["proxy"] = self.args.proxy
        print(f"[crawl] launching CDP chrome, profile={self.args.user_data_dir}", flush=True)
        chrome = sb_cdp.Chrome(**kwargs)
        self.block_heavy_resources(chrome)
        return chrome

    # Resources that never affect extraction: JSON-LD, <meta>, and the description
    # text are all in the HTML document. Blocking them cuts each listing page from
    # ~1 MB to ~150 KB of transfer, which is most of the per-listing wall clock.
    MEDIA_URLS = [
        "*.jpg", "*.jpeg", "*.png", "*.webp", "*.gif", "*.avif", "*.ico",
        "*.woff", "*.woff2", "*.ttf", "*.otf", "*.eot",
        "*.mp4", "*.webm", "*.mp3",
    ]
    TRACKER_URLS = [
        "*google-analytics*", "*googletagmanager*", "*doubleclick*",
        "*facebook.net*", "*hotjar*", "*segment.io*", "*clarity.ms*",
    ]
    BLOCK_URLS = MEDIA_URLS + TRACKER_URLS

    def block_heavy_resources(self, chrome) -> None:
        if (os.environ.get("BLOCK_MEDIA") or "1") == "0":
            print("[crawl] media blocking disabled (BLOCK_MEDIA=0) — slower, more human",
                  flush=True)
            return
        """Best-effort CDP Network.setBlockedURLs. Never fatal: a missed call only
        means slower pages, and page loads must keep working on any SeleniumBase."""
        self._chrome = chrome
        self._block_ok = False
        if os.environ.get("BLOCK_RESOURCES", "1") != "1":
            return
        try:
            import mycdp
            chrome.loop.run_until_complete(chrome.page.send(mycdp.network.enable()))
            self._block_ok = True
        except Exception as e:  # noqa: BLE001
            print(f"[crawl] resource blocking unavailable ({type(e).__name__}: {e}) — "
                  f"continuing without it", flush=True)
            return
        if self.set_blocking(True):
            print(f"[crawl] blocked {len(self.BLOCK_URLS)} resource patterns "
                  f"(images, fonts, media, trackers)", flush=True)

    def set_blocking(self, heavy: bool) -> bool:
        """Toggle media blocking. Off while a captcha is on screen: the DataDome
        slider is an image, and a blocked track image means the solver waits forever
        for `div.slider` (measured: a 1h43m hang on run 41692014955)."""
        if not getattr(self, "_block_ok", False):
            return False
        try:
            import mycdp
            urls = list(self.BLOCK_URLS) if heavy else list(self.TRACKER_URLS)
            self._chrome.loop.run_until_complete(
                self._chrome.page.send(mycdp.network.set_blocked_urls(urls=urls)))
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[crawl] could not change resource blocking: {e}", flush=True)
            return False

    # -- pacing -------------------------------------------------------------
    # -- liveness -----------------------------------------------------------
    def touch(self, note: str | None = None) -> None:
        """Record forward progress; the watchdog reads this."""
        self.last_progress = time.time()
        if note:
            self.progress_note = note

    def navigate(self, sb, url: str, label: str) -> bool:
        """goto() with a hard deadline, because the upstream call can hang forever.

        Returns False when the navigation timed out or raised, so callers can treat
        it like a failed page instead of waiting for it.
        """
        timeout = float(os.environ.get("NAV_TIMEOUT") or 90)
        done: dict = {}

        def _go():
            try:
                sb.goto(url)
                done["ok"] = True
            except Exception as e:  # noqa: BLE001 - any failure is a failed navigation
                done["err"] = repr(e)[:200]

        t = threading.Thread(target=_go, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self.nav_timeouts += 1
            print(f"[crawl] navigation exceeded {timeout:.0f}s on {label} — abandoning this page",
                  flush=True)
            return False
        if done.get("err"):
            self.nav_timeouts += 1
            print(f"[crawl] navigation error on {label}: {done['err']}", flush=True)
            return False
        self.touch(label)
        return True

    def fetch_source(self, sb, label: str) -> str | None:
        """get_page_source() with a deadline.

        The 2026-11-04 hang was inside the CDP read of a listing page, so the
        navigation deadline alone is not enough: the same wedged event loop can
        swallow this call too. Returns None instead of waiting forever.
        """
        timeout = float(os.environ.get("NAV_TIMEOUT") or 90)
        box: dict = {}

        def _read():
            try:
                box["html"] = sb.get_page_source()
            except Exception as e:  # noqa: BLE001
                box["err"] = repr(e)[:200]

        t = threading.Thread(target=_read, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self.nav_timeouts += 1
            print(f"[crawl] page source exceeded {timeout:.0f}s on {label} — skipping it",
                  flush=True)
            return None
        if box.get("err") or not box.get("html"):
            self.nav_timeouts += 1
            print(f"[crawl] page source failed on {label}: {box.get('err', 'empty')}", flush=True)
            return None
        return box["html"]

    def start_watchdog(self) -> None:
        """Exit the process if nothing has progressed for STALL_MINUTES.

        A daemon thread, dumping every stack before it exits, so the artifact step
        still runs (it is `if: always()`) and the log says where things stopped.
        Better a short failed chunk than a five-hour one.
        """
        limit = float(os.environ.get("STALL_MINUTES") or 10) * 60

        def _watch():
            while True:
                time.sleep(5)
                idle = time.time() - self.last_progress
                if idle > limit:
                    print(f"[crawl] WATCHDOG: no progress for {idle / 60:.0f} min "
                          f"(last: {self.progress_note}) — dumping stacks and exiting "
                          f"so the artifact still uploads", flush=True)
                    faulthandler.dump_traceback()
                    sys.stdout.flush()
                    sys.stderr.flush()
                    os._exit(3)

        threading.Thread(target=_watch, daemon=True, name="stall-watchdog").start()

    def delay(self, lo: float = 1.5, hi: float = 3.0):
        """Politeness pause. --fast halves it but never drops below 0.6s."""
        if self.args.fast:
            lo, hi = max(0.3, lo / 2), max(0.6, hi / 2)
        human_delay(lo, hi)

    def out_of_time(self) -> bool:
        """Wall clock guard: land the artifact before the job is killed at 350 min."""
        budget = float(os.environ.get("MAX_WALL_MINUTES") or 300) * 60
        if time.time() - self.started_at > budget:
            if not self.stopped_reason:
                self.stopped_reason = "time"
            print(f"[crawl] wall-clock budget of {budget / 60:.0f} min reached — "
                  f"stopping cleanly with the rows collected", flush=True)
            return True
        return False

    def _peek(self, sb) -> tuple[str, str]:
        try:
            title = sb.get_page_title() or ""
        except Exception:
            title = ""
        try:
            html = sb.get_page_source() or ""
        except Exception:
            html = ""
        return title, html

    def guard(self, sb, page_label: str) -> bool:
        """True if we may continue on this page.

        Bounded on purpose: a challenge costs at most ~6 minutes of escalating
        retries, never an unbounded 15-minute nap. A 15-minute pause per page was
        what turned a 15-minute run into a 2-hour one — the session stayed
        flagged, so every subsequent listing paid the pause again.
        """
        title, html = self._peek(sb)
        if not looks_blocked(title, html):
            self.consecutive_blocks = 0
            return True
        self.challenges += 1
        print(f"[crawl] challenge detected on {page_label} (title={title!r})", flush=True)
        if self.challenges > self.challenge_budget:
            self.stopped_reason = "challenges"
            print(f"[crawl] challenge budget ({self.challenge_budget}) exhausted — "
                  f"stopping this chunk with the rows collected", flush=True)
            return False
        self.set_blocking(False)   # the slider renders from images
        # Measured 2026-11-04: on a DataDome *block* page (title 'etsy.com', no
        # captcha in the DOM) the solver cannot do anything, and each escalation
        # attempt still cost 90 s of deadline plus a 60/120/180 s nap — seven
        # minutes per blocked listing, 21 minutes to reach the circuit breaker.
        # Two dead attempts are evidence enough: after that, probe once and count
        # the page as blocked so the cold-profile retry can start.
        # Escalation is worth *one* round and no more: run 41771853096 cleared a
        # search-page challenge on the first attempt after a 45 s settle, while the
        # earlier 60/120/180 s ladder spent 4.5 minutes per page and never cleared a
        # listing-level block. The block that survives is bound to the IP/session,
        # and the remedy that works is the cold-profile retry on a fresh runner.
        # So: one solve, a short settle, one more, then stop. The last attempt never
        # naps — there is nothing left to wait for.
        if self.solve_failures >= 2:
            print(f"[crawl] solver has failed {self.solve_failures}x this run — "
                  f"not escalating on {page_label}", flush=True)
            attempts = ((1, 15),)
        else:
            attempts = ((1, 45), (2, 0))
        for attempt, wait in attempts:
            solved = self.solve(sb, page_label) if self.solve_failures < 2 else False
            # A solver that could not even start does not deserve the full backoff.
            time.sleep(wait if solved else 5)
            try:
                sb.refresh()
            except Exception:
                pass
            human_delay(1.0, 2.0)
            title, html = self._peek(sb)
            if not looks_blocked(title, html):
                self.consecutive_blocks = 0
                self.set_blocking(True)
                print(f"[crawl] challenge cleared on attempt {attempt} ({page_label})", flush=True)
                return True
            print(f"[crawl] still blocked after attempt {attempt} ({page_label})", flush=True)
            if attempt >= 2 and self.solve_failures >= 2:
                print(f"[crawl] the solver is not clearing this session's challenges — "
                      f"stop escalating on {page_label}", flush=True)
                break
        self.consecutive_blocks += 1
        self.set_blocking(True)
        print(f"[crawl] giving up on {page_label}; "
              f"{self.consecutive_blocks} consecutive blocked pages", flush=True)
        return False

    def solve(self, sb, label: str) -> bool:
        """Call SeleniumBase's captcha solver with a hard deadline.

        solve_captcha() is a black box: it opens a tab for the DataDome iframe and
        waits for `div.slider` to appear, with no timeout of its own. A challenge it
        cannot render therefore blocks the run forever — measured: 1h43m of silence
        on one search page (run 41692014955). So it runs in a daemon thread that we
        stop waiting on after SOLVE_TIMEOUT seconds and report as a failed attempt.
        """
        timeout = int(os.environ.get("SOLVE_TIMEOUT") or 90)
        outcome: dict[str, str] = {}

        def worker():
            try:
                sb.solve_captcha()
                outcome["ok"] = "1"
            except Exception as e:  # noqa: BLE001
                outcome["err"] = f"{type(e).__name__}: {e}"

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            print(f"[crawl] solve_captcha() still running after {timeout}s on {label} — "
                  f"abandoning this attempt", flush=True)
            self.solve_failures += 1
            return False
        if "err" in outcome:
            print(f"[crawl] solve_captcha failed: {outcome['err']}", flush=True)
            self.solve_failures += 1
            return False
        self.solve_failures = 0
        print(f"[crawl] solve_captcha() attempted on {label}", flush=True)
        self.delay(2, 3)
        return True

    # -- discovery ----------------------------------------------------------
    def discover(self, sb):
        kw = self.args.keyword
        first = max(1, self.args.pages_from)
        last = min(self.args.pages_to or self.args.depth, self.args.depth)
        print(f"[crawl] discovery slice: pages {first}-{last} (target depth {self.args.depth})",
              flush=True)
        for page_no in range(first, last + 1):
            if self.out_of_time():
                break
            if self.budget_left <= 0:
                print("[crawl] request budget exhausted during discovery", flush=True)
                self.stopped_reason = "budget"
                break
            url = SEARCH_URL.format(q=quote_plus(kw), page=page_no, extra=FILTERS[self.args.filter])
            self.budget_left -= 1
            print(f"[crawl] search page {page_no}/{last}: {url}", flush=True)
            if not self.navigate(sb, url, f"search p{page_no}"):
                if self.nav_timeouts >= 3:
                    print("[crawl] 3 failed navigations — stopping instead of burning the chunk",
                          flush=True)
                    self.stopped_reason = "timeout"
                    break
                continue
            self.delay(1.0, 1.8)
            if not self.guard(sb, f"search p{page_no}"):
                print(f"[crawl] blocked, stopping discovery at page {page_no}", flush=True)
                self.stopped_reason = "blocked"
                break
            # Lazy-loaded cards: scroll to force render (verified approach in raw_cdp_etsy.py)
            try:
                for _ in range(15):
                    sb.scroll_down(15)
                    sb.sleep(0.15)
                sb.click_if_visible('button[aria-label="Ok"]')
            except Exception:
                pass
            html = self.fetch_source(sb, f"search p{page_no}")
            if html is None:
                if self.nav_timeouts >= 3:
                    self.stopped_reason = "timeout"
                    break
                continue
            soup = BeautifulSoup(html, "html.parser")
            if soup is None:
                print("[crawl] no soup; aborting", flush=True)
                break
            if page_no <= self.args.save_html_pages:
                with gzip.open(self.out / "html" / f"page_{page_no}.html.gz", "wt",
                               encoding="utf-8") as fh:
                    fh.write(str(soup))
            for phrase in extract_related(soup, self.args.keyword):
                self.related[phrase] = self.related.get(phrase, 0) + 1
            cards = extract_cards(soup, page_no)
            new = [c for c in cards if c["listing_id"] not in self.seen]
            for c in new:
                self.seen[c["listing_id"]] = c
            self.pages_done += 1
            self.touch(f"discovered page {page_no}")
            print(f"[crawl] page {page_no}: {len(cards)} cards, {len(new)} new "
                  f"(total {len(self.seen)})", flush=True)
            if not new:
                print("[crawl] coverage stop: no new listings on this page", flush=True)
                self.stopped_reason = "coverage"
                break
            self.delay()

    # -- detail -------------------------------------------------------------
    def enrich_cards(self) -> list[dict]:
        """Listings queued by the database because they still have no publish date.

        They are ordinary detail visits, so they go through the same loop, the
        same parser and the same payload files — only the card they arrive on is
        synthetic (there is no search page behind them any more).
        """
        path = getattr(self.args, "enrich_file", None)
        if not path:
            return []
        try:
            rows = _json.loads(Path(path).read_text())
        except Exception as e:
            print(f"[crawl] could not read the enrichment queue: {e}", flush=True)
            return []
        cards, seen = [], set()
        for r in rows:
            lid = str(r.get("listing_id") or r.get("etsy_id") or "").strip()
            url = r.get("url") or (f"https://www.etsy.com/listing/{lid}/" if lid else None)
            if not lid or not url or lid in self.seen or lid in seen:
                continue
            seen.add(lid)
            cards.append({"listing_id": lid, "url": url, "page": self.args.pages_from,
                          "position": 0, "title": None, "is_ad": False})
        return cards

    def details(self, sb):
        backfill = self.enrich_cards()
        if backfill:
            print(f"[crawl] backfilling {len(backfill)} undated listing(s) first", flush=True)
        items = backfill + [c for c in self.seen.values() if not c.get("carried")]
        print(f"[crawl] visiting {len(items)} unique listings "
              f"({len(self.seen) - len(items)} carried from earlier chunks)", flush=True)
        for i, card in enumerate(items, 1):
            if self.out_of_time():
                break
            if self.budget_left <= 0:
                print("[crawl] request budget exhausted during detail pass", flush=True)
                break
            lid = card["listing_id"]
            self.budget_left -= 1
            if not self.navigate(sb, card["url"], f"listing {lid}"):
                if self.nav_timeouts >= 3:
                    print("[crawl] 3 failed navigations — stopping the detail pass, "
                          "keeping collected rows", flush=True)
                    self.stopped_reason = "timeout"
                    break
                continue
            self.delay(0.8, 1.5)
            if not self.guard(sb, f"listing {lid}"):
                print(f"[crawl] blocked on listing {lid}", flush=True)
                if self.consecutive_blocks >= 3:
                    print("[crawl] circuit breaker: 3 consecutive blocked pages — "
                          "stopping detail pass, keeping collected rows", flush=True)
                    self.stopped_reason = "blocked"
                    break
                continue
            # One CDP fetch per page: a ~1 MB page source is the expensive part,
            # and get_beautiful_soup() would fetch it a second time.
            try:
                sb.wait_for_element_present('script[type="application/ld+json"]', timeout=8)
            except Exception:
                pass
            self.delay(0.4, 0.9)
            html = self.fetch_source(sb, f"listing {lid}")
            if html is None:
                if self.nav_timeouts >= 3:
                    print("[crawl] 3 failed page reads — stopping the detail pass, "
                          "keeping collected rows", flush=True)
                    self.stopped_reason = "timeout"
                    break
                continue
            soup = BeautifulSoup(html, "html.parser")
            detail = extract_detail(html, soup, card["url"])
            if i <= self.args.save_detail_html:
                with gzip.open(self.out / "html" / f"detail_{lid}.html.gz", "wt",
                               encoding="utf-8") as fh:
                    fh.write(html)
            self.touch(f"listing {i}/{len(items)}")
            payload_path = f"payloads/{lid}.json.gz"
            with gzip.open(self.out / payload_path, "wt", encoding="utf-8") as fh:
                json.dump(build_payload(html, soup, detail, card["url"]), fh,
                          ensure_ascii=False, default=str)

            row = {
                "run_id": self.args.run_id,
                "keyword": self.args.keyword,
                "page": card["page"],
                "position": card["position"],
                "listing_id": lid,
                "url": card["url"],
                "captured_at": now(),
                "title": detail["title"] or card["title"],
                "price_usd": detail["price_usd"],
                "price_original_usd": detail["price_original_usd"],
                "discount_pct": detail["discount_pct"],
                "price_min_usd": detail["price_min_usd"],
                "price_max_usd": detail["price_max_usd"],
                "is_on_sale": detail["is_on_sale"],
                "is_range": detail["is_range"],
                "currency": detail["currency"] or "USD",
                "favorites": detail["favorites"],
                "listing_review_count": detail["listing_review_count"],
                "listing_rating": detail["listing_rating"],
                "shop_review_count": detail["shop_review_count"],
                "shop_rating": detail["shop_rating"],
                "shop_name": detail["shop_name"],
                "shop_url": detail["shop_url"],
                "is_bestseller": detail["is_bestseller"],
                "is_star_seller": detail["is_star_seller"],
                "free_shipping": detail["free_shipping"],
                "variation_count": detail["variation_count"],
                "images_count": detail["images_count"],
                "image_count": detail["images_count"],
                "listing_date": detail["listing_date"],
                "availability": detail["availability"],
                "quantity": detail["quantity"],
                "shipping_origin": detail["shipping_origin"],
                "delivery_min_days": detail.get("delivery_min_days"),
                "delivery_max_days": detail.get("delivery_max_days"),
                "processing_min_days": detail.get("processing_min_days"),
                "processing_max_days": detail.get("processing_max_days"),
                "is_ad": card.get("is_ad"),
                "category_path": detail["category_path"],
                "thumbnail_url": detail["thumbnail_url"],
                "gallery": detail["gallery"],
                "carts": detail["carts"],
                "bought_24h": detail["bought_24h"],
                "description": detail["description"],
                "description_html": detail["description_html"],
                "description_chars": len(detail["description"] or ""),
                "raw_payload_path": payload_path,
                "extraction": detail["extraction"],
            }
            self.results_fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.results_fh.flush()
            self.occurrences += 1
            if i % 10 == 0:
                self.write_meta("running", partial=True)
                print(f"[crawl] {i}/{len(items)} listings done, budget left {self.budget_left}",
                      flush=True)
            self.delay()

    # -- entry --------------------------------------------------------------
    def run(self):
        sb = None
        status, error = "succeeded", None
        self.start_watchdog()
        try:
            sb = self.launch()
            if not self.navigate(sb, "https://www.etsy.com/", "home"):
                raise RuntimeError("home page navigation failed (deadline or error)")
            human_delay(1.5, 2.5)
            self.guard(sb, "home")
            self.discover(sb)
            self.write_meta("running", partial=True)
            self.details(sb)
        except Exception as e:
            status = "failed"
            error = f"{type(e).__name__}: {e}"
            traceback.print_exc()
        finally:
            try:
                if sb:
                    sb.quit()
            except Exception:
                pass
            self.results_fh.close()
            if status == "succeeded" and self.stopped_reason:
                if self.stopped_reason == "timeout":
                    print("[crawl] stopped on repeated navigation deadlines", flush=True)
                status = "aborted"
                error = f"stopped early: {self.stopped_reason} (rows kept)"
            self.write_meta(status, error)
        return 0 if status == "succeeded" else 1

    def write_meta(self, status: str, error: str | None = None,
                   partial: bool = False) -> None:
        """Write run.json atomically.

        Called after every 10 listings as well as at the end: a chunk that is
        cancelled or killed still leaves importable metadata next to its rows,
        instead of an artifact full of results.jsonl that the importer has to
        discard because it cannot tell what it is.
        """
        meta = {
            "run_id": self.args.run_id,
            "keyword": self.args.keyword,
            "depth": self.args.depth,
            "status": status,
            "error": error,
            "partial": partial,
            "stopped_reason": self.stopped_reason,
            "started_at": self.args.started_at,
            "finished_at": None if partial else now(),
            "pages_done": self.pages_done,
            "pages_from": self.args.pages_from,
            "pages_to": (self.args.pages_to or self.args.depth),
            "next_page": self.pages_done + 1 if partial else (self.args.pages_to or self.args.depth) + 1,
            "slice_complete": (self.stopped_reason is None) and not partial,
            "fast": bool(self.args.fast),
            "occurrences": self.occurrences,
            "unique_listings": len(self.seen),
            "challenges": self.challenges,
            "egress_ip": os.environ.get("EGRESS_IP") or None,
            "related": sorted(self.related, key=lambda k: -self.related[k])[:40],
            "requests_used": self.args.max_requests - self.budget_left,
            "budget": self.args.max_requests,
        }
        tmp = self.out / "run.json.tmp"
        tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
        tmp.replace(self.out / "run.json")
        if not partial:
            # The run log of a public repository is world-readable, and the queue
            # is the research. Keep the real keyword in run.json (local, sealed
            # artifact) but never in the printed copy.
            shown = meta
            if os.environ.get("REDACT_KEYWORDS") == "1":
                from artifact_crypt import kwtag
                shown = dict(meta, keyword=kwtag(meta.get("keyword") or ""))
            print("[crawl] run.json:", json.dumps(shown), flush=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Crawl one Etsy keyword.")
    p.add_argument("--keyword", required=True)
    p.add_argument("--depth", type=int, default=20, choices=range(1, 101))
    p.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID") or str(int(time.time())))
    p.add_argument("--out", default="out")
    p.add_argument("--max-requests", type=int, default=0,
                   help="hard request budget; default = depth*3 + 200")
    p.add_argument("--user-data-dir", default=str(Path.home() / ".etsy-profile"))
    p.add_argument("--browser-executable-path", default=None)
    p.add_argument("--proxy", default=os.environ.get("CRAWL_PROXY") or None)
    p.add_argument("--pages-from", type=int, default=1,
                   help="first search page of this chunk (1-based); chunks are page partitions")
    p.add_argument("--pages-to", type=int, default=0,
                   help="last search page of this chunk; 0 = whole depth in one go")
    p.add_argument("--fast", action="store_true",
                   help="tighter waits between page loads (still >=0.6s, still polite)")
    p.add_argument("--skip-ids", default="",
                   help="comma-separated listing ids already collected in this chain")
    p.add_argument("--save-html-pages", type=int, default=2,
                   help="keep HTML of the first N result pages for selector debugging")
    p.add_argument("--save-detail-html", type=int, default=3,
                   help="keep full HTML of the first N listing pages for selector debugging")
    p.add_argument("--enrich-file", default=None,
                   help="JSON list of {listing_id,url} pages to visit *before* this slice's own "
                        "listings — used to backfill publish dates on listings we only ever saw "
                        "as search cards")
    p.add_argument("--filter", default="none", choices=sorted(FILTERS),
                   help="best = Etsy bestseller-filtered search, i.e. proven designs only")
    p.add_argument("--started-at", default=now())
    args = p.parse_args()
    if not args.pages_to:
        args.pages_to = args.depth
    args.pages_to = max(args.pages_from, min(args.pages_to, args.depth))
    if not args.max_requests:
        # one search page + up to 60 detail visits per page in the slice
        args.max_requests = (args.pages_to - args.pages_from + 1) * 65 + 40
        # backfill pages are one navigation each, on top of the slice
        if args.enrich_file:
            try:
                args.max_requests += len(_json.loads(Path(args.enrich_file).read_text()))
            except Exception:
                pass
    return Crawl(args).run()


if __name__ == "__main__":
    sys.exit(main())
