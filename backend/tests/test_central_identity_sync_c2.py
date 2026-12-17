"""C2 outbox locale + push: soli dati inventati, nessun centrale reale."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import db_migrations
from app.data_quality import build_data_quality_report, data_quality_csv
from app.identity_sync import (
    get_sync_mode,
    push_identity_sync,
    retry_dead_letters,
    row_assertion_entity_uuid,
    set_sync_mode,
    snapshot_events,
    supplier_key,
    sync_diagnostics,
)
from app.models import (
    AppSetting,
    IdentityOutbox,
    IdentitySyncEntityState,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductTracking,
    Supplier,
)


def _product(db, name="Prodotto inventato 100 g", **kwargs):
    product = Product(
        uuid=str(uuid.uuid4()), nome_canonico=name,
        nome_normalizzato=name.lower(), categoria="Inventata", marca="Marca Inventata",
        gusto="fragola", contenuto_quantita=Decimal("100"), contenuto_unita="g",
        status="active", identity_state="confirmed", source="review_queue",
        version=1, **kwargs,
    )
    db.add(product)
    db.flush()
    return product


def _seed(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl", partita_iva="01234567897")
    db.add(supplier)
    db.flush()
    product = _product(db)
    other = _product(db, "Prodotto inventato 200 g")
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA", normalized="descrizione inventata",
        supplier_code="abc 123", supplier_code_normalized="ABC 123",
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by="utente-inventato", version=1,
    )
    suggested = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="SUGGERITA INVENTATA", normalized="suggerita inventata",
        scope="supplier", status="suggested", confirmed=False, method="matcher", version=1,
    )
    db.add(alias)
    db.flush()
    relationship = ProductRelationship(
        uuid=str(uuid.uuid4()), source_product_id=other.id, target_product_id=product.id,
        relation_type="variant_of", status="confirmed", method="human",
        decided_by="utente-inventato", version=1,
    )
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="confirm_same", actor="utente-inventato",
        source_key="supplier:999|name:descrizione inventata", product_id=product.id,
        alias_id=alias.id, before_json='{"status":"suggested","note":"testo libero inventato"}',
        after_json='{"status":"confirmed","method":"human"}',
        idempotency_key="decisione-inventata-1",
    )
    config = ProductConfig(product_id=product.id, display_name="Prodotto inventato",
                           pieces_per_pack=Decimal("6"), normalization_unit="pz", version=1)
    tracking = ProductTracking(product_id=product.id, enabled=True, version=1)
    db.add_all([alias, suggested, relationship, decision, config, tracking])
    db.commit()
    return supplier, product, other, alias, suggested, relationship, decision


def test_off_default_no_capture_no_snapshot_writes(db):
    _seed(db)
    assert get_sync_mode(db) == "off"
    product = db.scalar(select(Product))
    product.nome_canonico = "Prodotto inventato rinominato"
    db.commit()
    assert db.scalars(select(IdentityOutbox)).all() == []
    diagnostics = sync_diagnostics(db)["central_identity_sync"]
    assert diagnostics["mode"] == "off" and diagnostics["device_id"] is None
    assert diagnostics["outbox"]["pending"] == 0


def test_snapshot_activation_stable_only_no_local_ids_or_free_text(db):
    _supplier, product, _other, alias, suggested, _rel, _decision = _seed(db)
    result = set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato", device_name="PC inventato")
    events = db.scalars(select(IdentityOutbox).order_by(IdentityOutbox.device_counter)).all()
    types = [event.entity_type for event in events]
    assert types == ["product", "product", "alias", "relationship", "config", "tracking", "decision"]
    assert result["device_id"] and result["outbox"]["pending"] == len(events)
    payloads = [json.loads(event.payload_json) for event in events]
    assert all(payload.get("status") != "suggested" for payload in payloads)
    assert suggested.uuid not in {event.entity_uuid for event in events}
    alias_payload = payloads[types.index("alias")]
    assert alias_payload["supplier_key"] == "01234567897"
    assert "supplier_id" not in alias_payload and "product_id" not in alias_payload
    decision_payload = payloads[types.index("decision")]
    assert len(decision_payload["source_key"]) == 64
    assert "testo libero" not in json.dumps(decision_payload)
    assert decision_payload["before_summary"] == {
        "status": "suggested", "product_uuid": product.uuid, "alias_uuid": alias.uuid}
    # Riattivazione idempotente: nessun duplicato.
    set_sync_mode(db, "off", actor="utente-inventato")
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    assert len(db.scalars(select(IdentityOutbox)).all()) == len(events)


def test_capture_on_mutation_coalesces_and_rollback_discards(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    before = len(db.scalars(select(IdentityOutbox)).all())
    product = db.scalars(select(Product).order_by(Product.id)).first()
    product.nome_canonico = "Prodotto inventato nuovo nome"
    product.nome_normalizzato = "prodotto inventato nuovo nome"
    db.commit()
    events = db.scalars(select(IdentityOutbox).order_by(IdentityOutbox.device_counter)).all()
    # Evento snapshot mai tentato aggiornato in posto (coalescing).
    assert len(events) == before
    assert "nuovo nome" in events[0].payload_json
    # Rollback: mutazione ed evento spariscono insieme.
    config = db.scalar(select(ProductConfig))
    config.pieces_per_pack = Decimal("12")
    db.flush()
    db.rollback()
    config = db.scalar(select(ProductConfig))
    assert config.pieces_per_pack == Decimal("6")
    config_events = [e for e in db.scalars(select(IdentityOutbox)) if e.entity_type == "config"]
    assert len(config_events) == 1 and '"pieces_per_pack": 6.0' in config_events[0].payload_json


def test_shadow_dry_run_writes_nothing_local(db):
    _seed(db)
    set_sync_mode(db, "shadow", actor="utente-inventato")
    calls = []

    async def transport(action, payload):
        calls.append((action, payload))
        return {
            "contract_version": "identity-sync-v1", "dry_run": True, "persisted": False,
            "results": [{"event_uuid": e["event_uuid"], "status": "accepted",
                         "code": "valid_dry_run", "extra_fields_ignored": 0}
                        for e in payload["events"]],
        }

    result = asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["dry_run"] is True and result["persisted"] is False
    assert result["accepted"] == result["events"] == 7
    assert calls and all(action == "identity_shadow_check" for action, _ in calls)
    assert db.scalars(select(IdentityOutbox)).all() == []
    # Mutazione in shadow: nessuna cattura.
    product = db.scalar(select(Product))
    product.nome_canonico = "Altro nome inventato"
    db.commit()
    assert db.scalars(select(IdentityOutbox)).all() == []


def _push_transport(results_by_entity=None, fail=False):
    calls = []

    async def transport(action, payload):
        calls.append((action, payload))
        if action == "identity_register_device":
            return {"ok": True, "code": "device_registered", "persisted": True, "device_id": payload["device_id"], "primary": True}
        if fail:
            raise RuntimeError("gateway_unavailable")
        results = []
        for index, event in enumerate(payload["events"], start=1):
            status, code = (results_by_entity or {}).get(
                event["entity_type"], ("accepted", "accepted"))
            result = {"event_uuid": event["event_uuid"], "status": status,
                      "code": code, "extra_fields_ignored": 0}
            if status in {"accepted", "duplicate"}:
                result.update(seq=index, revision=int(event.get("base_revision") or 0) + 1)
            if status == "conflict":
                result["conflict_id"] = 42
            results.append(result)
        counts = {s: sum(1 for r in results if r["status"] == s)
                  for s in ("accepted", "duplicate", "conflict", "rejected")}
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": results, **counts}

    return transport, calls


def test_push_ack_conflict_dead_letter_and_state(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    transport, calls = _push_transport({
        "alias": ("conflict", "alias_target_divergent"),
        "config": ("rejected", "config_fields_invalid"),
    })
    result = asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    assert calls[0][0] == "identity_register_device"
    assert result["accepted"] == 5 and result["conflict"] == 1 and result["dead_letter"] == 1
    statuses = {e.entity_type: e.status for e in db.scalars(select(IdentityOutbox))}
    assert statuses["alias"] == "conflict" and statuses["config"] == "dead_letter"
    assert statuses["product"] == "acked" and statuses["decision"] == "acked"
    state = db.scalars(select(IdentitySyncEntityState)).all()
    assert state and all(item.central_revision == 1 for item in state if item.status == "acked")
    # Dead-letter riprovabile esplicitamente, conflitto no.
    retry = retry_dead_letters(db)
    assert retry["requeued"] == 1
    statuses = {e.entity_type: e.status for e in db.scalars(select(IdentityOutbox))}
    assert statuses["config"] == "pending" and statuses["alias"] == "conflict"


def test_push_failure_backoff_then_success_no_loss(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    failing, _ = _push_transport(fail=True)
    now = datetime(2026, 12, 15, 22, 0)
    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=failing, now=now))
    assert result["retry_scheduled"] == 7 and result["error_code"] == "gateway_unavailable"
    events = db.scalars(select(IdentityOutbox)).all()
    assert all(e.status == "pending" for e in events)
    assert sum(e.attempts for e in events) == 7
    assert all(e.next_attempt_at in {None, now + timedelta(seconds=30)} for e in events)
    # Prima del backoff nessun reinvio; dopo, ack completo.
    ok, calls = _push_transport()
    early = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=ok, now=now + timedelta(seconds=10)))
    assert early["accepted"] == 0
    later = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=ok, now=now + timedelta(seconds=31)))
    assert later["accepted"] == 7
    assert all(e.status == "acked" for e in db.scalars(select(IdentityOutbox)))


def test_push_incoherent_response_no_ack(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")

    async def transport(action, payload):
        if action == "identity_register_device":
            return {"ok": True, "persisted": True, "device_id": payload["device_id"], "primary": True}
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": [], "accepted": 99}

    result = asyncio.run(push_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["error_code"] == "identity_push_results_incoherent"
    assert all(e.status == "pending" for e in db.scalars(select(IdentityOutbox)))


def test_decision_other_actor_stays_pending(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="altro-inventato")
    transport, _ = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor="altro-inventato", transport=transport))
    assert result["skipped_actor_mismatch"] == 1
    decision_event = db.scalar(select(IdentityOutbox).where(IdentityOutbox.entity_type == "decision"))
    assert decision_event.status == "pending" and decision_event.attempts == 0


def test_row_assertion_only_reliable_on_and_entity_binding(db):
    _supplier, product, *_ = _seed(db)
    invoice = Invoice(supplier_id=_supplier.id, numero="INV-1", data=date(2026, 12, 1),
                      hash_file="hash-inventato-123")
    db.add(invoice)
    db.flush()
    row = InvoiceRow(invoice_id=invoice.id, product_id=product.id,
                     descrizione_originale="DESCRIZIONE INVENTATA",
                     descrizione_normalizzata="descrizione inventata",
                     codice_articolo_fornitore="abc 123",
                     codice_articolo_normalizzato="ABC 123")
    db.add(row)
    db.flush()
    match = InvoiceRowMatch(invoice_row_id=row.id, product_id=product.id,
                            status="auto_high", method="matcher", score=Decimal("0.98"))
    db.add(match)
    db.commit()
    # Identità locale off: nessuna asserzione nello snapshot.
    assert not [e for e in snapshot_events(db, actor="utente-inventato")
                if e[0] == "row_assertion"]
    db.add(AppSetting(key="product_identity_v1_mode", value="on"))
    db.commit()
    # C6: con identità `on` lo snapshot include l'asserzione affidabile
    # (in C2 era esclusa/sospesa), con row_key legata a hash e posizione.
    c6_events = [e for e in snapshot_events(db, actor="utente-inventato")
                 if e[0] == "row_assertion"]
    assert len(c6_events) == 1
    assert c6_events[0][1]["row_key"] == "hash-inventato-123:0"
    assert c6_events[0][1]["product_uuid"] == str(product.uuid).lower()
    # Diagnostica asserzioni solo con sync on: off non le dichiara.
    assert sync_diagnostics(db)["central_identity_sync"]["row_assertions_suspended_until_c6"] == 0
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    assert sync_diagnostics(db)["central_identity_sync"]["row_assertions_suspended_until_c6"] == 1
    assert row_assertion_entity_uuid("hash-inventato-123:0", product.uuid,
                                     "hash-inventato-123") != product.uuid
    match.status = "suggested"
    db.commit()
    assert not [e for e in snapshot_events(db, actor="utente-inventato")
                if e[0] == "row_assertion"]


def test_supplier_key_weak_name_and_data_quality_block(db):
    weak = Supplier(ragione_sociale="Fornitore Inventato Srl")
    key, is_weak = supplier_key(weak)
    assert key == "name:fornitore inventato" and is_weak is True
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    report = build_data_quality_report(db)
    block = report["central_identity_sync"]
    assert block["mode"] == "on" and block["outbox"]["pending"] == 7
    assert block["pull_applied"] is True
    csv_text = data_quality_csv(report)
    assert "central_identity_sync" in csv_text and "outbox_pending" in csv_text


def test_migration_c2_additive_repeatable_with_backup(tmp_path, monkeypatch):
    import sqlite3
    from sqlalchemy import create_engine

    database = tmp_path / "eye.db"
    # Come all'avvio reale: create_all prima delle migrazioni sicure.
    from app.database import Base
    create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(create_engine(f"sqlite:///{database}"))
    connection = sqlite3.connect(database)
    connection.execute("INSERT OR IGNORE INTO settings VALUES ('product_identity_v1_mode','off')")
    connection.commit()
    connection.close()
    monkeypatch.setattr(db_migrations.settings, "data_dir", tmp_path)
    engine = create_engine(f"sqlite:///{database}")
    first = db_migrations.run_safe_migrations(engine)
    second = db_migrations.run_safe_migrations(engine)
    assert "2026-12-15-01" in first["applied"] and second["applied"] == []
    assert first["backup"]
    connection = sqlite3.connect(database)
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"identity_outbox", "identity_sync_entity_state"} <= tables
    assert connection.execute(
        "SELECT value FROM settings WHERE key='central_identity_sync_mode'"
    ).fetchone() == ("off",)
    assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    connection.close()


def test_sync_api_status_mode_push_off(client, db):
    _seed(db)
    status = client.get("/api/eye/product-identity/sync")
    assert status.status_code == 200, status.text
    assert status.json()["mode"] == "off"
    push = client.post("/api/eye/product-identity/sync/push")
    assert push.status_code == 200 and push.json()["pushed"] == 0
    mode = client.post("/api/eye/product-identity/sync/mode", json={"mode": "shadow"})
    assert mode.status_code == 200 and mode.json()["mode"] == "shadow"
    assert db.scalars(select(IdentityOutbox)).all() == []
