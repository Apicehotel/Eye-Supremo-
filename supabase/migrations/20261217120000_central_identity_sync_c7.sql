-- C7: catalogo online per UUID. Additivo/ripetibile: nessuna tabella
-- esistente viene alterata in modo distruttivo, le RPC per nome restano
-- invariate nella firma (il dettaglio fattura/prodotto filtra solo le
-- righe `superseded`, che da C6 non sono più consultabili come correnti).
-- Unica eccezione dichiarata: la vista di ricerca è un oggetto derivato
-- (nessun dato proprio) e viene ricreata con DROP + CREATE, perché in
-- produzione esisteva già in una forma senza `row_id` su cui
-- CREATE OR REPLACE VIEW fallisce (42P16); vedi la sezione vista.
-- Il catalogo v2 (eye_identity_product_catalog, creato in C1) è derivato
-- e rigenerabile: lo popola eye_identity_refresh_catalog(), eseguibile
-- solo da service_role / connessione server del gateway.
-- Lo switch della UI online a UUID resta il gate G5: questa migrazione
-- prepara dati e letture, non attiva nulla.

-- Motivo di esclusione di una riga corrente dal consumo economico v2:
-- null = inclusa (identità affidabile su prodotto attivo/confermato).
create or replace function eye_supremo.eye_identity_row_exclusion_reason(
  p_product_uuid uuid, p_identity_reliable boolean)
returns text language sql stable set search_path = '' as $$
  select case
    when p_product_uuid is null then 'missing_identity'
    when not exists (
      select 1 from eye_supremo.eye_identity_products p
      where p.product_uuid = p_product_uuid
        and p.status = 'active' and p.identity_state = 'confirmed')
      then 'product_not_active_or_confirmed'
    when not coalesce(p_identity_reliable, false) then 'identity_not_reliable'
    else null
  end;
$$;
revoke all on function eye_supremo.eye_identity_row_exclusion_reason(uuid, boolean)
  from public, anon, authenticated;

-- Refresh del catalogo v2: solo prodotti attivi e confermati, statistiche
-- solo da righe `current`. Le righe correnti con product_uuid verso un
-- prodotto in catalogo ma senza identità affidabile sono conteggiate
-- come escluse su quel prodotto; le altre esclusioni (senza identità o
-- verso prodotti non attivi/confermati) sono dichiarate dalla coverage.
create or replace function eye_supremo.eye_identity_refresh_catalog()
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare result jsonb;
begin
  delete from eye_supremo.eye_identity_product_catalog;
  insert into eye_supremo.eye_identity_product_catalog(
    product_uuid, canonical_name, normalized_name,
    reliable_rows, excluded_rows, reliable_spend, excluded_spend,
    last_invoice_date, refreshed_at)
  select p.product_uuid, p.canonical_name, p.normalized_name,
    coalesce(sum(case when r.identity_reliable then 1 else 0 end), 0),
    coalesce(sum(case when r.id is not null and not r.identity_reliable
                    then 1 else 0 end), 0),
    coalesce(sum(case when r.identity_reliable
                    then coalesce(r.line_total, 0) else 0 end), 0),
    coalesce(sum(case when r.id is not null and not r.identity_reliable
                    then coalesce(r.line_total, 0) else 0 end), 0),
    max(case when r.identity_reliable then i.invoice_date end),
    now()
  from eye_supremo.eye_identity_products p
  left join eye_supremo.eye_central_invoice_rows r
    on r.product_uuid = p.product_uuid and r.row_status = 'current'
  left join eye_supremo.eye_central_invoices i on i.id = r.invoice_id
  where p.status = 'active' and p.identity_state = 'confirmed'
  group by p.product_uuid, p.canonical_name, p.normalized_name;
  select jsonb_build_object(
    'products', count(*),
    'reliable_rows', coalesce(sum(reliable_rows), 0),
    'excluded_rows', coalesce(sum(excluded_rows), 0),
    'refreshed_at', max(refreshed_at))
  into result from eye_supremo.eye_identity_product_catalog;
  return coalesce(result, jsonb_build_object(
    'products', 0, 'reliable_rows', 0, 'excluded_rows', 0,
    'refreshed_at', null));
end;
$$;
revoke all on function eye_supremo.eye_identity_refresh_catalog()
  from public, anon, authenticated;
grant execute on function eye_supremo.eye_identity_refresh_catalog()
  to service_role;

-- Vista di ricerca centrale nel repo (prima definita solo fuori dalle
-- migrazioni): da C7 filtra le righe `superseded`, che restano conservate
-- e riferibili ma fuori da ricerca/dettaglio/consumo economico.
-- La vista è un oggetto derivato (nessun dato proprio) e viene ricreata
-- con DROP + CREATE, non con CREATE OR REPLACE: nella forma preesistente
-- in produzione (17 colonne, `original_description` dove C7 inserisce
-- `row_id`) CREATE OR REPLACE VIEW non può inserire/rinominare colonne
-- a metà elenco e fallisce con 42P16. La wrapper
-- public.eye_central_invoice_search, quando esiste E dipende da questa
-- vista (forma produzione: la richiama colonna per colonna), viene
-- rimossa prima e ricreata identica dopo (stesse 17 colonne, stesso
-- ordine); una wrapper indipendente da questa vista (forma storica
-- sulle tabelle `public`) non viene toccata. Ripetibile: con la vista
-- già in forma C7, DROP + CREATE produce la stessa definizione.
do $c7view$
begin
  if exists (
    select 1
    from pg_rewrite rw
    join pg_class wrapper on wrapper.oid = rw.ev_class
    join pg_namespace wn on wn.oid = wrapper.relnamespace
    join pg_depend d on d.objid = rw.oid and d.deptype = 'n'
    join pg_class main_view on main_view.oid = d.refobjid
    join pg_namespace mn on mn.oid = main_view.relnamespace
    where wn.nspname = 'public'
      and wrapper.relname = 'eye_central_invoice_search'
      and mn.nspname = 'eye_supremo'
      and main_view.relname = 'eye_central_invoice_search'
  ) then
    drop view public.eye_central_invoice_search;
    perform set_config('eye_c7.recreate_public_wrapper', 'yes', true);
  end if;
end $c7view$;
drop view if exists eye_supremo.eye_central_invoice_search;
create view eye_supremo.eye_central_invoice_search as
select i.id, i.source_hash, i.source_filename, i.invoice_number,
       i.invoice_date, i.taxable, i.vat, i.total, i.currency,
       i.destination_hotel, s.ragione_sociale as supplier_name,
       r.id as row_id, r.original_description, r.normalized_description,
       r.quantity, r.unit_price, r.line_total, r.analysis_status,
       r.product_uuid, r.identity_reliable, r.row_key
from eye_supremo.eye_central_invoices i
join eye_supremo.eye_central_suppliers s on s.id = i.supplier_id
join eye_supremo.eye_central_invoice_rows r on r.invoice_id = i.id
where r.row_status = 'current';
revoke all on eye_supremo.eye_central_invoice_search from anon, authenticated;
-- Ricreazione identica della wrapper public rimossa sopra (17 colonne
-- esplicite sulla vista eye_supremo, come nella forma produzione).
do $c7view$
begin
  if coalesce(current_setting('eye_c7.recreate_public_wrapper', true), '') = 'yes' then
    execute 'create view public.eye_central_invoice_search as
      select id, source_hash, source_filename, invoice_number, invoice_date,
             taxable, vat, total, currency, destination_hotel, supplier_name,
             original_description, normalized_description, quantity,
             unit_price, line_total, analysis_status
      from eye_supremo.eye_central_invoice_search';
  end if;
end $c7view$;

-- Dettaglio fattura v1: stessa firma e stesso risultato, ma le righe
-- `superseded` non compaiono più tra le righe correnti della fattura.
create or replace function public.eye_central_invoice_detail(
  p_username text, p_pin text, p_source_hash text)
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
declare result jsonb;
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then raise exception 'Credenziali non valide'; end if;
  select jsonb_build_object('id', i.id, 'source_hash', i.source_hash, 'source_filename', i.source_filename, 'invoice_number', i.invoice_number, 'invoice_date', i.invoice_date, 'taxable', i.taxable, 'vat', i.vat, 'total', i.total, 'currency', i.currency, 'destination_hotel', i.destination_hotel, 'extracted_text', i.extracted_text, 'supplier_name', s.ragione_sociale, 'supplier_vat', s.partita_iva, 'rows', coalesce((select jsonb_agg(jsonb_build_object('id', r.id, 'original_description', r.original_description, 'normalized_description', r.normalized_description, 'quantity', r.quantity, 'original_unit', r.original_unit, 'normalized_unit', r.normalized_unit, 'unit_price', r.unit_price, 'line_total', r.line_total, 'vat_rate', r.vat_rate, 'normalized_price', r.normalized_price, 'analysis_status', r.analysis_status, 'exclusion_reason', r.exclusion_reason) order by r.id) from eye_supremo.eye_central_invoice_rows r where r.invoice_id=i.id and r.row_status='current'), '[]'::jsonb)) into result from eye_supremo.eye_central_invoices i join eye_supremo.eye_central_suppliers s on s.id=i.supplier_id where i.source_hash=p_source_hash;
  return coalesce(result, '{}'::jsonb);
end; $function$;

-- Dettaglio prodotto v1 (per nome): stessa firma/risultato, history solo
-- da righe `current`.
create or replace function public.eye_central_product_detail(
  p_username text, p_pin text, p_canonical_name text)
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;

  return (
    select jsonb_build_object(
      'product', to_jsonb(c),
      'history', coalesce((
        select jsonb_agg(to_jsonb(h) order by h.invoice_date desc, h.invoice_number)
        from (
          select i.invoice_number, i.invoice_date, s.ragione_sociale as supplier_name,
            r.quantity, r.original_unit, r.unit_price, r.normalized_price,
            r.normalized_unit, r.line_total, i.source_hash
          from eye_supremo.eye_central_invoice_rows r
          join eye_supremo.eye_central_invoices i on i.id = r.invoice_id
          join eye_supremo.eye_central_suppliers s on s.id = i.supplier_id
          left join eye_supremo.eye_central_products p on p.id = r.product_id
          where r.analysis_status = 'product'
            and r.row_status = 'current'
            and coalesce(nullif(p.canonical_name, ''), nullif(r.normalized_description, ''), r.original_description) = p_canonical_name
        ) h
      ), '[]'::jsonb)
    )
    from eye_supremo.eye_central_product_catalog c
    where c.canonical_name = p_canonical_name
  );
end;
$function$;

-- Catalogo v2 per UUID: omonimi distinti restano righe distinte (chiave
-- UUID), paginazione con totale reale e offset, cap 500 dichiarato.
create or replace function public.eye_identity_product_page(
  p_username text, p_pin text, p_query text default '',
  p_limit integer default 200, p_offset integer default 0)
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
declare
  v_limit integer := least(greatest(coalesce(p_limit, 200), 1), 500);
  v_offset integer := greatest(coalesce(p_offset, 0), 0);
  v_total bigint;
  v_items jsonb;
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;
  select count(*) into v_total
  from eye_supremo.eye_identity_product_catalog c
  join eye_supremo.eye_identity_products p
    on p.product_uuid = c.product_uuid
  where coalesce(p_query, '') = ''
     or c.canonical_name ilike '%' || p_query || '%'
     or coalesce(p.category, '') ilike '%' || p_query || '%'
     or coalesce(p.brand, '') ilike '%' || p_query || '%';
  select coalesce(jsonb_agg(to_jsonb(x) order by x.canonical_name, x.product_uuid), '[]'::jsonb)
  into v_items
  from (
    select c.product_uuid, c.canonical_name, c.normalized_name,
      p.category, p.subcategory, p.brand, p.flavor,
      p.content_quantity, p.content_unit, p.pieces_per_pack,
      p.sale_unit, p.base_unit,
      c.reliable_rows, c.excluded_rows, c.reliable_spend, c.excluded_spend,
      c.last_invoice_date, c.refreshed_at
    from eye_supremo.eye_identity_product_catalog c
    join eye_supremo.eye_identity_products p
      on p.product_uuid = c.product_uuid
    where coalesce(p_query, '') = ''
       or c.canonical_name ilike '%' || p_query || '%'
       or coalesce(p.category, '') ilike '%' || p_query || '%'
       or coalesce(p.brand, '') ilike '%' || p_query || '%'
    order by c.canonical_name, c.product_uuid
    offset v_offset limit v_limit
  ) x;
  return jsonb_build_object(
    'items', v_items,
    'total', v_total,
    'limit', v_limit,
    'offset', v_offset,
    'rpc_limit', 500,
    'has_more', v_offset + jsonb_array_length(v_items) < v_total,
    'truncated', v_offset + jsonb_array_length(v_items) < v_total,
    'catalog_version', 'uuid-v2');
end;
$function$;
revoke all on function public.eye_identity_product_page(text, text, text, integer, integer) from public;
grant execute on function public.eye_identity_product_page(text, text, text, integer, integer) to anon, authenticated;

-- Dettaglio per UUID: alias confermati, config/tracking, history solo da
-- righe current affidabili; righe escluse dichiarate con motivo.
create or replace function public.eye_identity_product_detail(
  p_username text, p_pin text, p_product_uuid uuid)
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
declare
  v_product jsonb;
  v_history_total bigint := 0;
  v_excluded_total bigint := 0;
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;
  select to_jsonb(p) into v_product
  from (
    select product_uuid, canonical_name, normalized_name, category,
      subcategory, brand, flavor, content_quantity, content_unit,
      pieces_per_pack, sale_unit, base_unit, status, merged_into_uuid,
      identity_state, revision
    from eye_supremo.eye_identity_products
    where product_uuid = p_product_uuid
  ) p;
  if v_product is null then
    return jsonb_build_object('product', null, 'catalog', null,
      'aliases', '[]'::jsonb, 'history', '[]'::jsonb,
      'history_total', 0, 'excluded_rows', '[]'::jsonb,
      'excluded_total', 0, 'catalog_version', 'uuid-v2');
  end if;
  select count(*) into v_history_total
  from eye_supremo.eye_central_invoice_rows r
  where r.product_uuid = p_product_uuid and r.row_status = 'current'
    and r.identity_reliable;
  select count(*) into v_excluded_total
  from eye_supremo.eye_central_invoice_rows r
  where r.product_uuid = p_product_uuid and r.row_status = 'current'
    and eye_supremo.eye_identity_row_exclusion_reason(
          r.product_uuid, r.identity_reliable) is not null;
  return jsonb_build_object(
    'product', v_product,
    'catalog', (
      select to_jsonb(c) from (
        select reliable_rows, excluded_rows, reliable_spend,
          excluded_spend, last_invoice_date, refreshed_at
        from eye_supremo.eye_identity_product_catalog
        where product_uuid = p_product_uuid
      ) c),
    'aliases', coalesce((
      select jsonb_agg(to_jsonb(a) order by a.description)
      from (
        select alias_uuid, scope, supplier_key, description, supplier_code,
          status, method
        from eye_supremo.eye_identity_aliases
        where product_uuid = p_product_uuid and status = 'confirmed'
        order by description limit 200
      ) a), '[]'::jsonb),
    'config', (
      select to_jsonb(cf) from (
        select display_name, manufacturer, category, subcategory,
          pieces_per_pack, normalization_unit, revision
        from eye_supremo.eye_identity_product_configs
        where product_uuid = p_product_uuid
      ) cf),
    'tracking', (
      select to_jsonb(t) from (
        select enabled, revision
        from eye_supremo.eye_identity_product_tracking
        where product_uuid = p_product_uuid
      ) t),
    'history', coalesce((
      select jsonb_agg(to_jsonb(h) order by h.invoice_date desc, h.invoice_number)
      from (
        select i.invoice_number, i.invoice_date,
          s.ragione_sociale as supplier_name, r.quantity, r.original_unit,
          r.unit_price, r.normalized_price, r.normalized_unit, r.line_total,
          i.source_hash, r.row_key, r.match_status, r.match_method
        from eye_supremo.eye_central_invoice_rows r
        join eye_supremo.eye_central_invoices i on i.id = r.invoice_id
        join eye_supremo.eye_central_suppliers s on s.id = i.supplier_id
        where r.product_uuid = p_product_uuid and r.row_status = 'current'
          and r.identity_reliable
        order by i.invoice_date desc, i.invoice_number limit 500
      ) h), '[]'::jsonb),
    'history_total', v_history_total,
    'history_truncated', v_history_total > 500,
    'excluded_rows', coalesce((
      select jsonb_agg(to_jsonb(e) order by e.invoice_date desc, e.invoice_number)
      from (
        select i.invoice_number, i.invoice_date, r.line_total, r.row_key,
          eye_supremo.eye_identity_row_exclusion_reason(
            r.product_uuid, r.identity_reliable) as exclusion_reason
        from eye_supremo.eye_central_invoice_rows r
        join eye_supremo.eye_central_invoices i on i.id = r.invoice_id
        where r.product_uuid = p_product_uuid and r.row_status = 'current'
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) is not null
        order by i.invoice_date desc, i.invoice_number limit 500
      ) e), '[]'::jsonb),
    'excluded_total', v_excluded_total,
    'excluded_truncated', v_excluded_total > 500,
    'catalog_version', 'uuid-v2');
end;
$function$;
revoke all on function public.eye_identity_product_detail(text, text, uuid) from public;
grant execute on function public.eye_identity_product_detail(text, text, uuid) to anon, authenticated;

-- Coverage centrale: copertura affidabile ed esclusioni dichiarate per
-- motivo, righe superseded conteggiate a parte (mai nel consumo).
create or replace function public.eye_identity_coverage(
  p_username text, p_pin text)
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;
  return (
    select jsonb_build_object(
      'current_rows', count(*) filter (where r.row_status = 'current'),
      'superseded_rows', count(*) filter (where r.row_status = 'superseded'),
      'reliable_rows', count(*) filter (
        where r.row_status = 'current' and r.identity_reliable
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) is null),
      'reliable_spend', coalesce(sum(r.line_total) filter (
        where r.row_status = 'current' and r.identity_reliable
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) is null), 0),
      'excluded_rows', count(*) filter (
        where r.row_status = 'current'
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) is not null),
      'excluded_spend', coalesce(sum(r.line_total) filter (
        where r.row_status = 'current'
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) is not null), 0),
      'excluded_missing_identity', count(*) filter (
        where r.row_status = 'current'
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) = 'missing_identity'),
      'excluded_identity_not_reliable', count(*) filter (
        where r.row_status = 'current'
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable) = 'identity_not_reliable'),
      'excluded_product_not_active_or_confirmed', count(*) filter (
        where r.row_status = 'current'
          and eye_supremo.eye_identity_row_exclusion_reason(
                r.product_uuid, r.identity_reliable)
              = 'product_not_active_or_confirmed')
    ) from eye_supremo.eye_central_invoice_rows r
  ) || (
    select jsonb_build_object(
      'products_active_confirmed', count(*) filter (
        where status = 'active' and identity_state = 'confirmed'),
      'products_other_states', count(*) filter (
        where not (status = 'active' and identity_state = 'confirmed')),
      'open_conflicts', (
        select count(*) from eye_supremo.eye_identity_conflicts
        where status = 'open'),
      'catalog_products', (
        select count(*) from eye_supremo.eye_identity_product_catalog),
      'catalog_refreshed_at', (
        select max(refreshed_at)
        from eye_supremo.eye_identity_product_catalog),
      'catalog_version', 'uuid-v2')
    from eye_supremo.eye_identity_products
  );
end;
$function$;
revoke all on function public.eye_identity_coverage(text, text) from public;
grant execute on function public.eye_identity_coverage(text, text) to anon, authenticated;

-- Confronto shadow v1 (per nome) vs v2 (per UUID): stessi filtri, totali
-- dichiarati per entrambe le versioni e divergenze spiegate con codici
-- macchina. Nessuno switch: serve a leggere le differenze prima del G5.
create or replace function public.eye_identity_catalog_compare(
  p_username text, p_pin text, p_query text default '')
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
declare
  v_v1_total bigint := 0;
  v_v2_total bigint := 0;
  v_homonyms jsonb := '[]'::jsonb;
  v_only_v1 jsonb := '[]'::jsonb;
  v_only_v2 jsonb := '[]'::jsonb;
  v_divergences jsonb := '[]'::jsonb;
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;
  select count(*) into v_v1_total
  from eye_supremo.eye_central_product_catalog c
  where coalesce(p_query, '') = ''
     or c.canonical_name ilike '%' || p_query || '%';
  select count(*) into v_v2_total
  from eye_supremo.eye_identity_product_catalog c
  where coalesce(p_query, '') = ''
     or c.canonical_name ilike '%' || p_query || '%';
  select coalesce(jsonb_agg(to_jsonb(h) order by h.canonical_name), '[]'::jsonb)
  into v_homonyms
  from (
    select canonical_name, count(*) as uuid_count
    from eye_supremo.eye_identity_product_catalog
    where coalesce(p_query, '') = ''
       or canonical_name ilike '%' || p_query || '%'
    group by canonical_name having count(*) > 1
    order by canonical_name limit 200
  ) h;
  select coalesce(jsonb_agg(x.name order by x.name), '[]'::jsonb)
  into v_only_v1
  from (
    select distinct c.canonical_name as name
    from eye_supremo.eye_central_product_catalog c
    where (coalesce(p_query, '') = ''
        or c.canonical_name ilike '%' || p_query || '%')
      and not exists (
        select 1 from eye_supremo.eye_identity_product_catalog v2
        where v2.normalized_name = lower(btrim(c.canonical_name)))
    order by name limit 200
  ) x;
  select coalesce(jsonb_agg(x.name order by x.name), '[]'::jsonb)
  into v_only_v2
  from (
    select distinct c.canonical_name as name
    from eye_supremo.eye_identity_product_catalog c
    where (coalesce(p_query, '') = ''
        or c.canonical_name ilike '%' || p_query || '%')
      and not exists (
        select 1 from eye_supremo.eye_central_product_catalog v1
        where lower(btrim(v1.canonical_name)) = c.normalized_name)
    order by name limit 200
  ) x;
  if jsonb_array_length(v_homonyms) > 0 then
    v_divergences := v_divergences || '["homonyms_split_in_v2"]'::jsonb;
  end if;
  if jsonb_array_length(v_only_v1) > 0 then
    v_divergences := v_divergences || '["names_without_reliable_identity_in_v2"]'::jsonb;
  end if;
  if jsonb_array_length(v_only_v2) > 0 then
    v_divergences := v_divergences || '["uuid_products_not_in_v1_name_catalog"]'::jsonb;
  end if;
  if v_v1_total = v_v2_total and jsonb_array_length(v_divergences) = 0 then
    v_divergences := '["none"]'::jsonb;
  end if;
  return jsonb_build_object(
    'query', coalesce(p_query, ''),
    'v1', jsonb_build_object(
      'catalog_version', 'name-v1', 'total', v_v1_total,
      'purchases', (
        select coalesce(sum(purchases), 0)
        from eye_supremo.eye_central_product_catalog c
        where coalesce(p_query, '') = ''
           or c.canonical_name ilike '%' || p_query || '%')),
    'v2', jsonb_build_object(
      'catalog_version', 'uuid-v2', 'total', v_v2_total,
      'reliable_rows', (
        select coalesce(sum(reliable_rows), 0)
        from eye_supremo.eye_identity_product_catalog c
        where coalesce(p_query, '') = ''
           or c.canonical_name ilike '%' || p_query || '%'),
      'excluded_rows', (
        select coalesce(sum(excluded_rows), 0)
        from eye_supremo.eye_identity_product_catalog c
        where coalesce(p_query, '') = ''
           or c.canonical_name ilike '%' || p_query || '%')),
    'homonyms', v_homonyms,
    'names_only_in_v1', v_only_v1,
    'names_only_in_v2', v_only_v2,
    'divergences', v_divergences,
    'ordering', 'v1: canonical_name; v2: canonical_name, product_uuid');
end;
$function$;
revoke all on function public.eye_identity_catalog_compare(text, text, text) from public;
grant execute on function public.eye_identity_catalog_compare(text, text, text) to anon, authenticated;
