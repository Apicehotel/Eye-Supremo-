-- Contratto centrale «tipo voce» (variante (a) scelta da Domenico il
-- 2026-12-19): la classificazione deterministica del tipo di voce
-- (pattern `entry-type-patterns-v3`, stesse regole del classificatore
-- locale `backend/app/product_entry_classifier.py`) viene calcolata SUL
-- CENTRALE come VISTA DICHIARATA, indipendente dai gate di sync G2-G5.
--
-- - `eye_supremo.eye_central_entry_type(name)` classifica un nome con la
--   stessa precedenza del classificatore locale (ambiguità esplicita ->
--   fiscale -> spesa accessoria -> utenza -> servizio -> prodotto
--   fail-safe) e dichiara sempre `basis = 'central_calculated'` e la
--   versione dei pattern: NON sono decisioni locali dei PC (override
--   umani e classificazioni persistite restano locali finche' la sync
--   identita' non sara' attiva).
-- - `public.eye_central_entry_type(username, pin, name)`: RPC di sola
--   lettura per etichettare un singolo nome (scheda fornitore/dettaglio:
--   NON filtra nulla).
-- - `public.eye_central_product_page` e
--   `public.eye_central_product_top_purchases` vengono sostituite:
--   escludono dalle superfici prodotto i nomi la cui classe calcolata
--   non e' `prodotto` e DICHIARANO gli esclusi (`entry_type_filter`:
--   totale e conteggio per classe, versione, basis). Tutte le righe e i
--   nomi restano presenti nel catalogo centrale e raggiungibili dalle
--   superfici non filtrate (dettaglio prodotto, scheda fornitore).
--
-- Divergenze note Python <-> SQL (dichiarate, sottoinsieme affidabile):
-- - normalizzazione: Python usa NFKD + drop dei caratteri non ASCII;
--   SQL usa lower + translate degli accenti latini comuni e tratta ogni
--   altro carattere non [a-z0-9] come separatore. Su nomi con simboli o
--   alfabeti non latini la tokenizzazione puo' differire in casi esotici;
--   le frasi e i token delle regole v3 sono tutti latini semplici.
-- - nessuna regola v3 e' esclusa dalla replica: frasi, heads, codici
--   componente/UI/fasce e guardie sono trascritti 1:1 dal modulo Python
--   (test di parita' `supabase/tests/central_entry_type_test.ts` e
--   `backend/tests/test_central_entry_type_parity.py`).
--
-- Additiva e ripetibile: nessuna tabella esistente viene alterata.
-- NON applicata a produzione da questo slice: serve approvazione
-- esplicita separata (apply + verifica live).

create or replace function eye_supremo.eye_entry_type_normalize(p_name text)
returns text
language sql
immutable
as $$
  select trim(regexp_replace(
    regexp_replace(
      translate(lower(coalesce(p_name, '')),
        'àáâãäåæèéêëìíîïòóôõöøùúûüýÿñçß',
        'aaaaaaaeeeeiiiioooooouuuuyyncs'),
      '[^a-z0-9]+', ' ', 'g'),
    ' +', ' ', 'g'));
$$;

create or replace function eye_supremo._eye_entry_type_result(
  p_text text, p_type text, p_rule text, p_matched text)
returns jsonb
language sql
immutable
as $$
  select jsonb_build_object(
    'entry_type', p_type,
    'rule_id', p_rule,
    'matched_pattern', p_matched,
    'pattern_version', 'entry-type-patterns-v3',
    'basis', 'central_calculated',
    'normalized_name', p_text);
$$;

create or replace function eye_supremo._eye_entry_type_phrase(
  p_padded text, p_phrases text[])
returns text
language plpgsql
immutable
as $$
declare
  v_phrase text;
begin
  foreach v_phrase in array p_phrases loop
    if p_padded like '% ' || v_phrase || ' %' then
      return v_phrase;
    end if;
  end loop;
  return null;
end;
$$;

create or replace function eye_supremo.eye_central_entry_type(p_name text)
returns jsonb
language plpgsql
immutable
as $$
declare
  v_text text := eye_supremo.eye_entry_type_normalize(p_name);
  v_tokens text[] := case when v_text = '' then '{}'::text[]
                          else string_to_array(v_text, ' ') end;
  v_padded text := ' ' || v_text || ' ';
  v_first text := case when array_length(v_tokens, 1) is null then null
                       else v_tokens[1] end;
  v_matched text;
  v_rule record;
begin
  -- 1) Ambiguità esplicita (come il classificatore locale).
  if v_text = '' or v_text ~ '^[0-9 ]+$' then
    return eye_supremo._eye_entry_type_result(v_text, 'dubbio', 'uncertain_empty_or_code_only', null);
  end if;
  if v_text = any (ARRAY['','addebiti','addebiti vari','altri addebiti','altri addebiti e accrediti','articoli vari','articolo generico','descrizione generica','non specificato','prestazioni varie','prodotti vari','servizi a richiesta','servizi generici','servizi vari','servizio generico','varie','voce generica']::text[]) then
    return eye_supremo._eye_entry_type_result(v_text, 'dubbio', 'uncertain_generic_exact', v_text);
  end if;
  if array_length(v_tokens, 1) is not null and v_tokens <@ ARRAY['a','accrediti','accredito','addebiti','addebito','altre','altri','altro','generica','generici','generico','prestazione','prestazioni','richiesta','servizi','servizio','vari','varia','varie','vario','voce','voci']::text[] then
    return eye_supremo._eye_entry_type_result(v_text, 'dubbio', 'uncertain_generic_tokens', v_text);
  end if;

  -- 2) Guardia set fisici «servizio di piatti/...» = prodotto.
  v_matched := eye_supremo._eye_entry_type_phrase(v_padded, ARRAY['servizio da tavola','servizio di bicchieri','servizio di calici','servizio di pentole','servizio di piatti','servizio di posate','servizio di tazze']::text[]);
  if v_matched is not null then
    return eye_supremo._eye_entry_type_result(v_text, 'prodotto', 'product_physical_tableware_set', v_matched);
  end if;

  -- 3) Fiscale: frasi, poi token generico imposte/imposta.
  for v_rule in select * from (values     ('fiscal_tax_document', 'fiscale', ARRAY['documento integrativo','documento di integrazione','autofattura','reverse charge','split payment']::text[]),
    ('fiscal_tax_charge', 'fiscale', ARRAY['imposta di bollo','imposta di registro','imposta sostitutiva','imposte di bollo','imposte e tasse','marca da bollo','bollo su fattura','bollo in fattura','iva a debito','iva a credito']::text[])) as t(rule_id, entry_type, phrases) loop
    v_matched := eye_supremo._eye_entry_type_phrase(v_padded, v_rule.phrases);
    if v_matched is not null then
      return eye_supremo._eye_entry_type_result(v_text, v_rule.entry_type, v_rule.rule_id, v_matched);
    end if;
  end loop;
  if v_tokens && array['imposte']::text[] then
    return eye_supremo._eye_entry_type_result(v_text, 'fiscale', 'fiscal_tax_generic', 'imposte');
  elsif v_text = 'imposta' then
    return eye_supremo._eye_entry_type_result(v_text, 'fiscale', 'fiscal_tax_generic', 'imposta');
  end if;

  -- 4) Spesa accessoria: frasi (incasso/banca, mora, pedaggi, rettifiche).
  for v_rule in select * from (values     ('ancillary_collection_and_bank_fees', 'spesa_accessoria', ARRAY['spese incasso','spese di incasso','spesa incasso','spese bancarie','spese di tenuta conto','spese tenuta conto','commissioni bancarie','commissioni pos','commissioni di incasso','spese amministrative','diritti amministrativi','diritti di segreteria','diritti di istruttoria','spese di istruttoria','spese gestione pratica','spese postali']::text[]),
    ('ancillary_late_payment', 'spesa_accessoria', ARRAY['interessi di mora','interessi moratori','indennita di mora','spese di sollecito']::text[]),
    ('ancillary_toll', 'spesa_accessoria', ARRAY['pedaggio autostradale','pedaggi autostradali','pedaggio','pedaggi']::text[]),
    ('ancillary_price_adjustment', 'spesa_accessoria', ARRAY['sconto in fattura','sconto su fattura','sconto incondizionato','sconto commerciale','sconto cassa','sconto merce','sconto cliente','sconto fornitore','sconto applicato','sconti in fattura','sconti su fattura','sconti commerciali','abbuono in fattura','abbuono su fattura','abbuono commerciale','abbuono cliente','abbuono fornitore','storno fattura','storno su fattura','storno addebito','storno spese','storno operazione','arrotondamento attivo','arrotondamento passivo','arrotondamento in fattura','arrotondamento su fattura','arrotondamento sconto']::text[])) as t(rule_id, entry_type, phrases) loop
    v_matched := eye_supremo._eye_entry_type_phrase(v_padded, v_rule.phrases);
    if v_matched is not null then
      return eye_supremo._eye_entry_type_result(v_text, v_rule.entry_type, v_rule.rule_id, v_matched);
    end if;
  end loop;

  -- 5) Rettifiche di prezzo ancorate all'inizio del nome (v3).
  if v_first = any (ARRAY['abbuoni','abbuono','arrotondamenti','arrotondamento','sconti','sconto','storni','storno']::text[]) then
    return eye_supremo._eye_entry_type_result(v_text, 'spesa_accessoria', 'ancillary_price_adjustment_head', v_first);
  end if;

  -- 6) Codici componente gas / UI / fasce orarie con contesto.
  if v_tokens && array['ccr','cmem']::text[] and v_tokens && array['approvvigionamento','componente','gas']::text[] then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_gas_component_code',
      case when v_tokens && array['ccr']::text[] then 'ccr' else 'cmem' end);
  end if;
  if v_tokens && array['ui1','ui2','ui3']::text[] and v_tokens && ARRAY['acquedotto','componente','depurazione','fognatura','oneri','perequazione','quota','tariffa']::text[] then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_ui_component',
      case when v_tokens && array['ui1']::text[] then 'ui1'
           when v_tokens && array['ui2']::text[] then 'ui2' else 'ui3' end);
  end if;
  if v_tokens && array['f1','f2','f3']::text[] and v_tokens && array['energia','elettrica','elettrico']::text[] then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_energy_band',
      case when v_tokens && array['f1']::text[] then 'f1'
           when v_tokens && array['f2']::text[] then 'f2' else 'f3' end);
  end if;

  -- 7) Utenze: frasi.
  for v_rule in select * from (values     ('utility_equalization_and_system_charges', 'utenza', ARRAY['oneri perequazione','oneri di sistema','oneri sistema','oneri di gradualita e modulazione','componente perequazione']::text[]),
    ('utility_energy_and_gas_supply', 'utenza', ARRAY['spesa per la materia energia','spesa per la materia gas','spesa per l energia','spesa per il gas','materia energia','materia gas','energia attiva','energia reattiva','energia elettrica','fornitura energia elettrica','fornitura gas naturale','fornitura di energia','fornitura di gas','componente approvvigionamento','componente commercializzazione','componente materia','commercializzazione al dettaglio','dispacciamento','potenza impegnata','potenza disponibile','consumo energia','consumo gas']::text[]),
    ('utility_water_network', 'utenza', ARRAY['servizio idrico integrato','servizio idrico','tariffa acqua','tariffa acquedotto','tariffa fognatura','tariffa depurazione','quota acquedotto','quota fognatura','quota depurazione','consumo acqua potabile','canone acqua','canone acquedotto']::text[]),
    ('utility_fixed_and_meter_charges', 'utenza', ARRAY['quota fissa','quota consumo','quota energia','quota potenza','quota variabile','canone di misura','canone contatore']::text[])) as t(rule_id, entry_type, phrases) loop
    v_matched := eye_supremo._eye_entry_type_phrase(v_padded, v_rule.phrases);
    if v_matched is not null then
      return eye_supremo._eye_entry_type_result(v_text, v_rule.entry_type, v_rule.rule_id, v_matched);
    end if;
  end loop;

  -- 8) Utenze: heads di rete e carburante.
  if v_first = any (array['acquedotto','depurazione','fognatura']::text[]) then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_network_head', v_first);
  end if;
  if array_length(v_tokens, 1) >= 2 and v_tokens[1] = any (array['ui','ui1','ui2','ui3']::text[])
     and v_tokens[2] = any (array['acquedotto','depurazione','fognatura']::text[]) then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_network_head', v_tokens[1] || ' ' || v_tokens[2]);
  end if;
  if v_first = any (array['benzina','carburante','diesel','gasolio','gpl','metano']::text[]) then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_fuel_head', v_first);
  end if;
  if v_text = 'gas naturale' or v_text like 'gas naturale %' then
    return eye_supremo._eye_entry_type_result(v_text, 'utenza', 'utility_natural_gas_supply', 'gas naturale');
  end if;

  -- 9) Servizi: frasi, pasti hotel, heads, canone nudo.
  for v_rule in select * from (values     ('service_rental_and_subscription', 'servizio', ARRAY['canone di noleggio','canone di locazione','canone di assistenza','canone di manutenzione','canone software','canone annuale','canone annuo','canone mensile']::text[]),
    ('service_delivery_and_transport', 'servizio', ARRAY['servizio di consegna','servizio consegna','servizio di trasporto','servizio trasporto','contributo spese di trasporto','contributo spese di consegna','contributo spese di spedizione','contributo spese trasporto','contributo spese consegna','contributo spese spedizione','spese di trasporto','spese trasporto','spese di consegna','spese consegna','spese di spedizione','spese spedizione','costo di consegna','costi di consegna','costo consegna','costo di trasporto','costi di trasporto','costo trasporto','costo di spedizione','costo spedizione','addebito per trasporto','addebito trasporto','addebito per consegna','addebito consegna','addebito per spedizione','addebito spedizione','consegna a domicilio','trasporto merci','spedizione a domicilio']::text[]),
    ('service_named_work', 'servizio', ARRAY['servizio di assistenza','servizio di consulenza','servizio di installazione','servizio di lavanderia','servizio di manutenzione','servizio di pulizia','servizio lavanderia','servizio pulizia','intervento di assistenza','intervento di installazione','intervento di manutenzione','manutenzione ordinaria','manutenzione programmata','manutenzione straordinaria','pulizia locali','smaltimento rifiuti','lavanderia industriale']::text[])) as t(rule_id, entry_type, phrases) loop
    v_matched := eye_supremo._eye_entry_type_phrase(v_padded, v_rule.phrases);
    if v_matched is not null then
      return eye_supremo._eye_entry_type_result(v_text, v_rule.entry_type, v_rule.rule_id, v_matched);
    end if;
  end loop;
  if v_tokens && array['pasti']::text[] and v_tokens && array['hb','hotel']::text[] then
    return eye_supremo._eye_entry_type_result(v_text, 'servizio', 'service_hotel_meals', 'pasti');
  end if;
  if v_first = any (ARRAY['abbonamento','assistenza','autobus','canone','consegna','consegne','consulenza','corriere','corrieri','installazione','intervento','lavanderia','manodopera','manutenzione','noleggio','prestazione','prestazioni','pullman','servizi','servizio','smaltimento','spedizione','spedizioni','trasporti','trasporto']::text[]) then
    return eye_supremo._eye_entry_type_result(v_text, 'servizio', 'service_head', v_first);
  end if;
  if v_text = 'canone' then
    return eye_supremo._eye_entry_type_result(v_text, 'servizio', 'service_canone_bare', v_text);
  end if;

  -- 10) Fail-safe: prodotto.
  return eye_supremo._eye_entry_type_result(v_text, 'prodotto', 'product_no_non_product_pattern', null);
end;
$$;

-- RPC singola: etichetta (non filtra) un nome per le superfici non
-- prodotto (scheda fornitore, dettaglio), con basis dichiarata.
CREATE OR REPLACE FUNCTION public.eye_central_entry_type(p_username text, p_pin text, p_name text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions'
AS $function$
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;
  return (eye_supremo.eye_central_entry_type(p_name))
    || jsonb_build_object('name', coalesce(p_name, ''));
end;
$function$;

-- Catalogo centrale: solo nomi con classe calcolata `prodotto`; gli
-- esclusi sono dichiarati (totale e per classe) in `entry_type_filter`.
-- `total` conta i soli prodotti coerenti con la query (come in locale
-- con il filtro attivo): il totale ridotto non sembra un dato perso
-- perche' la risposta dichiara gli esclusi.
CREATE OR REPLACE FUNCTION public.eye_central_product_page(p_username text, p_pin text, p_query text DEFAULT ''::text, p_limit integer DEFAULT 200)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions'
AS $function$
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
          or c.canonical_name ilike '%' || p_query || '%'
          or coalesce(c.category, '') ilike '%' || p_query || '%'
          or coalesce(c.brand, '') ilike '%' || p_query || '%'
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

-- Top acquisti: classifica dei soli prodotti (classe calcolata), con
-- esclusi dichiarati tra i nomi con almeno un acquisto. `total` resta
-- il totale catalogo; `ranked` conta i soli prodotti con acquisti.
CREATE OR REPLACE FUNCTION public.eye_central_product_top_purchases(p_username text, p_pin text, p_limit integer DEFAULT 5)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions'
AS $function$
begin
  if not eye_supremo.eye_credentials_valid(p_username, p_pin) then
    raise exception 'Credenziali non valide';
  end if;

  return (
    with classified as (
      select
        c.canonical_name, c.category, c.brand, c.purchases,
        c.min_price, c.avg_price, c.max_price, c.price_unit,
        (eye_supremo.eye_central_entry_type(c.canonical_name) ->> 'entry_type') as entry_type
      from eye_supremo.eye_central_product_catalog c
      where c.purchases > 0
    )
    select jsonb_build_object(
      'items', coalesce((
        select jsonb_agg(to_jsonb(x))
        from (
          select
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
          order by purchases desc, canonical_name asc
          limit least(greatest(coalesce(p_limit, 5), 1), 100)
        ) x
      ), '[]'::jsonb),
      'total', (select count(*) from eye_supremo.eye_central_product_catalog),
      'ranked', (select count(*) from classified where entry_type = 'prodotto'),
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

-- Grant espliciti, senza EXECUTE ereditato da PUBLIC (stesso pattern
-- delle altre RPC centrali).
revoke all on function public.eye_central_entry_type(text,text,text) from public;
grant execute on function public.eye_central_entry_type(text,text,text) to anon, authenticated;
revoke all on function public.eye_central_product_page(text,text,text,integer) from public;
grant execute on function public.eye_central_product_page(text,text,text,integer) to anon, authenticated;
revoke all on function public.eye_central_product_top_purchases(text,text,integer) from public;
grant execute on function public.eye_central_product_top_purchases(text,text,integer) to anon, authenticated;
notify pgrst, 'reload schema';
