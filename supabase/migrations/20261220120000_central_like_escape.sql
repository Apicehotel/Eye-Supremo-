-- Audit giro 3 (2026-12-20): wildcard LIKE neutralizzate nelle RPC di
-- ricerca centrale. `%`/`_` nel testo cercato sono letterali: la query
-- viene escapata in v_q (backslash, %, _) e usata nei pattern ilike;
-- i controlli di query vuota restano sul valore originale.
-- Solo definizioni: l'applicazione a produzione richiede approvazione
-- separata, come per le migrazioni precedenti.

CREATE OR REPLACE FUNCTION public.eye_central_product_page(p_username text, p_pin text, p_query text DEFAULT ''::text, p_limit integer DEFAULT 200)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions'
AS $function$
declare
  v_q text := replace(replace(replace(coalesce(p_query, ''), '\', '\\'), '%', '\%'), '_', '\_');
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;

  return (
    with classified as (
      select
        c.id, c.canonical_name, c.category, c.brand, c.purchases,
        c.min_price, c.avg_price, c.max_price, c.price_unit,
        (eye_supremo.eye_central_entry_type(c.canonical_name) ->> 'entry_type') as entry_type
      from eye_supremo.eye_central_product_catalog c
      where
        (
          coalesce(p_query, '') = ''
          or c.canonical_name ilike '%' || v_q || '%'
          or coalesce(c.category, '') ilike '%' || v_q || '%'
          or coalesce(c.brand, '') ilike '%' || v_q || '%'
        )
    ),
    grouped as (
      select
        id,
        canonical_name as nome_canonico,
        category as categoria,
        brand as marca,
        purchases,
        min_price,
        avg_price,
        max_price,
        price_unit,
        entry_type as tipo_voce,
        'central_calculated' as tipo_voce_basis,
        'entry-type-patterns-v3' as tipo_voce_pattern_version
      from classified
      where entry_type = 'prodotto'
    )
    select jsonb_build_object(
      'items', coalesce((select jsonb_agg(to_jsonb(x) order by x.nome_canonico) from (select * from grouped order by nome_canonico limit least(greatest(p_limit, 1), 500)) x), '[]'::jsonb),
      'total', (select count(*) from grouped),
      'entry_type_filter', jsonb_build_object(
        'enabled', true,
        'basis', 'central_calculated',
        'pattern_version', 'entry-type-patterns-v3',
        'excluded_total', (select count(*) from classified where entry_type <> 'prodotto'),
        'excluded_by_type', coalesce((
          select jsonb_object_agg(entry_type, n) from (
            select entry_type, count(*) as n from classified
            where entry_type <> 'prodotto' group by entry_type
          ) s), '{}'::jsonb)
      )
    )
  );
end;
$function$;
revoke all on function public.eye_central_product_page(text,text,text,integer) from public;
grant execute on function public.eye_central_product_page(text,text,text,integer) to anon, authenticated;

CREATE OR REPLACE FUNCTION public.eye_central_supplier_page(p_username text, p_pin text, p_query text DEFAULT ''::text, p_limit integer DEFAULT 2000)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions'
AS $function$
declare result jsonb; v_q text := replace(replace(replace(coalesce(p_query, ''), '\', '\\'), '%', '\%'), '_', '\_');
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then raise exception 'Credenziali non valide'; end if;
  select coalesce(jsonb_agg(to_jsonb(x) order by x.ragione_sociale), '[]'::jsonb) into result
  from (
    select s.id, s.ragione_sociale, s.partita_iva, s.codice_fiscale,
           count(i.id)::integer as invoice_count,
           coalesce(sum(case when i.total >= 0 then i.total else 0 end),0) as total_spent,
           coalesce(sum(case when i.total < 0 then i.total else 0 end),0) as credit_total,
           max(i.invoice_date) as last_invoice_date
    from eye_supremo.eye_central_suppliers s
    left join eye_supremo.eye_central_invoices i on i.supplier_id=s.id
    where coalesce(p_query,'') = ''
       or s.ragione_sociale ilike '%' || v_q || '%'
       or coalesce(s.partita_iva,'') ilike '%' || v_q || '%'
       or coalesce(s.codice_fiscale,'') ilike '%' || v_q || '%'
    group by s.id
    order by s.ragione_sociale
    limit least(greatest(coalesce(p_limit,2000),1),2000)
  ) x;
  return jsonb_build_object('items', result, 'total', (select count(*) from eye_supremo.eye_central_suppliers s where coalesce(p_query,'') = '' or s.ragione_sociale ilike '%' || v_q || '%' or coalesce(s.partita_iva,'') ilike '%' || v_q || '%' or coalesce(s.codice_fiscale,'') ilike '%' || v_q || '%'));
end; $function$
;
revoke all on function public.eye_central_supplier_page(text,text,text,integer) from public;
grant execute on function public.eye_central_supplier_page(text,text,text,integer) to anon, authenticated;

create or replace function public.eye_identity_product_page(
  p_username text, p_pin text, p_query text default '',
  p_limit integer default 200, p_offset integer default 0)
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
declare
  v_q text := replace(replace(replace(coalesce(p_query, ''), '\', '\\'), '%', '\%'), '_', '\_');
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
     or c.canonical_name ilike '%' || v_q || '%'
     or coalesce(p.category, '') ilike '%' || v_q || '%'
     or coalesce(p.brand, '') ilike '%' || v_q || '%';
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
       or c.canonical_name ilike '%' || v_q || '%'
       or coalesce(p.category, '') ilike '%' || v_q || '%'
       or coalesce(p.brand, '') ilike '%' || v_q || '%'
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

create or replace function public.eye_identity_catalog_compare(
  p_username text, p_pin text, p_query text default '')
returns jsonb language plpgsql security definer
set search_path to 'public', 'extensions' as $function$
declare
  v_q text := replace(replace(replace(coalesce(p_query, ''), '\', '\\'), '%', '\%'), '_', '\_');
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
     or c.canonical_name ilike '%' || v_q || '%';
  select count(*) into v_v2_total
  from eye_supremo.eye_identity_product_catalog c
  where coalesce(p_query, '') = ''
     or c.canonical_name ilike '%' || v_q || '%';
  select coalesce(jsonb_agg(to_jsonb(h) order by h.canonical_name), '[]'::jsonb)
  into v_homonyms
  from (
    select canonical_name, count(*) as uuid_count
    from eye_supremo.eye_identity_product_catalog
    where coalesce(p_query, '') = ''
       or canonical_name ilike '%' || v_q || '%'
    group by canonical_name having count(*) > 1
    order by canonical_name limit 200
  ) h;
  select coalesce(jsonb_agg(x.name order by x.name), '[]'::jsonb)
  into v_only_v1
  from (
    select distinct c.canonical_name as name
    from eye_supremo.eye_central_product_catalog c
    where (coalesce(p_query, '') = ''
        or c.canonical_name ilike '%' || v_q || '%')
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
        or c.canonical_name ilike '%' || v_q || '%')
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
           or c.canonical_name ilike '%' || v_q || '%')),
    'v2', jsonb_build_object(
      'catalog_version', 'uuid-v2', 'total', v_v2_total,
      'reliable_rows', (
        select coalesce(sum(reliable_rows), 0)
        from eye_supremo.eye_identity_product_catalog c
        where coalesce(p_query, '') = ''
           or c.canonical_name ilike '%' || v_q || '%'),
      'excluded_rows', (
        select coalesce(sum(excluded_rows), 0)
        from eye_supremo.eye_identity_product_catalog c
        where coalesce(p_query, '') = ''
           or c.canonical_name ilike '%' || v_q || '%')),
    'homonyms', v_homonyms,
    'names_only_in_v1', v_only_v1,
    'names_only_in_v2', v_only_v2,
    'divergences', v_divergences,
    'ordering', 'v1: canonical_name; v2: canonical_name, product_uuid');
end;
$function$;
revoke all on function public.eye_identity_catalog_compare(text, text, text) from public;
grant execute on function public.eye_identity_catalog_compare(text, text, text) to anon, authenticated;
