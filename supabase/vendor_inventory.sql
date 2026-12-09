-- Stock Amazon Vendor per ASIN (Amazon.it)
-- Fonte: report SP-API GET_VENDOR_INVENTORY_REPORT (source = 'api')
--        oppure export CSV da Vendor Central → Retail Analytics → Inventory (source = 'csv')
-- Un record per account Vendor, vista distributore, ASIN e settimana (domenica–sabato).
-- Eseguito nel SQL editor di Supabase il 09/12/2026.

create table if not exists public.vendor_inventory (
  id               bigserial primary key,
  vendor_account   text not null default 'HCS',
  distributor_view text not null default 'MANUFACTURING'
                   check (distributor_view in ('MANUFACTURING', 'SOURCING')),
  asin             text not null,
  product_id       bigint references public.products(id) on delete set null,
  period_start     date not null,
  period_end       date not null,
  sellable_units   integer,
  unsellable_units integer,
  open_po_units    integer,
  source           text not null check (source in ('api', 'csv')),
  imported_at      timestamptz not null default now(),
  imported_by      text,
  unique (vendor_account, distributor_view, asin, period_end)
);

create index if not exists vendor_inventory_asin_idx on public.vendor_inventory (asin, period_end desc);

alter table public.vendor_inventory enable row level security;

drop policy if exists "read_vendor_inventory" on public.vendor_inventory;
create policy "read_vendor_inventory" on public.vendor_inventory
  for select to authenticated using (true);

-- caricamento del CSV dalla dashboard (utenti con login)
drop policy if exists "insert_vendor_inventory" on public.vendor_inventory;
create policy "insert_vendor_inventory" on public.vendor_inventory
  for insert to authenticated with check (source = 'csv');

drop policy if exists "update_vendor_inventory" on public.vendor_inventory;
create policy "update_vendor_inventory" on public.vendor_inventory
  for update to authenticated using (source = 'csv') with check (source = 'csv');

-- Ultimo valore per ASIN (vista distributore MANUFACTURING), con lo stato rispetto alle offerte Amazon
create or replace view public.v_vendor_inventory_latest
with (security_invoker = true) as
with lv as (
  select distinct on (vi.vendor_account, vi.asin) vi.*
  from public.vendor_inventory vi
  where vi.distributor_view = 'MANUFACTURING'
  order by vi.vendor_account, vi.asin, vi.period_end desc, vi.imported_at desc
),
amz as (
  -- offerta di Amazon (venditore Amazon.it) rilevata negli ultimi 10 giorni
  select l.product_id, min(l.price) as amazon_price, max(l.observed_at) as amazon_seen
  from public.v_latest l
  where l.site_code = 'amazon'
    and l.seller_id = 'A11IL2PNWYJU7H'
    and l.price is not null
    and l.observed_at > now() - interval '10 days'
  group by l.product_id
)
select
  lv.vendor_account, lv.asin, coalesce(lv.product_id, p.id) as product_id, p.name as product_name, p.variant,
  lv.period_start, lv.period_end, lv.sellable_units, lv.unsellable_units, lv.open_po_units,
  lv.source, lv.imported_at, amz.amazon_price, amz.amazon_seen,
  case
    when coalesce(lv.sellable_units, 0) = 0 and coalesce(lv.open_po_units, 0) > 0 then 'senza stock, ordine aperto'
    when coalesce(lv.sellable_units, 0) = 0 then 'senza stock'
    when amz.product_id is null then 'in stock, non in vendita da Amazon'
    else 'in stock e in vendita'
  end as stato
from lv
left join public.products p on p.asin = lv.asin
left join amz on amz.product_id = coalesce(lv.product_id, p.id);
