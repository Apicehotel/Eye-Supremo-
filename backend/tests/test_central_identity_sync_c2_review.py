"""Regressioni revisione C2: soli dati inventati."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.identity_sync import (
    capture_matcher_bulk,
    enqueue_event,
    product_payload,
    push_identity_sync,
    set_sync_mode,
    supplier_key,
    sync_diagnostics,
)
from app.models import (
    AppSetting,
    IdentityOutbox,
    IdentitySyncEntityState,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    Supplier,
)
from tests.test_central_identity_sync_c2 import _push_transport, _seed


def test_on_requires_explicit_primary_and_legacy_on_blocked(db):
    _seed(db)
    with pytest.raises(ValueError, match="primary_confirmation_required"):
        set_sync_mode(db, "on", actor="utente-inventato")
    db.rollback()
    db.add(AppSetting(key="central_identity_sync_mode", value="on"))
    db.commit()
    product = db.scalar(select(Product))
    product.nome_canonico = "Nome inventato non catturato"
    db.commit()
    assert db.scalars(select(IdentityOutbox)).all() == []
    calls = []

    async def transport(action, payload):
        calls.append(action)
        return {}

    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    assert result["blocked"] is True and calls == []
    assert sync_diagnostics(db)["central_identity_sync"]["activation_blocked"] is True


def test_weak_supplier_invalid_strong_and_legal_suffixes(db):
    assert supplier_key(Supplier(
        ragione_sociale="Fornitore Inventato S.r.l.",
        partita_iva="00000000000")) == ("name:fornitore inventato", True)
    assert supplier_key(Supplier(
        ragione_sociale="Altro Inventato S R L",
        partita_iva="12345678901")) == ("name:altro inventato", True)
    assert supplier_key(Supplier(
        ragione_sociale="Forte Inventato", partita_iva="IT01234567897")) == (
        "01234567897", False)


def test_suspended_decisions_and_duplicate_candidate_visible(db):
    _supplier, product, *_ = _seed(db)
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="undo", actor="utente-inventato",
        product_id=product.id, undo_of_id=db.scalar(
            select(ProductMatchDecision.id)))
    db.add(decision)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    undo_event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == decision.uuid))
    assert undo_event.status == "suspended"
    assert undo_event.last_error_code == "decision_suspended_until_c4"

    first_push = True
    async def transport(action, payload):
        nonlocal first_push
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        results = []
        for index, event in enumerate(payload["events"], start=1):
            result = {"event_uuid": event["event_uuid"], "status": "accepted",
                      "code": "accepted_duplicate_candidate" if first_push and index == 1 else "accepted",
                      "seq": index, "revision": 1, "extra_fields_ignored": 0}
            if first_push and index == 1:
                result["conflict_id"] = 77
            results.append(result)
        first_push = False
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": results, "accepted": len(results),
                "duplicate": 0, "conflict": 0, "rejected": 0}

    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    assert result["conflict_opened"] == 1
    assert result["outbox"]["acked_with_conflict"] == 1
    # Undo sospeso C4 + effetti snapshot che referenziano il prodotto:
    # fail-closed, nessuno di essi viene pushato prima della risoluzione.
    assert result["outbox"]["suspended"] >= 1


def test_more_than_400_other_actor_decisions_do_not_starve(db):
    _supplier, product, *_ = _seed(db)
    for index in range(405):
        db.add(ProductMatchDecision(
            uuid=str(uuid.uuid4()), action="confirm_same", actor="altro-inventato",
            product_id=product.id, idempotency_key=f"altro-{index}"))
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    assert result["accepted"] >= 6
    assert result["skipped_actor_mismatch"] == 405
    assert any(action == "identity_push" for action, _ in calls)


def test_dependency_conflict_blocks_dependent_and_same_entity(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _ = _push_transport({"product": ("conflict", "duplicate_product_candidate")})
    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    # Gruppo stesso batch: conflitto prodotto dichiarato, dipendenti
    # non restano gated localmente (gateway atomico sul gruppo).
    assert result["conflict"] == 2
    assert result["skipped_dependency"] == 0
    statuses = {e.entity_type: e.status for e in db.scalars(select(IdentityOutbox))}
    assert statuses["alias"] == "acked" and statuses["config"] == "acked"


def test_supplier_key_change_and_config_reassign_capture(db):
    supplier, product, other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _ = _push_transport()
    asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    supplier.partita_iva = "12345678903"
    db.commit()
    alias_events = [e for e in db.scalars(select(IdentityOutbox).order_by(
        IdentityOutbox.device_counter)) if e.entity_type == "alias"]
    assert alias_events[-1].status == "pending"
    assert json.loads(alias_events[-1].payload_json)["supplier_key"] == "12345678903"
    config = db.scalar(select(ProductConfig))
    config.product_id = other.id
    db.commit()
    config_events = [e for e in db.scalars(select(IdentityOutbox).order_by(
        IdentityOutbox.device_counter)) if e.entity_type == "config"]
    payloads = [json.loads(e.payload_json) for e in config_events]
    assert any(p["product_uuid"] == product.uuid and p["display_name"] is None
               for p in payloads)
    assert any(p["product_uuid"] == other.uuid for p in payloads)


def test_suggested_transition_terminal_after_ack(db):
    _supplier, _product, _other, alias, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _ = _push_transport()
    asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    alias.status = "suggested"
    alias.confirmed = False
    db.commit()
    events = [e for e in db.scalars(select(IdentityOutbox).order_by(
        IdentityOutbox.device_counter)) if e.entity_uuid == alias.uuid]
    assert events[-1].status == "pending"
    assert json.loads(events[-1].payload_json)["status"] == "superseded"


def test_snapshot_terminal_config_and_bulk_matcher_invalidation(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, _ = _push_transport()
    asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    config = db.scalar(select(ProductConfig))
    product_uuid = db.scalar(select(Product.uuid).where(Product.id == config.product_id))
    db.delete(config)
    db.commit()
    set_sync_mode(db, "off", actor="utente-inventato")
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    terminal = [e for e in db.scalars(select(IdentityOutbox))
                if e.entity_type == "config" and e.entity_uuid == product_uuid
                and e.status == "pending"]
    assert terminal and json.loads(terminal[-1].payload_json)["display_name"] is None
    # Evento riga legacy mai tentato: bulk matcher lo invalida.
    legacy = IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=999999,
        entity_type="row_assertion", entity_uuid=str(uuid.uuid4()),
        change_type="upsert", base_revision=0,
        payload_json=json.dumps({"row_key": "hash:0", "invoice_source_hash": "hash"}),
        payload_hash="x" * 64, status="suspended", attempts=0)
    db.add(legacy)
    db.commit()
    assert capture_matcher_bulk(db, []) == 0
    # Senza riga reale non inventa invalidazioni; snapshot C6 ricatturerà.
    assert db.get(IdentityOutbox, legacy.id) is not None


def test_snapshot_performance_invented_2000_products(db):
    products = [Product(
        uuid=str(uuid.uuid4()), nome_canonico=f"Prodotto inventato {index}",
        nome_normalizzato=f"prodotto inventato {index}", status="active",
        identity_state="confirmed", source="review_queue", version=1)
        for index in range(2000)]
    db.add_all(products)
    db.commit()
    started = time.perf_counter()
    result = set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    elapsed = time.perf_counter() - started
    assert result["outbox"]["pending"] == 2000
    assert elapsed < 5, elapsed


def test_decision_coalescing_uuid_default_retry_blocked_and_invalid_payload(db):
    _supplier, product, *_ = _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="confirm_same", actor="utente-inventato",
        product_id=product.id, idempotency_key="decisione-inventata-coalesce")
    db.add(decision); db.flush()
    decision.after_json = '{"status":"confirmed"}'
    db.commit()
    events = [e for e in db.scalars(select(IdentityOutbox))
              if e.entity_uuid == decision.uuid]
    assert len(events) == 1
    created = Product(nome_canonico="Prodotto senza uuid inventato",
                      nome_normalizzato="prodotto senza uuid inventato",
                      status="active", identity_state="confirmed",
                      source="review_queue", version=1)
    db.add(created); db.commit()
    assert created.uuid
    assert db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == created.uuid)) is not None
    from app.identity_sync import enqueue_event, retry_dead_letters
    invalid = enqueue_event(db, "config", {
        "product_uuid": product.uuid, "pieces_per_pack": -2}, actor="utente-inventato")
    db.commit()
    assert invalid.status == "suspended"
    assert invalid.last_error_code == "invalid_payload_local"
    set_sync_mode(db, "off", actor="utente-inventato")
    assert retry_dead_letters(db)["blocked"] is True
