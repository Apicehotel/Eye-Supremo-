-- C1 sincronizzazione centrale identità prodotti.
-- Migrazione additiva e ripetibile: NON applicare a produzione senza gate G1
-- esplicito (backup verificato + approvazione Domenico). Le azioni gateway
-- restano disabilitate finché EYE_IDENTITY_SYNC_ENABLED non vale "true".
-- Nessuna fusione automatica e nessun last-writer-wins sono codificati qui:
-- i vincoli trasformano divergenze note in errori/conflitti espliciti per C4.

create schema if not exists eye_supremo;

create table if not exists eye_supremo.eye_identity_devices (
  device_id uuid primary key,
  display_name text not null check (char_length(btrim(display_name)) between 1 and 120),
  app_version text check (app_version is null or char_length(app_version) <= 64),
  contract_version text check (contract_version is null or char_length(contract_version) <= 64),
  first_seen_at timestamptz not null default now(),
  last_push_at timestamptz,
  last_pull_at timestamptz,
  last_acked_seq bigint not null default 0 check (last_acked_seq >= 0),
  revoked_at timestamptz
);

create table if not exists eye_supremo.eye_identity_products (
  product_uuid uuid primary key,
  canonical_name text not null check (char_length(btrim(canonical_name)) between 1 and 500),
  normalized_name text not null check (char_length(btrim(normalized_name)) between 1 and 500),
  category text check (category is null or char_length(category) <= 160),
  subcategory text check (subcategory is null or char_length(subcategory) <= 160),
  brand text check (brand is null or char_length(brand) <= 160),
  flavor text check (flavor is null or char_length(flavor) <= 160),
  content_quantity numeric(14,4) check (content_quantity is null or (content_quantity > 0 and content_quantity <= 1000000)),
  content_unit text check (content_unit is null or char_length(content_unit) <= 30),
  pieces_per_pack integer check (pieces_per_pack is null or (pieces_per_pack > 0 and pieces_per_pack <= 1000000)),
  sale_unit text check (sale_unit is null or char_length(sale_unit) <= 30),
  base_unit text check (base_unit is null or char_length(base_unit) <= 30),
  status text not null default 'active' check (status in ('active','archived','merged')),
  merged_into_uuid uuid references eye_supremo.eye_identity_products(product_uuid),
  identity_state text not null check (identity_state in ('confirmed','provisional','legacy')),
  source text check (source is null or char_length(source) <= 80),
  revision bigint not null default 1 check (revision > 0),
  created_by_device uuid references eye_supremo.eye_identity_devices(device_id),
  updated_by_device uuid references eye_supremo.eye_identity_devices(device_id),
  updated_by_user text check (updated_by_user is null or char_length(updated_by_user) <= 120),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  check (merged_into_uuid is null or merged_into_uuid <> product_uuid),
  check ((status = 'merged') = (merged_into_uuid is not null))
);
create index if not exists eye_identity_products_normalized_idx
  on eye_supremo.eye_identity_products(normalized_name);
create index if not exists eye_identity_products_status_normalized_idx
  on eye_supremo.eye_identity_products(status, normalized_name);
create index if not exists eye_identity_products_merged_into_idx
  on eye_supremo.eye_identity_products(merged_into_uuid) where merged_into_uuid is not null;

create table if not exists eye_supremo.eye_identity_aliases (
  alias_uuid uuid primary key,
  product_uuid uuid not null references eye_supremo.eye_identity_products(product_uuid),
  scope text not null check (scope in ('global','supplier')),
  supplier_key text check (supplier_key is null or char_length(btrim(supplier_key)) between 1 and 160),
  supplier_key_weak boolean not null default false,
  description text not null check (char_length(btrim(description)) between 1 and 1000),
  normalized text not null check (char_length(btrim(normalized)) between 1 and 1000),
  supplier_code text check (supplier_code is null or char_length(supplier_code) <= 160),
  supplier_code_normalized text check (supplier_code_normalized is null or char_length(supplier_code_normalized) <= 160),
  status text not null check (status in ('confirmed','rejected','superseded','expired')),
  method text check (method is null or char_length(method) <= 80),
  decided_by text check (decided_by is null or char_length(decided_by) <= 120),
  decided_at timestamptz,
  valid_from date,
  valid_to date,
  revision bigint not null default 1 check (revision > 0),
  created_by_device uuid references eye_supremo.eye_identity_devices(device_id),
  updated_by_device uuid references eye_supremo.eye_identity_devices(device_id),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  check ((scope = 'supplier') = (supplier_key is not null)),
  check (valid_from is null or valid_to is null or valid_from <= valid_to)
);
create index if not exists eye_identity_aliases_product_idx
  on eye_supremo.eye_identity_aliases(product_uuid, status);
-- Un solo alias confermato per ambito/fornitore/descrizione normalizzata.
-- coalesce rende anche l'ambito globale confrontabile senza fondere omonimi:
-- un secondo target divergente viola il vincolo e diventa conflitto in C4.
create unique index if not exists eye_identity_aliases_confirmed_scope_unique
  on eye_supremo.eye_identity_aliases(scope, coalesce(supplier_key,''), normalized)
  where status = 'confirmed';
create unique index if not exists eye_identity_aliases_confirmed_code_unique
  on eye_supremo.eye_identity_aliases(supplier_key, supplier_code_normalized)
  where status = 'confirmed' and scope = 'supplier' and supplier_code_normalized is not null;

create table if not exists eye_supremo.eye_identity_relationships (
  relationship_uuid uuid primary key,
  source_uuid uuid not null references eye_supremo.eye_identity_products(product_uuid),
  target_uuid uuid not null references eye_supremo.eye_identity_products(product_uuid),
  relation_type text not null check (relation_type in ('variant_of','not_same')),
  status text not null default 'confirmed' check (status in ('confirmed','superseded','expired')),
  method text check (method is null or char_length(method) <= 80),
  decided_by text check (decided_by is null or char_length(decided_by) <= 120),
  decided_at timestamptz,
  revision bigint not null default 1 check (revision > 0),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (source_uuid, target_uuid, relation_type),
  check (source_uuid <> target_uuid)
);
create index if not exists eye_identity_relationships_target_idx
  on eye_supremo.eye_identity_relationships(target_uuid, relation_type, status);

create table if not exists eye_supremo.eye_identity_decisions (
  decision_uuid uuid primary key,
  idempotency_key text unique check (idempotency_key is null or char_length(idempotency_key) between 1 and 200),
  action text not null check (action in ('confirm_same','assign_cluster','create_product_assign','create_product','mark_variants','mark_different','undo','merge','resolve_conflict','archive','unarchive')),
  actor text not null check (char_length(btrim(actor)) between 1 and 120),
  device_id uuid references eye_supremo.eye_identity_devices(device_id),
  source_key text check (source_key is null or char_length(source_key) <= 500),
  product_uuid uuid references eye_supremo.eye_identity_products(product_uuid),
  related_product_uuid uuid references eye_supremo.eye_identity_products(product_uuid),
  alias_uuid uuid references eye_supremo.eye_identity_aliases(alias_uuid),
  before_summary jsonb check (before_summary is null or jsonb_typeof(before_summary) = 'object'),
  after_summary jsonb check (after_summary is null or jsonb_typeof(after_summary) = 'object'),
  undo_of_uuid uuid references eye_supremo.eye_identity_decisions(decision_uuid),
  conflict_id bigint,
  created_at timestamptz not null default now(),
  check (undo_of_uuid is null or undo_of_uuid <> decision_uuid)
);
create index if not exists eye_identity_decisions_product_idx
  on eye_supremo.eye_identity_decisions(product_uuid, created_at);
create index if not exists eye_identity_decisions_source_idx
  on eye_supremo.eye_identity_decisions(source_key, created_at) where source_key is not null;

create table if not exists eye_supremo.eye_identity_product_configs (
  product_uuid uuid primary key references eye_supremo.eye_identity_products(product_uuid),
  display_name text check (display_name is null or char_length(display_name) <= 500),
  manufacturer text check (manufacturer is null or char_length(manufacturer) <= 240),
  category text check (category is null or char_length(category) <= 160),
  subcategory text check (subcategory is null or char_length(subcategory) <= 160),
  pieces_per_pack numeric(14,4) check (pieces_per_pack is null or (pieces_per_pack > 0 and pieces_per_pack <= 1000000)),
  normalization_unit text check (normalization_unit is null or char_length(normalization_unit) <= 30),
  revision bigint not null default 1 check (revision > 0),
  updated_by_device uuid references eye_supremo.eye_identity_devices(device_id),
  updated_by_user text check (updated_by_user is null or char_length(updated_by_user) <= 120),
  updated_at timestamptz not null default now()
);

create table if not exists eye_supremo.eye_identity_product_tracking (
  product_uuid uuid primary key references eye_supremo.eye_identity_products(product_uuid),
  enabled boolean not null default true,
  revision bigint not null default 1 check (revision > 0),
  updated_by_device uuid references eye_supremo.eye_identity_devices(device_id),
  updated_by_user text check (updated_by_user is null or char_length(updated_by_user) <= 120),
  updated_at timestamptz not null default now()
);

create table if not exists eye_supremo.eye_identity_changes (
  seq bigint generated always as identity primary key,
  event_uuid uuid not null unique,
  entity_type text not null check (entity_type in ('product','alias','relationship','decision','config','tracking','row_assertion','conflict')),
  entity_uuid uuid not null,
  revision bigint not null check (revision > 0),
  change_type text not null check (change_type in ('upsert','archive','merge','decision','undo','conflict_opened','conflict_resolved')),
  payload jsonb not null check (jsonb_typeof(payload) = 'object'),
  actor text check (actor is null or char_length(actor) <= 120),
  device_id uuid references eye_supremo.eye_identity_devices(device_id),
  base_revision bigint check (base_revision is null or base_revision >= 0),
  created_at timestamptz not null default now()
);
create index if not exists eye_identity_changes_entity_idx
  on eye_supremo.eye_identity_changes(entity_type, entity_uuid, seq);

create table if not exists eye_supremo.eye_identity_conflicts (
  conflict_id bigint generated always as identity primary key,
  conflict_type text not null check (conflict_type in (
    'alias_target_divergent','duplicate_product_candidate','archive_vs_confirm',
    'decision_vs_decision','config_divergent','row_assertion_divergent',
    'supplier_key_weak','undo_vs_later_decision'
  )),
  entity_type text not null check (entity_type in ('product','alias','relationship','decision','config','tracking','row_assertion')),
  entity_key text not null check (char_length(btrim(entity_key)) between 1 and 1000),
  incumbent jsonb not null check (jsonb_typeof(incumbent) = 'object'),
  challenger jsonb not null check (jsonb_typeof(challenger) = 'object'),
  status text not null default 'open' check (status in ('open','resolved','dismissed')),
  resolution_decision_uuid uuid references eye_supremo.eye_identity_decisions(decision_uuid),
  created_at timestamptz not null default now(),
  resolved_at timestamptz,
  resolved_by text check (resolved_by is null or char_length(resolved_by) <= 120),
  check ((status = 'open') = (resolved_at is null))
);
create unique index if not exists eye_identity_conflicts_open_unique
  on eye_supremo.eye_identity_conflicts(conflict_type, entity_key)
  where status = 'open';

-- FK differita logicamente: decisions nasce prima di conflicts nel piano.
do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conname = 'eye_identity_decisions_conflict_fk'
      and conrelid = 'eye_supremo.eye_identity_decisions'::regclass
  ) then
    alter table eye_supremo.eye_identity_decisions
      add constraint eye_identity_decisions_conflict_fk
      foreign key (conflict_id) references eye_supremo.eye_identity_conflicts(conflict_id);
  end if;
end $$;

create table if not exists eye_supremo.eye_identity_uuid_map (
  local_uuid uuid not null,
  device_id uuid references eye_supremo.eye_identity_devices(device_id),
  central_uuid uuid not null references eye_supremo.eye_identity_products(product_uuid),
  reason text not null check (reason in ('bootstrap_match','human_merge','duplicate_confirmed')),
  decided_by text check (decided_by is null or char_length(decided_by) <= 120),
  created_at timestamptz not null default now(),
  check (local_uuid <> central_uuid)
);
-- PK logica (local_uuid, device_id) con device_id nullable per mappa globale:
-- unique index su coalesce evita duplicati globali che una PK nullable non blocca.
create unique index if not exists eye_identity_uuid_map_unique
  on eye_supremo.eye_identity_uuid_map(
    local_uuid,
    coalesce(device_id, '00000000-0000-0000-0000-000000000000'::uuid)
  );
create index if not exists eye_identity_uuid_map_central_idx
  on eye_supremo.eye_identity_uuid_map(central_uuid);

-- Catalogo v2 derivato/rigenerabile (popolamento e switch UI restano C7/G5).
create table if not exists eye_supremo.eye_identity_product_catalog (
  product_uuid uuid primary key references eye_supremo.eye_identity_products(product_uuid),
  canonical_name text not null,
  normalized_name text not null,
  reliable_rows bigint not null default 0 check (reliable_rows >= 0),
  excluded_rows bigint not null default 0 check (excluded_rows >= 0),
  reliable_spend numeric(16,2) not null default 0,
  excluded_spend numeric(16,2) not null default 0,
  last_invoice_date date,
  refreshed_at timestamptz not null default now()
);
create index if not exists eye_identity_catalog_normalized_idx
  on eye_supremo.eye_identity_product_catalog(normalized_name);


-- Vincoli cross-field allineati al validatore gateway (difesa in profondità:
-- il DB rifiuta anche scritture che bypassano il gateway applicativo).
create or replace function eye_supremo.eye_identity_summary_valid(summary jsonb)
returns boolean language plpgsql immutable set search_path = '' as $$
declare k text; v jsonb;
begin
  if summary is null then return true; end if;
  if jsonb_typeof(summary) <> 'object' or pg_column_size(summary) > 2048 then return false; end if;
  for k, v in select * from jsonb_each(summary) loop
    if k not in ('product_uuid','related_product_uuid','alias_uuid','status',
                 'identity_state','match_status','match_band','relation_type',
                 'scope','action','method','normalization_unit','score',
                 'revision','base_revision','conflict_id','pieces_per_pack','enabled') then
      return false;
    end if;
    if jsonb_typeof(v) not in ('string','number','boolean','null') then return false; end if;
    if jsonb_typeof(v) = 'string' and (char_length(v #>> '{}') > 80 or (v #>> '{}') ~ '\s') then
      return false;
    end if;
  end loop;
  return true;
end $$;

-- Guard append-only: blocca update/delete su decisioni e change log anche
-- per il proprietario applicativo, non solo via grant.
create or replace function eye_supremo.eye_identity_append_only_guard()
returns trigger language plpgsql set search_path = '' as $$
begin
  raise exception 'eye_identity append-only: % non consentito su %', tg_op, tg_table_name
    using errcode = 'raise_exception';
end $$;
drop trigger if exists eye_identity_decisions_append_only on eye_supremo.eye_identity_decisions;
create trigger eye_identity_decisions_append_only
  before update or delete on eye_supremo.eye_identity_decisions
  for each row execute function eye_supremo.eye_identity_append_only_guard();
drop trigger if exists eye_identity_changes_append_only on eye_supremo.eye_identity_changes;
create trigger eye_identity_changes_append_only
  before update or delete on eye_supremo.eye_identity_changes
  for each row execute function eye_supremo.eye_identity_append_only_guard();

do $$
begin
  -- Azione decisione: nomi reali locali + azioni future centrali.
  alter table eye_supremo.eye_identity_decisions
    drop constraint if exists eye_identity_decisions_action_check;
  if not exists (select 1 from pg_constraint where conname='eye_identity_decisions_action_v2_check'
                 and conrelid='eye_supremo.eye_identity_decisions'::regclass) then
    alter table eye_supremo.eye_identity_decisions
      add constraint eye_identity_decisions_action_v2_check
      check (action in ('confirm_same','assign_cluster','create_product_assign',
                        'create_product','mark_variants','mark_different','undo',
                        'merge','resolve_conflict','archive','unarchive'));
  end if;
  if not exists (select 1 from pg_constraint where conname='eye_identity_decisions_undo_conflict_check'
                 and conrelid='eye_supremo.eye_identity_decisions'::regclass) then
    alter table eye_supremo.eye_identity_decisions
      add constraint eye_identity_decisions_undo_conflict_check
      check ((action = 'undo') = (undo_of_uuid is not null)
             and (action = 'resolve_conflict') = (conflict_id is not null)
             and (action not in ('create_product','create_product_assign','archive','unarchive','merge')
                  or product_uuid is not null)
             and (action <> 'merge' or (related_product_uuid is not null
                  and related_product_uuid <> product_uuid)));
  end if;
  if not exists (select 1 from pg_constraint where conname='eye_identity_decisions_summary_check'
                 and conrelid='eye_supremo.eye_identity_decisions'::regclass) then
    alter table eye_supremo.eye_identity_decisions
      add constraint eye_identity_decisions_summary_check
      check (eye_supremo.eye_identity_summary_valid(before_summary)
             and eye_supremo.eye_identity_summary_valid(after_summary));
  end if;
  -- Il check inline sulla lunghezza nella create table riceve automaticamente
  -- questo stesso nome: va sostituito, non saltato per esistenza, altrimenti
  -- source_key non hashato resterebbe accettato dal DB.
  alter table eye_supremo.eye_identity_decisions
    drop constraint if exists eye_identity_decisions_source_key_check;
  alter table eye_supremo.eye_identity_decisions
    add constraint eye_identity_decisions_source_key_check
    check (source_key is null or source_key ~ '^[a-f0-9]{64}$');
  -- Alias: globale senza codice fornitore, coppia codice/normalizzata coerente,
  -- stato terminale solo con revisione > 1 (transizione, non creazione).
  if not exists (select 1 from pg_constraint where conname='eye_identity_aliases_code_check'
                 and conrelid='eye_supremo.eye_identity_aliases'::regclass) then
    alter table eye_supremo.eye_identity_aliases
      add constraint eye_identity_aliases_code_check
      check ((scope <> 'global' or (supplier_code is null and supplier_code_normalized is null))
             and ((supplier_code is null) = (supplier_code_normalized is null))
             and (supplier_code is null or supplier_code_normalized =
                  upper(regexp_replace(btrim(supplier_code), '\s+', ' ', 'g')))
             and (status not in ('superseded','expired') or revision > 1));
  end if;
  if not exists (select 1 from pg_constraint where conname='eye_identity_relationships_terminal_check'
                 and conrelid='eye_supremo.eye_identity_relationships'::regclass) then
    alter table eye_supremo.eye_identity_relationships
      add constraint eye_identity_relationships_terminal_check
      check (status not in ('superseded','expired') or revision > 1);
  end if;
end $$;

-- Colonne identità sulle righe centrali esistenti. Guardate da esistenza tabella
-- per rendere la migrazione provabile anche su Postgres locale minimale; su
-- Supabase la tabella eye_supremo.eye_central_invoice_rows esiste già.
do $$
begin
  if to_regclass('eye_supremo.eye_central_invoice_rows') is not null then
    alter table eye_supremo.eye_central_invoice_rows
      add column if not exists row_key text,
      add column if not exists row_index integer,
      add column if not exists row_fingerprint text,
      add column if not exists supplier_code text,
      add column if not exists supplier_code_normalized text,
      add column if not exists product_uuid uuid,
      add column if not exists identity_state text,
      add column if not exists match_status text,
      add column if not exists match_band text,
      add column if not exists match_method text,
      add column if not exists identity_reliable boolean not null default false,
      add column if not exists identity_contract_version text,
      add column if not exists identity_revision bigint not null default 0,
      add column if not exists row_status text not null default 'current';

    if not exists (select 1 from pg_constraint where conname='eye_central_rows_identity_product_fk'
                   and conrelid='eye_supremo.eye_central_invoice_rows'::regclass) then
      alter table eye_supremo.eye_central_invoice_rows
        add constraint eye_central_rows_identity_product_fk
        foreign key (product_uuid) references eye_supremo.eye_identity_products(product_uuid);
    end if;
    if not exists (select 1 from pg_constraint where conname='eye_central_rows_row_status_check'
                   and conrelid='eye_supremo.eye_central_invoice_rows'::regclass) then
      alter table eye_supremo.eye_central_invoice_rows
        add constraint eye_central_rows_row_status_check
        check (row_status in ('current','superseded'));
    end if;
    if not exists (select 1 from pg_constraint where conname='eye_central_rows_identity_revision_check'
                   and conrelid='eye_supremo.eye_central_invoice_rows'::regclass) then
      alter table eye_supremo.eye_central_invoice_rows
        add constraint eye_central_rows_identity_revision_check
        check (identity_revision >= 0);
    end if;
    if not exists (select 1 from pg_constraint where conname='eye_central_rows_reliable_check'
                   and conrelid='eye_supremo.eye_central_invoice_rows'::regclass) then
      alter table eye_supremo.eye_central_invoice_rows
        add constraint eye_central_rows_reliable_check
        check (not identity_reliable or (
          product_uuid is not null
          and identity_state = 'confirmed'
          and match_status in ('confirmed','auto_high')
          and match_band = match_status
          and identity_contract_version = 'product-identity-v1'
        ));
    end if;
    create unique index if not exists eye_central_rows_current_row_key_unique
      on eye_supremo.eye_central_invoice_rows(invoice_id, row_key)
      where row_status = 'current' and row_key is not null;
    create index if not exists eye_central_rows_identity_product_idx
      on eye_supremo.eye_central_invoice_rows(product_uuid)
      where identity_reliable;
  end if;
end $$;

-- RLS chiusa: nessuna policy anon/authenticated. Revoche esplicite da
-- PUBLIC/anon/authenticated/service_role prima dei grant minimi, così anche
-- privilegi preesistenti più larghi vengono ricondotti al minimo C1.
do $$
declare
  t text;
  tables text[] := array[
    'eye_identity_devices','eye_identity_products','eye_identity_aliases',
    'eye_identity_relationships','eye_identity_decisions',
    'eye_identity_product_configs','eye_identity_product_tracking',
    'eye_identity_changes','eye_identity_conflicts','eye_identity_uuid_map',
    'eye_identity_product_catalog'
  ];
  sequences text[] := array[
    'eye_identity_changes_seq_seq','eye_identity_conflicts_conflict_id_seq'
  ];
begin
  foreach t in array tables loop
    execute format('alter table eye_supremo.%I enable row level security', t);
    execute format('revoke all on table eye_supremo.%I from public', t);
    if exists (select 1 from pg_roles where rolname = 'anon') then
      execute format('revoke all on table eye_supremo.%I from anon', t);
    end if;
    if exists (select 1 from pg_roles where rolname = 'authenticated') then
      execute format('revoke all on table eye_supremo.%I from authenticated', t);
    end if;
    if exists (select 1 from pg_roles where rolname = 'service_role') then
      execute format('revoke all on table eye_supremo.%I from service_role', t);
      if t in ('eye_identity_decisions','eye_identity_changes') then
        -- Append-only applicativo: solo select/insert (guard trigger sopra).
        execute format('grant select, insert on table eye_supremo.%I to service_role', t);
      else
        execute format('grant select, insert, update on table eye_supremo.%I to service_role', t);
      end if;
    end if;
  end loop;
  foreach t in array sequences loop
    execute format('revoke all on sequence eye_supremo.%I from public', t);
    if exists (select 1 from pg_roles where rolname = 'anon') then
      execute format('revoke all on sequence eye_supremo.%I from anon', t);
    end if;
    if exists (select 1 from pg_roles where rolname = 'authenticated') then
      execute format('revoke all on sequence eye_supremo.%I from authenticated', t);
    end if;
    if exists (select 1 from pg_roles where rolname = 'service_role') then
      execute format('revoke all on sequence eye_supremo.%I from service_role', t);
      execute format('grant usage, select on sequence eye_supremo.%I to service_role', t);
    end if;
  end loop;
  revoke all on function eye_supremo.eye_identity_summary_valid(jsonb) from public;
  revoke all on function eye_supremo.eye_identity_append_only_guard() from public;
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke all on function eye_supremo.eye_identity_summary_valid(jsonb) from anon;
    revoke all on function eye_supremo.eye_identity_append_only_guard() from anon;
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    revoke all on function eye_supremo.eye_identity_summary_valid(jsonb) from authenticated;
    revoke all on function eye_supremo.eye_identity_append_only_guard() from authenticated;
  end if;
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant execute on function eye_supremo.eye_identity_summary_valid(jsonb) to service_role;
    grant execute on function eye_supremo.eye_identity_append_only_guard() to service_role;
  end if;
end $$;
