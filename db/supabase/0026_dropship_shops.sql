-- 0026_dropship_shops.sql — find the shops running the "Etsy dropshipping with ChatGPT"
-- method: a supplier-catalogue product, personalised on request, listed with a wall of
-- icon/colour variations, photographed with AI mockups, and shipped direct from the
-- supplier when an order lands.
--
-- What the database can see, and therefore what this scores:
--   personalisation  the buyer must supply a name/text/photo -> the supplier does custom work
--   variation sprawl "choose your icon / pick your colour / 12 options" -> catalogue SKU sold as one listing
--   supplier specs   "Material:", "Package includes", "Processing time", "Ships from" -> copy written
--                    for a supplier catalogue, not for a handmade product
--   catalogue breadth many listings across several unrelated search terms, from one shop
-- It cannot see AI mockups or shipping origin — those need a listing visit, so the score
-- ranks candidates and never claims proof.
--
-- One row per listing is essential: listing_keywords is one row per (listing, keyword), so
-- joining it inside the shop aggregate multiplies every count and once produced 320 %
-- "share" values. Keyword facts come from a separate one-row-per-listing CTE.

drop view if exists public.dropship_shops cascade;

create view public.dropship_shops
with (security_invoker = true) as
with kw as (
  select etsy_id,
         count(distinct keyword)          as n_keywords,
         string_agg(distinct keyword, ', ') as kw_list
    from public.listing_keywords
   group by etsy_id
), base as (
  select l.shop_name,
         count(*)                                              as listings,
         max(kw.n_keywords)                                    as keywords,
         (array_agg(kw.kw_list order by length(kw.kw_list) desc))[1] as kw_list,
         percentile_cont(0.5) within group (order by l.price_usd)::numeric(8,2) as median_price,
         percentile_cont(0.5) within group (order by l.favorites)::numeric      as median_fav,
         percentile_cont(0.5) within group (order by l.reviews)::numeric        as median_reviews,
         min(l.first_seen)                                     as first_seen,
         count(*) filter (where l.title ~* '\y(personaliz|personaliz|custom name|custom text|add (a )?name|your name|your text|with name|name sign|monogram|initial)\y') as pers_n,
         count(*) filter (where l.title ~* '\y(choose|choice of|pick|select your|your choice|options?|colou?rs?|styles?|variations?|\d+ (icons?|designs?|styles?|colou?rs?))\y') as var_n,
         count(*) filter (where l.description ~* '\y(material(s)?\s*:|package include|what.s included|processing time|production time|dispatch|ships? from|made to order|delivery time|dimensions?\s*:)\y') as spec_n,
         count(*) filter (where l.description ~* '\y(ships? from (china|chinese)|made in china|cn warehouse)\y') as cn_n,
         (array_agg(l.title order by coalesce(l.favorites, 0) desc))[1] as top_title,
         (array_agg(l.etsy_id order by coalesce(l.favorites, 0) desc))[1] as top_listing
    from public.listings l
    left join kw on kw.etsy_id = l.etsy_id
   where l.shop_name is not null
   group by l.shop_name
  having count(*) >= 8
), scored as (
  select b.*,
         round(100.0 * pers_n / listings, 0) as pct_personalised,
         round(100.0 * var_n  / listings, 0) as pct_variations,
         round(100.0 * spec_n / listings, 0) as pct_supplier_specs,
         round(100.0 * cn_n   / listings, 0) as pct_china,
         least(1.0, keywords::numeric / 3)   as breadth,
         least(1.0, listings::numeric / 25)  as depth
    from base b
)
select shop_name, listings, keywords, kw_list, median_price, median_fav, median_reviews,
       first_seen, pct_personalised, pct_variations, pct_supplier_specs, pct_china,
       top_title, top_listing,
       round((
           0.32 * (pct_personalised   / 100.0)
         + 0.28 * (pct_variations     / 100.0)
         + 0.25 * (pct_supplier_specs / 100.0)
         + 0.10 * breadth
         + 0.05 * depth
       ) * 100, 0) as dropship_score
  from scored;

grant select on public.dropship_shops to authenticated;
revoke all on public.dropship_shops from anon;
