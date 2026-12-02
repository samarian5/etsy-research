-- 0028 — the shipping-time tell, and the rest of what the video actually looks at.
--
-- 0026/0027 scored four things visible in stored data. This adds the fifth, the one EtsyJamie
-- leans on hardest when he decides a competitor is dropshipping:
--
--   "their delivery time is up to 12 days, sending it from the UK — if the UK delivery time is
--    just as long, then they're drop shipping and lying about their origin"
--
-- A domestic maker ships in 2-5 days. A supplier order that presents as domestic but quotes a
-- 10-20 day window is routing through China. That contrast is `split_timeline`, parsed from the
-- description by scripts/parse_timeline.py (no page loads) alongside processing time, the
-- "HOW TO ORDER" script, the icon chart, the discount anchor and review velocity.
--
-- Coverage is partial — a seller may never state a window — so every rate here carries the
-- number of listings it was computed over (tl_n). No rate without its denominator.

drop materialized view if exists public.dropship_candidates_mv;

create materialized view public.shop_tells_mv as
with tl as (
  select l.shop_name,
         count(*)                                                      as tl_n,
         count(*) filter (where t.split_timeline)                       as split_n,
         count(*) filter (where t.delivery_max is not null)             as deliv_n,
         percentile_cont(0.5) within group (order by t.delivery_max)    as med_delivery,
         percentile_cont(0.5) within group (order by t.processing_max)  as med_processing,
         count(*) filter (where t.how_to_order)                         as howto_n,
         count(*) filter (where t.icon_chart)                           as icon_n,
         count(*) filter (where coalesce(t.discount_pct, 0) >= 40)      as disc_n,
         percentile_cont(0.5) within group (order by t.review_vel_pm)   as med_review_vel
    from public.listings l
    join public.listing_timeline t using (etsy_id)
   where l.shop_name is not null
   group by l.shop_name
)
select shop_name, tl_n, deliv_n, split_n,
       round((100.0 * split_n / nullif(deliv_n, 0))::numeric, 0) as pct_split,
       round(med_delivery::numeric, 1)                as med_delivery_days,
       round(med_processing::numeric, 1)              as med_processing_days,
       round((100.0 * howto_n / tl_n)::numeric, 0)     as pct_howto,
       round((100.0 * icon_n / tl_n)::numeric, 0)      as pct_icon,
       round((100.0 * disc_n / tl_n)::numeric, 0)      as pct_discounted,
       round(med_review_vel::numeric, 2)              as med_review_vel_pm
  from tl;

create unique index if not exists shop_tells_mv_pk on public.shop_tells_mv (shop_name);

create materialized view public.dropship_candidates_mv as
with base as (
  select d.*,
         coalesce(c.sig_n, 0)            as sig_n,
         coalesce(c.sig3_n, 0)           as sig3_n,
         coalesce(c.sig5_n, 0)           as sig5_n,
         coalesce(c.pct_catalogue, 0)    as pct_catalogue,
         coalesce(c.max_shops_in_sig, 0) as max_shops_in_sig,
         coalesce(t.tl_n, 0)             as tl_n,
         coalesce(t.deliv_n, 0)          as deliv_n,
         coalesce(t.pct_split, 0)        as pct_split,
         t.med_delivery_days,
         t.med_processing_days,
         coalesce(t.pct_howto, 0)        as pct_howto,
         coalesce(t.pct_icon, 0)         as pct_icon,
         coalesce(t.pct_discounted, 0)   as pct_discounted,
         t.med_review_vel_pm
    from public.dropship_shops d
    left join public.shop_catalogue_mv c using (shop_name)
    left join public.shop_tells_mv t     using (shop_name)
)
select
  shop_name, listings, keywords, kw_list, top_title, top_listing,
  median_price, median_fav, median_reviews,
  pct_china, pct_personalised, pct_variations, pct_supplier_specs, pct_device_range,
  sig_n, sig3_n, sig5_n, pct_catalogue, max_shops_in_sig,
  tl_n, deliv_n, pct_split, med_delivery_days, med_processing_days,
  pct_howto, pct_icon, pct_discounted, med_review_vel_pm,
  case
    -- A: a fact a shop cannot talk its way out of — it dispatches from a supplier country,
    --    or it quotes a 10+ day window while claiming a domestic origin.
    when coalesce(pct_china, 0) >= 50 then 'A'
    when coalesce(pct_split, 0) >= 50 and tl_n >= 3 then 'A'
    -- B: one strong pattern, or two medium ones agreeing.
    when coalesce(pct_china, 0) > 0 then 'B'
    when coalesce(pct_catalogue, 0) >= 40 and sig3_n >= 2 then 'B'
    when coalesce(pct_split, 0) >= 25 and tl_n >= 3 then 'B'
    when coalesce(pct_personalised, 0) >= 60 and coalesce(pct_supplier_specs, 0) >= 60 then 'B'
    when coalesce(pct_icon, 0) >= 25 and coalesce(pct_personalised, 0) >= 50 then 'B'
    else 'C'
  end as tier,
  round((
      0.28 * coalesce(pct_china / 100.0, 0)
    + 0.18 * coalesce(pct_split / 100.0, 0)          -- the shipping-time tell
    + 0.14 * (coalesce(pct_catalogue, 0) / 100.0)
    + 0.12 * (coalesce(pct_personalised, 0) / 100.0)
    + 0.09 * (coalesce(pct_supplier_specs, 0) / 100.0)
    + 0.06 * coalesce(pct_howto / 100.0, 0)
    + 0.05 * coalesce(pct_icon / 100.0, 0)
    + 0.04 * coalesce(pct_discounted / 100.0, 0)
    + 0.04 * (coalesce(pct_device_range, 0) / 100.0)
  ) * 100, 0) as score
from base;

create unique index if not exists dropship_candidates_mv_pk   on public.dropship_candidates_mv (shop_name);
create index if not exists        dropship_candidates_mv_tier on public.dropship_candidates_mv (tier, score desc);

revoke all on public.shop_tells_mv         from anon;
revoke all on public.dropship_candidates_mv from anon;

create or replace function public.refresh_dropship_views()
returns void language plpgsql security definer as $$
begin
  refresh materialized view public.listing_sig_mv;
  refresh materialized view public.catalogue_sigs_mv;
  refresh materialized view public.shop_catalogue_mv;
  refresh materialized view public.shop_tells_mv;
  refresh materialized view public.dropship_candidates_mv;
end $$;

revoke all on function public.refresh_dropship_views() from anon;
