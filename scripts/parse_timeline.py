#!/usr/bin/env python3
"""Parse the shipping/processing timeline and the listing-page giveaways out of descriptions.

Everything here comes from text we already downloaded — no page loads. Coverage is partial by
nature (sellers phrase delivery windows however they like), so the shop layer reports a
percentage and a count, never a single listing's word as fact.

Signals, and what the video actually uses:

  delivery window      "shipping 10-14 days" -> the transit time a supplier quotes
  processing window    "processing time 1-3 business days" -> handling at the supplier
  split timeline       fast handling + long transit on a *domestic* declared origin.
                       This is EtsyJamie's own test: "their delivery time is up to 12 days,
                       sending it from the UK — if the UK delivery time is just as long,
                       then they're dropshipping and lying about their origin."
  how-to-order block   "HOW TO ORDER / choose the design / what you receive / please leave
                       the name" -> the personalisation hand-off script ChatGPT writes
  icon chart           "choose your icon", "22 icons" -> the variation wall he builds in
                       ChatGPT and uploads as 200x200 transparent PNGs
  discount anchor      a struck-through price 40%+ above the live price -> the "50% off"
                       trick he copies from the competitor
  review velocity      reviews per month since the listing went live -> "best seller badge
                       on a store with barely any reviews means demand arrived faster than
                       reviews could"

Writes public.listing_timeline (one row per listing, upsert-safe).

Usage: python3 scripts/parse_timeline.py [--limit N]
"""
from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import re

import psycopg

ROOT = pathlib.Path(__file__).resolve().parent.parent

DOMESTIC = {"US", "GB", "CA", "AU", "IE", "NZ", "DE", "FR", "NL", "ES", "IT", "SE", "PL"}

# "shipping 10-14 business days", "delivery: 7 to 12 days", "arrives in 8-10 days"
DELIV = re.compile(
    r"\b(?:shipping|delivery|deliver|arrives?|arriving|transit|posted|sent)\b"
    r"[^.\n]{0,70}?(\d{1,2})\s*(?:-|–|—|to)\s*(\d{1,2})\s*(?:business\s+|working\s+)?days",
    re.I,
)
DELIV_SINGLE = re.compile(
    r"\b(?:shipping|delivery|deliver|arrives?|arriving|transit)\b"
    r"[^.\n]{0,45}?(?:within|in|takes?|up to)\s*(\d{1,2})\s*(?:business\s+|working\s+)?days",
    re.I,
)
PROC = re.compile(
    r"\b(?:processing|production|dispatch|handling|turnaround|made to order|ready to ship)\b"
    r"[^.\n]{0,50}?(\d{1,2})\s*(?:-|–|—|to)?\s*(\d{1,2})?\s*(?:business\s+|working\s+)?days?",
    re.I,
)
HOWTO = re.compile(
    r"\bhow to order\b|\bchoose (?:the|your) (?:design|icon|style|option|colour|color)\b"
    r"|\bwhat you (?:will )?receive\b|\bplease (?:leave|enter|type|send)\b[^.\n]{0,40}"
    r"\b(?:name|text|note|initial|photo|message)\b|\bpersonalization (?:box|field|section|details)\b"
    r"|\bpersonalisation (?:box|field|section|details)\b",
    re.I,
)
ICON = re.compile(
    r"\b\d{1,3}\s*(?:icons?|symbols?|characters?|designs?|motifs?)\b"
    r"|\bchoose your (?:icon|symbol|design|character)\b"
    r"|\bicon (?:chart|sheet|options?|list)\b|\bdesign (?:chart|options?)\b",
    re.I,
)


def first_int(m: re.Match | None, i: int = 1) -> int | None:
    if not m:
        return None
    try:
        return int(m.group(i))
    except (TypeError, ValueError):
        return None


def parse(desc: str | None) -> dict[str, object]:
    out: dict[str, object] = {
        "delivery_min": None, "delivery_max": None,
        "processing_min": None, "processing_max": None,
        "how_to_order": False, "icon_chart": False,
    }
    if not desc:
        return out
    text = re.sub(r"\s+", " ", desc)

    m = DELIV.search(text)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        out["delivery_min"], out["delivery_max"] = min(a, b), max(a, b)
    else:
        m1 = DELIV_SINGLE.search(text)
        if m1:
            v = first_int(m1)
            out["delivery_min"] = out["delivery_max"] = v

    p = PROC.search(text)
    if p:
        a = first_int(p, 1)
        b = first_int(p, 2)
        if a is not None:
            b = b if b is not None else a
            out["processing_min"], out["processing_max"] = min(a, b), max(a, b)

    out["how_to_order"] = bool(HOWTO.search(text))
    out["icon_chart"] = bool(ICON.search(text))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--new-only", action="store_true",
                    help="only listings missing from listing_timeline (or whose Etsy-side "
                         "delivery window has just arrived), then upsert instead of truncate")
    args = ap.parse_args()

    e = dict(
        line.split("=", 1)
        for line in (ROOT / ".env").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )
    dsn = (
        f"postgresql://postgres:{e['SUPABASE_DB_PASS']}"
        "@db.bilwnxynjjeinktcpmpd.supabase.co:5432/postgres"
    )

    today = dt.date.today()
    rows: list[tuple] = []
    with psycopg.connect(dsn, autocommit=True, connect_timeout=40) as c:
        q = c.cursor()
        q.execute("set default_transaction_read_only = off")
        where = ""
        if args.new_only:
            where = """
              where not exists (select 1 from public.listing_timeline t where t.etsy_id = l.etsy_id)
                 or (l.delivery_max_days is not null
                     and not exists (select 1 from public.listing_timeline t
                                      where t.etsy_id = l.etsy_id and t.timeline_source = 'etsy'))
            """
        q.execute(f"""select l.etsy_id, l.description, l.shipping_origin, l.price_usd, l.prev_price,
                            l.reviews, l.listing_date, l.first_seen,
                            l.delivery_min_days, l.delivery_max_days,
                            l.processing_min_days, l.processing_max_days
                       from listings l {where}""")
        for (eid, desc, origin, price, prev, reviews, ldate, fseen,
             e_dmin, e_dmax, e_pmin, e_pmax) in q.fetchall():
            p = parse(desc)
            anchor = ldate or (fseen.date() if fseen else None)
            months = max(1.0, (today - anchor).days / 30.44) if anchor else None
            rv = (reviews / months) if (reviews and months) else None
            disc = (
                float(round(100.0 * (float(prev) - float(price)) / float(prev), 0))
                if (prev and price and float(prev) > 0 and float(price) < float(prev)) else None
            )
            dom = bool(origin) and origin.split("/")[0].upper() in DOMESTIC

            # Etsy's own estimate wins over the seller's prose: it is printed by the
            # platform, applies to every listing, and transit days exclude handling.
            if e_dmax is not None:
                dmin, dmax, source = e_dmin, e_dmax, "etsy"
            else:
                dmin, dmax, source = p["delivery_min"], p["delivery_max"], "text"
            pmin = e_pmin if e_pmin is not None else p["processing_min"]
            pmax = e_pmax if e_pmax is not None else p["processing_max"]

            # The tell: a domestic origin that nevertheless quotes a long transit.
            # With Etsy data the transit is isolated, so 10+ days is already a supplier
            # route; with seller prose the window may include handling, so require that
            # handling looks quick before calling it a split.
            if source == "etsy":
                split = bool(dom and dmax and dmax >= 10)
            else:
                split = bool(dom and dmax and dmax >= 10 and (pmax is None or pmax <= 7))

            rows.append((
                eid, origin, dmin, dmax, pmin, pmax,
                p["how_to_order"], p["icon_chart"], disc,
                round(rv, 3) if rv is not None else None, split, source,
            ))
            if args.limit and len(rows) >= args.limit:
                break

        with c.cursor() as w:
            w.execute("""
                create table if not exists public.listing_timeline (
                  etsy_id         text primary key,
                  shipping_origin text,
                  delivery_min    int,
                  delivery_max    int,
                  processing_min  int,
                  processing_max  int,
                  how_to_order    boolean not null default false,
                  icon_chart      boolean not null default false,
                  discount_pct    numeric,
                  review_vel_pm   numeric,
                  split_timeline  boolean not null default false,
                  timeline_source text
                )""")
            w.execute("alter table public.listing_timeline add column if not exists timeline_source text")
            if args.new_only:
                w.execute("drop table if exists _tl_stage")
                w.execute("create temp table _tl_stage (like public.listing_timeline)")
                with w.copy(
                    "copy _tl_stage (etsy_id, shipping_origin, delivery_min, delivery_max,"
                    " processing_min, processing_max, how_to_order, icon_chart, discount_pct,"
                    " review_vel_pm, split_timeline, timeline_source) from stdin"
                ) as cp:
                    for r in rows:
                        cp.write_row(r)
                w.execute("""insert into public.listing_timeline
                             select * from _tl_stage
                             on conflict (etsy_id) do update set
                               shipping_origin = excluded.shipping_origin,
                               delivery_min    = excluded.delivery_min,
                               delivery_max    = excluded.delivery_max,
                               processing_min  = excluded.processing_min,
                               processing_max  = excluded.processing_max,
                               how_to_order    = excluded.how_to_order,
                               icon_chart      = excluded.icon_chart,
                               discount_pct    = excluded.discount_pct,
                               review_vel_pm   = excluded.review_vel_pm,
                               split_timeline  = excluded.split_timeline,
                               timeline_source = excluded.timeline_source""")
                w.execute("drop table if exists _tl_stage")
                print(f"upserted {len(rows)} rows")
                return 0
            w.execute("truncate public.listing_timeline")
            with w.copy(
                "copy public.listing_timeline (etsy_id, shipping_origin, delivery_min, delivery_max,"
                " processing_min, processing_max, how_to_order, icon_chart, discount_pct,"
                " review_vel_pm, split_timeline, timeline_source) from stdin"
            ) as cp:
                for r in rows:
                    cp.write_row(r)

        q.execute("""select count(*), count(delivery_max), count(processing_max),
                            count(*) filter (where split_timeline), count(*) filter (where how_to_order),
                            count(*) filter (where icon_chart), count(discount_pct)
                       from listing_timeline""")
        n, dv, pr, sp, ht, ic, dc = q.fetchone()
        q.execute("select timeline_source, count(*) from listing_timeline group by 1")
        print("source:", q.fetchall())
        print(f"rows {n}  delivery-window {dv} ({100*dv/n:.1f}%)  processing {pr} ({100*pr/n:.1f}%)")
        print(f"      split-timeline {sp}  how-to-order {ht}  icon-chart {ic}  discounted {dc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
