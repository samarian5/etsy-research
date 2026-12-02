#!/usr/bin/env python3
"""Export the dropship candidate list.

Two files, because they answer two different questions:

  out/dropship_shops_100plus.csv  shops with >=8 sampled listings, so the shop-level
                                  signals (personalisation share, supplier copy, catalogue
                                  overlap, dispatch origin) actually mean something.
                                  Column `tier`: A = dispatch origin is a supplier country,
                                  B = catalogue/personalisation evidence, C = pattern only.

  out/dropship_leads.csv          shops seen 1-7 times, all of them inside the niches the
                                  video works in (baby / kids / name signs / puzzles).
                                  These are leads, not scores: one listing cannot prove a
                                  method, but the niche is where the method lives.

Usage: python3 scripts/export_dropship.py [--limit 400]
"""
from __future__ import annotations

import argparse
import csv
import pathlib

import psycopg

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "out"


def env(path: pathlib.Path) -> dict[str, str]:
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=400)
    args = ap.parse_args()

    e = env(ROOT / ".env")
    dsn = (
        f"postgresql://postgres:{e['SUPABASE_DB_PASS']}"
        "@db.bilwnxynjjeinktcpmpd.supabase.co:5432/postgres"
    )
    OUT.mkdir(exist_ok=True)

    with psycopg.connect(dsn, autocommit=True, connect_timeout=40) as c:
        q = c.cursor()

        q.execute(
            """
            select shop_name, tier, score, listings, keywords, kw_list,
                   pct_china, pct_personalised, pct_variations, pct_supplier_specs,
                   pct_device_range, pct_catalogue, sig3_n, max_shops_in_sig,
                   pct_split, deliv_n, med_delivery_days, med_processing_days,
                   pct_howto, pct_icon, pct_discounted, med_review_vel_pm,
                   median_price, median_fav, median_reviews, top_title, top_listing,
                   concat_ws('|',
                     case when coalesce(pct_china,0)          >= 50 then 'ships-from-CN' end,
                     case when coalesce(pct_split,0)          >= 50 and deliv_n >= 3
                          then 'long-transit-domestic' end,
                     case when coalesce(pct_supplier_specs,0) >= 60 then 'supplier-copy' end,
                     case when coalesce(pct_personalised,0)   >= 30 then 'personalised'  end,
                     case when coalesce(pct_variations,0)     >= 50 then 'variation-sprawl' end,
                     case when coalesce(pct_device_range,0)   >= 30 then 'multi-device' end,
                     case when coalesce(sig3_n,0)             >= 2  then 'cloned-title' end,
                     case when coalesce(pct_howto,0)          >= 60 then 'how-to-order-block' end,
                     case when coalesce(pct_icon,0)           >= 25 then 'icon-chart' end,
                     case when coalesce(pct_discounted,0)     >= 50 then 'discount-anchor' end
                   ) as why_flagged
              from dropship_candidates_mv
             where tier in ('A','B')
                or (pct_personalised >= 50 and listings >= 3)
                or pct_supplier_specs >= 60
                or pct_variations >= 60
                or (coalesce(pct_split,0) >= 25 and deliv_n >= 3)
             order by case tier when 'A' then 0 when 'B' then 1 else 2 end,
                      score desc, listings desc
             limit %s
            """,
            (args.limit,),
        )
        shops = q.fetchall()
        cols = [d.name for d in q.description]
        path1 = OUT / "dropship_shops_100plus.csv"
        with path1.open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(cols + ["shop_url"])
            for r in shops:
                w.writerow(list(r) + [f"https://www.etsy.com/shop/{r[0]}"])

        q.execute(
            """
            select l.shop_name,
                   count(*)                                         as seen,
                   min(l.shipping_origin)                           as origin,
                   max(l.price_usd)                                 as max_price,
                   min(l.price_usd)                                 as min_price,
                   max(l.reviews)                                   as reviews,
                   max(l.favorites)                                 as favourites,
                   (array_agg(l.title order by coalesce(l.reviews,0) desc))[1] as sample_title,
                   (array_agg(l.etsy_id order by coalesce(l.reviews,0) desc))[1] as sample_listing
              from listings l
             where l.shop_name is not null
               and l.first_keyword in ('personalized baby gift','wooden name puzzle',
                                       'custom name sign','personalized kids gift')
             group by 1
            having count(*) between 1 and 7
             order by max(l.reviews) desc nulls last
            """
        )
        leads = q.fetchall()
        path2 = OUT / "dropship_leads.csv"
        with path2.open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(
                ["shop_name", "listings_seen", "shipping_origin", "min_price", "max_price",
                 "max_reviews", "max_favourites", "sample_title", "sample_listing", "shop_url"]
            )
            for r in leads:
                w.writerow(list(r) + [f"https://www.etsy.com/shop/{r[0]}"])

    a = sum(1 for r in shops if r[1] == "A")
    b = sum(1 for r in shops if r[1] == "B")
    print(f"wrote {path1}  rows={len(shops)}  tier A={a} B={b} C={len(shops)-a-b}")
    print(f"wrote {path2}  rows={len(leads)} (niche leads, 1-7 listings seen)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
