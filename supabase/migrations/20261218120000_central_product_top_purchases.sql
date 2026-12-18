-- Classifica completa dei prodotti piu' comprati (Home online).
-- La RPC eye_central_product_page restituisce al massimo 500 prodotti in
-- ordine alfabetico, senza offset ne' ordinamento per acquisti: una Top 5
-- calcolata nel browser su quel pool NON e' la classifica reale del
-- catalogo (verifica 2026-12-18: il primo vero arriva a 817 acquisti, il
-- massimo dentro il pool scaricabile e' 189). Questa migrazione espone
-- l'aggregazione dove vivono i dati: ordinamento per `purchases`
-- decrescente sull'intero catalogo centrale, lato server.
-- `purchases` e' la metrica dichiarata del catalogo: numero di righe
-- fattura in cui il prodotto compare (conteggio in
-- eye_refresh_product_catalog). Il catalogo non espone quantita' totali
-- ne' spesa per prodotto, quindi questa resta l'unica metrica d'acquisto.
-- Additiva e ripetibile: nessuna tabella esistente viene alterata.
-- NON applicata a produzione da questa PR: serve approvazione esplicita.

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
            price_unit
          from eye_supremo.eye_central_product_catalog
          where purchases > 0
          order by purchases desc, canonical_name asc
          limit least(greatest(coalesce(p_limit, 5), 1), 100)
        ) x
      ), '[]'::jsonb),
      -- Totale prodotti del catalogo e quanti hanno almeno un acquisto:
      -- la UI dichiara la base completa della classifica, non un pool.
      'total', (select count(*) from eye_supremo.eye_central_product_catalog),
      'ranked', (select count(*) from eye_supremo.eye_central_product_catalog
                 where purchases > 0)
    )
  );
end;
$function$;

-- Grant espliciti, senza EXECUTE ereditato da PUBLIC (stesso pattern
-- delle altre RPC centrali in 20261019212228_central_identity_sessions).
revoke all on function public.eye_central_product_top_purchases(text,text,integer) from public;
grant execute on function public.eye_central_product_top_purchases(text,text,integer) to anon, authenticated;
notify pgrst, 'reload schema';
