-- 0027 — catalogue fingerprint: the same supplier product listed by many shops.
--
-- The video's method is "find a proven product, then list that product". Two shops selling the
-- same product under near-identical titles is the fingerprint of a shared supplier catalogue,
-- and it is computable from data we already hold — no extra page loads.
--
-- A title signature strips search-stuffing noise (device models, numbers, "for", "case") so
-- "Personalized Wooden Name Puzzle for Kids Custom Baby Name Toy" and "Custom Wooden Name
-- Puzzle Baby Shower Gift Personalized" collapse together.
--
-- Matviews cannot take security_invoker, so anon gets no grant at all instead.
--
-- Materialised: the regex pass over ~48k titles must not run per request. Plain (non-concurrent)
-- refresh keeps it callable from plpgsql; the tables are small enough for the brief lock.

drop materialized view if exists public.dropship_candidates_mv;
drop materialized view if exists public.shop_catalogue_mv;
drop materialized view if exists public.catalogue_sigs_mv;
drop materialized view if exists public.listing_sig_mv;
drop view if exists public.dropship_candidates;
drop view if exists public.shop_catalogue;
drop view if exists public.catalogue_sigs;
drop view if exists public.listing_sig;

-- 1. one row per listing with its normalised title signature
create materialized view public.listing_sig_mv as
select
  l.etsy_id,
  l.shop_name,
  l.price_usd,
  l.shipping_origin,
  l.title,
  btrim(regexp_replace(
    regexp_replace(
      regexp_replace(
        regexp_replace(lower(l.title),
          '\y(iphone|samsung|galaxy|pixel|pro|max|plus|case|cover|for|and|with|the|a|an|of|to|in|my|your)\y',
          ' ', 'g'),
        '\d+', ' ', 'g'),
      '[^a-z ]+', ' ', 'g'),
    '\s+', ' ', 'g'), ' ') as sig
from public.listings l
where l.title is not null and l.shop_name is not null;

create unique index if not exists listing_sig_mv_pk  on public.listing_sig_mv (etsy_id);
create index if not exists        listing_sig_mv_sig on public.listing_sig_mv (sig);

-- 2. signatures whose product is sold by more than one shop
create materialized view public.catalogue_sigs_mv as
select
  sig,
  count(*)                                                          as listings,
  count(distinct shop_name)                                         as shops,
  round(percentile_cont(0.5) within group (order by nullif(price_usd, 0))::numeric, 2) as median_price,
  count(*) filter (where shipping_origin in ('CN','HK','SG','TW'))   as cn_listings
from public.listing_sig_mv
where length(sig) >= 18               -- short signatures collapse unrelated products
group by sig
having count(distinct shop_name) >= 2;

create unique index if not exists catalogue_sigs_mv_pk on public.catalogue_sigs_mv (sig);

-- 3. per shop: how much of its catalogue looks like a shared supplier list
create materialized view public.shop_catalogue_mv as
with joined as (
  select n.shop_name, n.etsy_id, n.sig, s.shops, s.median_price
    from public.listing_sig_mv n
    join public.catalogue_sigs_mv s using (sig)
   where length(n.sig) >= 18
)
select
  shop_name,
  count(*)                                                        as listings,
  count(distinct sig)                                             as sig_n,
  count(*) filter (where shops >= 3)                              as sig3_n,
  count(*) filter (where shops >= 5)                              as sig5_n,
  round(100.0 * count(*) filter (where shops >= 3) / count(*), 0) as pct_catalogue,
  max(shops)                                                      as max_shops_in_sig,
  min(median_price)                                               as cheapest_sig_price
from joined
group by shop_name;

create unique index if not exists shop_catalogue_mv_pk on public.shop_catalogue_mv (shop_name);

-- 4. the candidate board: evidence layers, tier, score
create materialized view public.dropship_candidates_mv as
with base as (
  select d.*,
         coalesce(c.sig_n, 0)            as sig_n,
         coalesce(c.sig3_n, 0)           as sig3_n,
         coalesce(c.sig5_n, 0)           as sig5_n,
         coalesce(c.pct_catalogue, 0)    as pct_catalogue,
         coalesce(c.max_shops_in_sig, 0) as max_shops_in_sig
    from public.dropship_shops d
    left join public.shop_catalogue_mv c using (shop_name)
)
select
  shop_name, listings, keywords, kw_list, top_title, top_listing,
  median_price, median_fav, median_reviews,
  pct_china, pct_personalised, pct_variations, pct_supplier_specs, pct_device_range,
  sig_n, sig3_n, sig5_n, pct_catalogue, max_shops_in_sig,
  case
    when coalesce(pct_china, 0) >= 50 then 'A'
    when coalesce(pct_china, 0) >  0
      or (pct_catalogue >= 40 and sig3_n >= 2) then 'B'
    when coalesce(pct_personalised, 0) >= 60
      and coalesce(pct_supplier_specs, 0) >= 60 then 'B'
    else 'C'
  end as tier,
  round((
      0.34 * coalesce(pct_china / 100.0, 0)
    + 0.22 * (coalesce(pct_catalogue, 0) / 100.0)
    + 0.16 * (coalesce(pct_personalised, 0) / 100.0)
    + 0.10 * (coalesce(pct_variations, 0) / 100.0)
    + 0.10 * (coalesce(pct_supplier_specs, 0) / 100.0)
    + 0.08 * (coalesce(pct_device_range, 0) / 100.0)
  ) * 100, 0) as score
from base;

create unique index if not exists dropship_candidates_mv_pk   on public.dropship_candidates_mv (shop_name);
create index if not exists        dropship_candidates_mv_tier on public.dropship_candidates_mv (tier, score desc);


revoke all on public.listing_sig_mv         from anon;
revoke all on public.catalogue_sigs_mv      from anon;
revoke all on public.shop_catalogue_mv      from anon;
revoke all on public.dropship_candidates_mv from anon;

create or replace function public.refresh_dropship_views()
returns void language plpgsql security definer as $$
begin
  refresh materialized view public.listing_sig_mv;
  refresh materialized view public.catalogue_sigs_mv;
  refresh materialized view public.shop_catalogue_mv;
  refresh materialized view public.dropship_candidates_mv;
end $$;

revoke all on function public.refresh_dropship_views() from anon;
