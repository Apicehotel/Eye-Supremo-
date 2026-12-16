-- C2 correzione revisione: primario esplicito, counter idempotente, indici.
-- Additiva/ripetibile; NON applicare a produzione senza gate G1.
alter table eye_supremo.eye_identity_devices
  add column if not exists is_primary boolean not null default false,
  add column if not exists owner_actor text
    check (owner_actor is null or char_length(btrim(owner_actor)) between 1 and 120),
  add column if not exists primary_claimed_at timestamptz;
create unique index if not exists eye_identity_devices_one_primary
  on eye_supremo.eye_identity_devices((true))
  where is_primary and revoked_at is null;

alter table eye_supremo.eye_identity_changes
  add column if not exists device_counter bigint
    check (device_counter is null or device_counter > 0);
create unique index if not exists eye_identity_changes_device_counter_unique
  on eye_supremo.eye_identity_changes(device_id, device_counter)
  where device_id is not null and device_counter is not null;

-- Niente indici alias ridondanti: normalized+status copre il clash per
-- descrizione, confirmed_code (sotto) quello per codice fornitore.
create index if not exists eye_identity_aliases_normalized_status_idx
  on eye_supremo.eye_identity_aliases(normalized, status);
create index if not exists eye_identity_decisions_undo_idx
  on eye_supremo.eye_identity_decisions(undo_of_uuid)
  where undo_of_uuid is not null;
create index if not exists eye_identity_decisions_source_action_idx
  on eye_supremo.eye_identity_decisions(source_key, action, created_at desc)
  where source_key is not null;
create index if not exists eye_identity_conflicts_status_created_idx
  on eye_supremo.eye_identity_conflicts(status, created_at desc);
-- Niente indice changes device+actor: nessuna query lo usa e l'unique
-- device+counter copre gia il prefisso device.

-- Riverifica C2: claim/revoca/trasferimento primario auditati, ledger
-- counter monotono (anche eventi conflict/rejected consumano il counter),
-- alias temporali sequenziali senza unique rigido che ignora validità.
alter table eye_supremo.eye_identity_devices
  add column if not exists primary_claimed_by text
    check (primary_claimed_by is null or char_length(btrim(primary_claimed_by)) between 1 and 120),
  add column if not exists revoked_by text
    check (revoked_by is null or char_length(btrim(revoked_by)) between 1 and 120),
  add column if not exists revoke_reason text
    check (revoke_reason is null or char_length(revoke_reason) <= 240);

create table if not exists eye_supremo.eye_identity_device_audit (
  audit_id bigint generated always as identity primary key,
  device_id uuid not null references eye_supremo.eye_identity_devices(device_id),
  action text not null check (action in (
    'register','primary_claim','primary_claim_denied','revoke',
    'primary_transfer_out','primary_transfer_in')),
  actor text not null check (char_length(btrim(actor)) between 1 and 120),
  related_device_id uuid references eye_supremo.eye_identity_devices(device_id),
  detail jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create index if not exists eye_identity_device_audit_device_created_idx
  on eye_supremo.eye_identity_device_audit(device_id, created_at desc);

create table if not exists eye_supremo.eye_identity_counter_ledger (
  device_id uuid not null references eye_supremo.eye_identity_devices(device_id),
  device_counter bigint not null check (device_counter > 0),
  event_uuid uuid not null,
  event_hash text not null check (event_hash ~ '^[a-f0-9]{64}$'),
  actor text not null check (char_length(btrim(actor)) between 1 and 120),
  created_at timestamptz not null default now(),
  primary key (device_id, device_counter),
  unique (event_uuid, device_counter)
);
-- Outcome recuperabile riprovato con counter nuovo: ledger append-only per
-- tentativo, non unico per event_uuid.
alter table eye_supremo.eye_identity_counter_ledger
  drop constraint if exists eye_identity_counter_ledger_event_uuid_key;
do $$
begin
  if not exists (select 1 from pg_constraint
                 where conname = 'eye_identity_counter_ledger_event_uuid_device_counter_key'
                   and conrelid = 'eye_supremo.eye_identity_counter_ledger'::regclass) then
    alter table eye_supremo.eye_identity_counter_ledger
      add constraint eye_identity_counter_ledger_event_uuid_device_counter_key
      unique (event_uuid, device_counter);
  end if;
end $$;
-- Niente indice ledger device+counter desc: la PK (device_id,
-- device_counter) copre gia prefisso e scansione inversa.

-- L'unicità alias confermato è temporale (valid_from/valid_to) e viene
-- imposta dal gateway serializzato con advisory lock; gli unique C1
-- bloccavano anche alias sequenziali non sovrapposti.
drop index if exists eye_supremo.eye_identity_aliases_confirmed_scope_unique;
drop index if exists eye_supremo.eye_identity_aliases_confirmed_code_unique;
create index if not exists eye_identity_aliases_confirmed_code_idx
  on eye_supremo.eye_identity_aliases(supplier_key, supplier_code_normalized)
  where status = 'confirmed' and scope = 'supplier' and supplier_code_normalized is not null;

-- Relazioni: terminale storico non blocca una nuova confirmed stessa coppia;
-- unicità solo tra confirmed (inverse/contraddittorie le decide il gateway).
alter table eye_supremo.eye_identity_relationships
  drop constraint if exists eye_identity_relationships_source_uuid_target_uuid_relation_key;
create unique index if not exists eye_identity_relationships_confirmed_pair_unique
  on eye_supremo.eye_identity_relationships(source_uuid, target_uuid, relation_type)
  where status = 'confirmed';

do $$
declare t text;
begin
  foreach t in array array['eye_identity_device_audit','eye_identity_counter_ledger'] loop
    execute format('alter table eye_supremo.%I enable row level security', t);
    execute format('revoke all on table eye_supremo.%I from public', t);
    if exists (select 1 from pg_roles where rolname='anon') then
      execute format('revoke all on table eye_supremo.%I from anon', t);
    end if;
    if exists (select 1 from pg_roles where rolname='authenticated') then
      execute format('revoke all on table eye_supremo.%I from authenticated', t);
    end if;
    if exists (select 1 from pg_roles where rolname='service_role') then
      execute format('revoke all on table eye_supremo.%I from service_role', t);
      execute format('grant select, insert on table eye_supremo.%I to service_role', t);
    end if;
  end loop;
  if exists (select 1 from pg_roles where rolname='service_role') then
    grant usage, select on sequence eye_supremo.eye_identity_device_audit_audit_id_seq to service_role;
  end if;
  revoke all on sequence eye_supremo.eye_identity_device_audit_audit_id_seq from public;
end $$;

-- Verifica finale C2: segreto dispositivo (solo hash), esiti evento stabili
-- per replay/conflict ed append-only completo sulle tabelle C2.
alter table eye_supremo.eye_identity_devices
  add column if not exists device_secret_hash text
    check (device_secret_hash is null or device_secret_hash ~ '^[a-f0-9]{64}$');

create table if not exists eye_supremo.eye_identity_event_outcomes (
  event_uuid uuid not null,
  device_id uuid not null references eye_supremo.eye_identity_devices(device_id),
  device_counter bigint not null check (device_counter > 0),
  event_hash text not null check (event_hash ~ '^[a-f0-9]{64}$'),
  content_hash text not null check (content_hash ~ '^[a-f0-9]{64}$'),
  status text not null check (status in ('accepted','duplicate','conflict','rejected')),
  code text not null check (char_length(code) between 1 and 120),
  seq bigint,
  revision integer,
  conflict_id bigint references eye_supremo.eye_identity_conflicts(conflict_id),
  actor text not null check (char_length(btrim(actor)) between 1 and 120),
  created_at timestamptz not null default now(),
  unique (device_id, device_counter),
  primary key (event_uuid, device_counter)
);
-- Migrazione da PK singola event_uuid: outcome recuperabili sono storia
-- append-only per tentativo (counter nuovo), mai update.
do $$
begin
  if exists (select 1 from pg_constraint
             where conname = 'eye_identity_event_outcomes_pkey'
               and conrelid = 'eye_supremo.eye_identity_event_outcomes'::regclass
               and cardinality(conkey) = 1) then
    alter table eye_supremo.eye_identity_event_outcomes
      drop constraint eye_identity_event_outcomes_pkey;
    alter table eye_supremo.eye_identity_event_outcomes
      add primary key (event_uuid, device_counter);
  end if;
end $$;
-- Niente indice outcomes device+counter desc: l'unique (device_id,
-- device_counter) copre gia prefisso e scansione inversa.
-- seq/revision outcome solo positivi o null. NOT VALID: applicabile anche
-- con eventuali righe seed preesistenti, imposto su ogni nuovo insert.
do $$
begin
  if not exists (select 1 from pg_constraint
                 where conname = 'eye_identity_event_outcomes_seq_positive'
                   and conrelid = 'eye_supremo.eye_identity_event_outcomes'::regclass) then
    alter table eye_supremo.eye_identity_event_outcomes
      add constraint eye_identity_event_outcomes_seq_positive
      check (seq is null or seq > 0) not valid;
  end if;
  if not exists (select 1 from pg_constraint
                 where conname = 'eye_identity_event_outcomes_revision_positive'
                   and conrelid = 'eye_supremo.eye_identity_event_outcomes'::regclass) then
    alter table eye_supremo.eye_identity_event_outcomes
      add constraint eye_identity_event_outcomes_revision_positive
      check (revision is null or revision > 0) not valid;
  end if;
end $$;
-- Convergenza su DB dove una bozza C2 precedente li aveva creati:
-- indici ridondanti rimossi (source_action copre il prefisso source_key
-- del vecchio decisions_source_idx C1).
drop index if exists eye_supremo.eye_identity_aliases_supplier_status_idx;
drop index if exists eye_supremo.eye_identity_aliases_confirmed_scope_idx;
drop index if exists eye_supremo.eye_identity_changes_device_actor_idx;
drop index if exists eye_supremo.eye_identity_counter_ledger_device_counter_idx;
drop index if exists eye_supremo.eye_identity_event_outcomes_device_counter_idx;
drop index if exists eye_supremo.eye_identity_decisions_source_idx;

create or replace function eye_supremo.eye_identity_append_only_guard()
returns trigger language plpgsql as $$
begin
  raise exception 'eye_identity_append_only' using errcode = '42501';
end $$;
revoke all on function eye_supremo.eye_identity_append_only_guard() from public;
do $$
declare t text; r text;
begin
  foreach t in array array['eye_identity_device_audit','eye_identity_counter_ledger','eye_identity_event_outcomes'] loop
    execute format('alter table eye_supremo.%I enable row level security', t);
    execute format('drop trigger if exists %I on eye_supremo.%I', t || '_append_only', t);
    execute format('create trigger %I before update or delete on eye_supremo.%I for each row execute function eye_supremo.eye_identity_append_only_guard()', t || '_append_only', t);
    foreach r in array array['public','anon','authenticated','service_role'] loop
      if r = 'public' or exists (select 1 from pg_roles where rolname=r) then
        execute format('revoke all on table eye_supremo.%I from %I', t, r);
      end if;
    end loop;
    if exists (select 1 from pg_roles where rolname='service_role') then
      execute format('grant select, insert on table eye_supremo.%I to service_role', t);
    end if;
  end loop;
  revoke all on sequence eye_supremo.eye_identity_device_audit_audit_id_seq from public;
  foreach r in array array['anon','authenticated','service_role'] loop
    if exists (select 1 from pg_roles where rolname=r) then
      execute format('revoke all on sequence eye_supremo.eye_identity_device_audit_audit_id_seq from %I', r);
    end if;
  end loop;
  if exists (select 1 from pg_roles where rolname='service_role') then
    grant usage, select on sequence eye_supremo.eye_identity_device_audit_audit_id_seq to service_role;
  end if;
end $$;

-- Verifica C2 403de67: coerenza outcome/device e indici evidence/recoverable.
-- Additiva/ripetibile, NOT VALID dove seed preesistenti potrebbero violarla;
-- i nuovi insert/update restano vincolati. NON applicare a produzione (G1).
do $$
begin
  alter table eye_supremo.eye_identity_devices
    drop constraint if exists eye_identity_devices_revoked_not_primary;
  alter table eye_supremo.eye_identity_devices
    add constraint eye_identity_devices_revoked_not_primary
    check (revoked_at is null or not is_primary) not valid;
  alter table eye_supremo.eye_identity_event_outcomes
    drop constraint if exists eye_identity_event_outcomes_coherence;
  alter table eye_supremo.eye_identity_event_outcomes
    add constraint eye_identity_event_outcomes_coherence
      check (
        (status = 'accepted' and seq is not null and revision is not null
          and code in ('accepted','accepted_existing_content',
                       'accepted_duplicate_candidate')
          and (code = 'accepted_duplicate_candidate' or conflict_id is null))
        or (status = 'duplicate' and seq is not null and revision is not null
          and code in ('duplicate_event','duplicate_content','duplicate_decision',
                       'duplicate_idempotency_key','duplicate_row_assertion'))
        or (status = 'conflict' and seq is null and revision is null
          and code not in ('accepted','accepted_existing_content',
                           'accepted_duplicate_candidate','duplicate_event',
                           'duplicate_content','duplicate_decision',
                           'duplicate_idempotency_key'))
        or (status = 'rejected' and seq is null and revision is null
          and conflict_id is null
          and code not in ('accepted','accepted_existing_content',
                           'accepted_duplicate_candidate','duplicate_event',
                           'duplicate_content','duplicate_decision',
                           'duplicate_idempotency_key'))
      ) not valid;
end $$;
create index if not exists eye_identity_aliases_referente_evidence_idx
  on eye_supremo.eye_identity_aliases(product_uuid, valid_from, valid_to)
  where status = 'confirmed' and coalesce(supplier_key_weak, false) = false;
create index if not exists eye_identity_decisions_alias_idx
  on eye_supremo.eye_identity_decisions(alias_uuid, created_at desc)
  where alias_uuid is not null;
create index if not exists eye_identity_event_outcomes_recoverable_idx
  on eye_supremo.eye_identity_event_outcomes(event_uuid, content_hash, device_counter desc);
create index if not exists eye_identity_conflicts_entity_status_idx
  on eye_supremo.eye_identity_conflicts(entity_type, entity_key, status);

-- Verifica C2 1c705ed: fingerprint evidenza cap consumata una volta.
alter table eye_supremo.eye_identity_event_outcomes
  add column if not exists cap_evidence_key text
    check (cap_evidence_key is null or cap_evidence_key ~ '^[a-f0-9]{64}$');
