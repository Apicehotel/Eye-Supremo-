"""Regressioni riverifica C2 0105800: soli dati inventati."""
from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal

from sqlalchemy import select

from app.identity_sync import (
    alias_payload,
    decision_payload,
    enqueue_event,
    product_payload,
    push_identity_sync,
    set_sync_mode,
    snapshot_events,
    supplier_key,
    sync_diagnostics,
)
from app.models import (
    AppSetting,
    IdentityOutbox,
    IdentitySyncEntityState,
    Product,
    ProductAlias,
    ProductMatchDecision,
    Supplier,
)
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed


def test_terminale_pre_push_cancella_pending_mai_tentato(db):
    _supplier, _product_row, _other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    assert db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == alias.uuid)) is not None
    alias.status = "superseded"
    alias.confirmed = False
    db.commit()
    # Mai visto dal centrale: nessun terminale base_revision=0 da rifiutare.
    assert db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == alias.uuid)) is None


def test_off_on_stale_cancellato_e_tombstone_ackato(db):
    _supplier, product, _other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    set_sync_mode(db, "off", actor="utente-inventato")
    alias.status = "suggested"
    alias.confirmed = False
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    terminal = db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == alias.uuid,
        IdentityOutbox.status == "pending")).all()
    assert terminal and json.loads(terminal[-1].payload_json)["status"] == "superseded"
    assert terminal[-1].base_revision == 1
    # Prodotto ackato cancellato in off: tombstone archive da ultimo payload.
    standalone = _product(db, "Prodotto inventato standalone 300 g")
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    standalone_uuid = standalone.uuid
    set_sync_mode(db, "off", actor="utente-inventato")
    db.delete(standalone)
    db.commit()
    snapshot = snapshot_events(db, actor="utente-inventato")
    assert any(kind == "product" and payload.get("product_uuid") == standalone_uuid
               and payload.get("status") == "archived" for kind, payload in snapshot)


def test_downgrade_prodotto_ackato_riasserito_per_conflitto(db):
    _supplier, product, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    product.identity_state = "provisional"
    product.source = None
    db.commit()
    pending = db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == product.uuid,
        IdentityOutbox.status == "pending")).all()
    # Mai downgrade silenzioso: riasserzione referenced -> conflitto gateway.
    assert pending and json.loads(pending[-1].payload_json)["identity_state"] == "provisional"


def test_undo_effetti_cattura_non_piu_sospesi_c4(db):
    # C4: undo e i suoi effetti non sono più sospesi alla cattura; la
    # barriera effetti resta solo finché la decisione non è ackata.
    _supplier, product, _other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    original = db.scalar(select(ProductMatchDecision))
    alias.status = "suggested"
    alias.confirmed = False
    db.add(ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="undo", actor="utente-inventato",
        product_id=product.id, alias_id=alias.id, undo_of_id=original.id))
    db.commit()
    suspended = db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.status == "suspended")).all()
    # Nessuna decisione è più sospesa con il vecchio codice blanket C4;
    # restano possibili sospensioni fail-closed puntuali (dipendenza
    # mancante) e la barriera effetti finché la decisione non è ackata.
    assert not [event for event in suspended
                if event.last_error_code == "decision_suspended_until_c4"]
    undo_events = db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_type == "decision")).all()
    assert undo_events


def test_shadow_oltre_200_dependency_aware(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier)
    db.flush()
    products = [_product(db, f"Prodotto inventato {index} 100 g")
                for index in range(205)]
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=products[-1].id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA", normalized="descrizione inventata",
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by="utente-inventato", version=1)
    db.add(alias)
    db.commit()
    set_sync_mode(db, "shadow", actor="utente-inventato")
    batches = []

    async def transport(action, payload):
        batches.append(payload["events"])
        return {
            "contract_version": "identity-sync-v1", "dry_run": True,
            "persisted": False,
            "results": [{"event_uuid": e["event_uuid"], "status": "accepted",
                         "code": "valid_dry_run", "extra_fields_ignored": 0}
                        for e in payload["events"]],
        }

    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    assert result["events"] == 206 and result["accepted"] == 206
    assert len(batches) >= 2 and all(len(batch) <= 200 for batch in batches)
    alias_batch = next(batch for batch in batches
                       if any(e["entity_uuid"] == alias.uuid for e in batch))
    # Dipendenza prodotto reinviata come contesto nello stesso batch.
    assert any(e["entity_uuid"] == products[-1].uuid for e in alias_batch)


def test_summary_shape_reale_product_review(db):
    _supplier, product, _other, alias, *_ = _seed(db)
    decision = db.scalar(select(ProductMatchDecision))
    decision.before_json = json.dumps({
        "products": [{"uuid": product.uuid, "status": "active",
                      "identity_state": "provisional", "nome": "testo libero"}],
        "aliases": [{"uuid": alias.uuid, "status": "suggested",
                     "scope": "supplier", "method": "matcher"}],
        "relationships": [], "matches": [], "settings": {},
    })
    decision.after_json = json.dumps({
        "summary": {"action": "confirm_same", "mode": "on"},
        "snapshot": {
            "products": [{"uuid": product.uuid, "status": "active",
                          "identity_state": "confirmed"}],
            "aliases": [{"uuid": alias.uuid, "status": "confirmed",
                         "scope": "supplier", "method": "human"}],
            "relationships": [], "matches": [], "settings": {},
        },
    })
    db.commit()
    payload = decision_payload(db, decision)
    assert payload["before_summary"]["identity_state"] == "provisional"
    assert payload["after_summary"]["identity_state"] == "confirmed"
    assert payload["after_summary"]["action"] == "confirm_same"
    assert "testo libero" not in json.dumps(payload)


def test_actor_unicode_range_e_provenance_fail_closed(db):
    _supplier, product, _other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    # Alias legacy senza provenienza umana: sospeso, mai pushato.
    legacy = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=_supplier.id,
        descrizione="LEGACY INVENTATA", normalized="legacy inventata",
        scope="supplier", status="confirmed", confirmed=True,
        method="legacy_alias", decided_by=None, version=1)
    db.add(legacy)
    db.commit()
    event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == legacy.uuid))
    assert event.status == "suspended"
    assert event.last_error_code == "provenance_missing_local"
    # Range invalido: payload locale sospeso, non troncato in silenzio.
    product.pezzi_confezione = 2.5
    db.commit()
    product_event = db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == product.uuid,
        IdentityOutbox.status == "suspended")).all()
    assert product_event


def test_weak_supplier_forme_legali_unicode_e_lunghezza(db):
    assert supplier_key(Supplier(
        ragione_sociale="Rossi e C. S.n.c.", partita_iva="")) == (
        "name:rossi", True)
    assert supplier_key(Supplier(
        ragione_sociale="Weiß Inventata GmbH", partita_iva="")) == (
        "name:weiss inventata", True)
    assert supplier_key(Supplier(
        ragione_sociale="Cooperativa Sociale Inventata", partita_iva="")) == (
        "name:inventata", True)
    long_name = "Fornitore " + "inventato " * 30
    assert supplier_key(Supplier(
        ragione_sociale=long_name, partita_iva="")) == (None, True)


def test_counter_floor_e_device_mismatch(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    events = db.scalars(select(IdentityOutbox)).all()
    max_counter = max(event.device_counter for event in events)
    setting = db.get(AppSetting, "central_identity_sync_counter")
    if setting is not None:
        setting.value = "1"
    events[0].device_id = str(uuid.uuid4())
    db.commit()
    _product(db, "Prodotto inventato nuovo 400 g")
    db.commit()
    counters = [event.device_counter for event in db.scalars(select(IdentityOutbox))]
    assert len(counters) == len(set(counters)) and max(counters) > max_counter
    diagnostics = sync_diagnostics(db)["central_identity_sync"]
    assert diagnostics["device_mismatch_events"] >= 1
    assert diagnostics["central_primary_verified"] is False


def test_dipendenza_mancante_sospesa_o_riparata(db):
    _supplier, product, _other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    # Simula dipendenza prodotto persa: alias pending resta, prodotto ackato
    # rimosso da outbox/stato -> repair lo riaccoda prima del push.
    for event in db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.entity_uuid == product.uuid)):
        db.delete(event)
    for state in db.scalars(select(IdentitySyncEntityState).where(
            IdentitySyncEntityState.entity_uuid == product.uuid)):
        db.delete(state)
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    assert result["dependency_repaired"] >= 1
    pushed = [event for action, payload in calls if action == "identity_push"
              for event in payload["events"]]
    assert any(event["entity_uuid"] == product.uuid for event in pushed)
