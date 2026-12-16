"""C3 pull + applicazione locale: soli dati inventati, nessun centrale reale."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from decimal import Decimal

from sqlalchemy import select

from app import db_migrations
from app.identity_pull import (
    apply_changes,
    get_pull_cursor,
    pull_diagnostics,
    pull_identity_sync,
    record_uuid_map,
)
from app.identity_sync import (
    SYNC_MODE_KEY,
    _set_setting,
    get_device_id,
    get_device_secret,
    sync_diagnostics,
)
from app.models import (
    IdentityInbox,
    IdentityOutbox,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductTracking,
)
from app.normalization import normalize_text

DEVICE = "22222222-2222-4222-8222-222222222222"
OTHER_DEVICE = "33333333-3333-4333-8333-333333333333"


def _uuid() -> str:
    return str(uuid.uuid4())


def _product_payload(product_uuid: str, name: str = "Prodotto inventato 100 g", **over):
    payload = {
        "product_uuid": product_uuid,
        "canonical_name": name,
        "normalized_name": normalize_text(name),
        "category": "Inventata",
        "subcategory": None,
        "brand": "Marca Inventata",
        "flavor": "fragola",
        "content_quantity": 100,
        "content_unit": "g",
        "pieces_per_pack": None,
        "sale_unit": None,
        "base_unit": "g",
        "status": "active",
        "merged_into_uuid": None,
        "identity_state": "confirmed",
        "referenced_by_confirmed": True,
        "source": "review_queue",
    }
    payload.update(over)
    return payload


def _change(seq: int, entity_type: str, entity_uuid: str, payload: dict, **over):
    change = {
        "seq": seq,
        "event_uuid": _uuid(),
        "entity_type": entity_type,
        "entity_uuid": entity_uuid,
        "revision": 1,
        "change_type": "decision" if entity_type == "decision" else "upsert",
        "payload": payload,
        "actor": "utente-inventato",
        "device_id": OTHER_DEVICE,
        "base_revision": 0,
    }
    change.update(over)
    return change


def _page(changes, *, snapshot_seq=None):
    page = {
        "ok": True,
        "contract_version": "identity-sync-v1",
        "changes": changes,
        "next_since": changes[-1]["seq"] if changes else 0,
        "has_more": False,
    }
    if snapshot_seq is not None:
        page["snapshot_seq"] = snapshot_seq
    return page


def _enable(db, mode: str) -> str:
    _set_setting(db, SYNC_MODE_KEY, mode)
    device_id = get_device_id(db, create=True)
    get_device_secret(db, create=True)
    db.commit()
    return device_id


def _run(coro):
    return asyncio.run(coro)


def _full_changes():
    product_a, product_b = _uuid(), _uuid()
    alias_uuid, rel_uuid, decision_uuid = _uuid(), _uuid(), _uuid()
    changes = [
        _change(1, "product", product_a, _product_payload(product_a)),
        _change(2, "product", product_b,
                _product_payload(product_b, "Prodotto inventato 200 g")),
        _change(3, "alias", alias_uuid, {
            "alias_uuid": alias_uuid, "product_uuid": product_a,
            "scope": "global", "supplier_key": None, "supplier_key_weak": False,
            "description": "DESCRIZIONE INVENTATA",
            "normalized": normalize_text("DESCRIZIONE INVENTATA"),
            "supplier_code": None, "supplier_code_normalized": None,
            "status": "confirmed", "method": "human",
            "decided_by": "utente-inventato", "decided_at": "2026-12-15T10:00:00Z",
            "valid_from": None, "valid_to": None}),
        _change(4, "relationship", rel_uuid, {
            "relationship_uuid": rel_uuid, "source_uuid": product_b,
            "target_uuid": product_a, "relation_type": "variant_of",
            "status": "confirmed", "method": "human",
            "decided_by": "utente-inventato", "decided_at": "2026-12-15T10:00:00Z"}),
        _change(5, "decision", decision_uuid, {
            "decision_uuid": decision_uuid, "idempotency_key": "inventata-1",
            "action": "confirm_same", "actor": "utente-inventato",
            "source_key": "a" * 64, "product_uuid": product_a,
            "related_product_uuid": None, "alias_uuid": alias_uuid,
            "before_summary": None, "after_summary": {"status": "confirmed"},
            "undo_of_uuid": None, "conflict_id": None}),
        _change(6, "config", product_a, {
            "product_uuid": product_a, "display_name": "Nome inventato",
            "manufacturer": None, "category": "Inventata", "subcategory": None,
            "pieces_per_pack": 6, "normalization_unit": "g"}),
        _change(7, "tracking", product_a, {
            "product_uuid": product_a, "enabled": True}),
    ]
    return changes, product_a, product_b


def test_pull_off_non_contatta_il_centrale(db):
    _enable(db, "off")

    async def transport(action, body):  # pragma: no cover - non deve partire
        raise AssertionError("trasporto chiamato in off")

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["pulled"] == 0
    assert get_pull_cursor(db) == 0


def test_pull_on_applica_e_avanza_cursore(db):
    _enable(db, "on")
    changes, product_a, _product_b = _full_changes()
    calls = []

    async def transport(action, body):
        calls.append((action, body["since_seq"]))
        return _page(changes)

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert calls == [("identity_pull", 0)]
    assert result["applied"] == 7 and result["conflict"] == 0
    assert result["cursor"] == 7 and get_pull_cursor(db) == 7
    product = db.scalars(select(Product).where(Product.uuid == product_a)).first()
    assert product is not None and product.identity_state == "confirmed"
    assert db.scalars(select(ProductAlias)).first() is not None
    assert db.scalars(select(ProductRelationship)).first() is not None
    assert db.scalars(select(ProductMatchDecision)).first() is not None
    config = db.get(ProductConfig, product.id)
    assert config is not None and config.pieces_per_pack == Decimal("6")
    assert db.get(ProductTracking, product.id).enabled is True
    inbox = db.scalars(select(IdentityInbox)).all()
    assert len(inbox) == 7 and all(row.status == "applied" for row in inbox)
    # Nessuna ricattura outbox delle entità applicate dal pull.
    assert db.scalars(select(IdentityOutbox)).all() == []


def test_pull_replay_duplicato_senza_doppioni(db):
    _enable(db, "on")
    changes, product_a, _ = _full_changes()

    async def transport(action, body):
        return _page(changes)

    _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    db.expunge_all()
    counts = apply_changes(db, changes, apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["duplicate"] == 7 and counts["applied"] == 0
    assert len(db.scalars(select(Product).where(Product.uuid == product_a)).all()) == 1
    assert len(db.scalars(select(IdentityInbox)).all()) == 7


def test_pull_shadow_nessuna_modifica_locale(db):
    _enable(db, "shadow")
    changes, product_a, _ = _full_changes()

    async def transport(action, body):
        return _page(changes)

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["dry_run"] is True and result["would_apply"] == 7
    assert result["applied"] == 0 and get_pull_cursor(db) == 0
    assert db.scalars(select(Product).where(Product.uuid == product_a)).first() is None
    assert db.scalars(select(IdentityInbox)).all() == []
    diagnostics = pull_diagnostics(db)
    assert diagnostics["last_pull"]["would_apply"] == 7


def test_pull_pagina_invalida_cursore_fermo(db):
    _enable(db, "on")
    changes, _, _ = _full_changes()
    broken = [dict(changes[0], seq=5), dict(changes[1], seq=4)]

    async def transport(action, body):
        return _page(broken)

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["blocked"] is True and result["error_code"] == "pull_response_invalid"
    assert get_pull_cursor(db) == 0
    assert db.scalars(select(IdentityInbox)).all() == []


def test_pull_conflitto_locale_non_ackato_fail_closed(db):
    _enable(db, "on")
    product_uuid = _uuid()
    local = Product(uuid=product_uuid, nome_canonico="Nome locale inventato",
                    nome_normalizzato="nome locale inventato", status="active",
                    identity_state="confirmed", source="review_queue", version=1)
    db.add(local)
    db.add(IdentityOutbox(
        event_uuid=_uuid(), device_counter=1, entity_type="product",
        entity_uuid=product_uuid, change_type="upsert", base_revision=0,
        actor="utente-inventato", payload_json="{}", payload_hash="0" * 64,
        status="pending", attempts=0))
    db.commit()
    change = _change(1, "product", product_uuid, _product_payload(product_uuid))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    db.expunge_all()
    kept = db.scalars(select(Product).where(Product.uuid == product_uuid)).first()
    assert kept.nome_canonico == "Nome locale inventato"
    inbox = db.scalars(select(IdentityInbox)).first()
    assert inbox.status == "conflict" and inbox.error_code == "local_unacked_divergent"


def test_pull_evento_proprio_saltato(db):
    _enable(db, "on")
    own = get_device_id(db)
    product_uuid = _uuid()
    change = _change(1, "product", product_uuid, _product_payload(product_uuid),
                     device_id=own)
    counts = apply_changes(db, [change], apply=True, own_device_id=own)
    db.commit()
    assert counts["skipped_own"] == 1
    assert db.scalars(select(Product).where(Product.uuid == product_uuid)).first() is None


def test_pull_alias_senza_prodotto_conflitto_dipendenza(db):
    _enable(db, "on")
    alias_uuid, missing = _uuid(), _uuid()
    change = _change(1, "alias", alias_uuid, {
        "alias_uuid": alias_uuid, "product_uuid": missing, "scope": "global",
        "supplier_key": None, "supplier_key_weak": False,
        "description": "ORFANA INVENTATA", "normalized": normalize_text("ORFANA INVENTATA"),
        "supplier_code": None, "supplier_code_normalized": None,
        "status": "confirmed", "method": "human", "decided_by": "utente-inventato",
        "decided_at": None, "valid_from": None, "valid_to": None})
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    inbox = db.scalars(select(IdentityInbox)).first()
    assert inbox.error_code == "dependency_missing"


def test_pull_decisione_sospesa_c4_e_row_assertion_c6(db):
    _enable(db, "on")
    decision_uuid, product_uuid = _uuid(), _uuid()
    suspended = _change(1, "decision", decision_uuid, {
        "decision_uuid": decision_uuid, "idempotency_key": "inventata-2",
        "action": "undo", "actor": "utente-inventato", "source_key": "inventata",
        "product_uuid": product_uuid, "related_product_uuid": None,
        "alias_uuid": None, "before_summary": None, "after_summary": None,
        "undo_of_uuid": _uuid(), "conflict_id": None})
    counts = apply_changes(db, [suspended], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    assert db.scalars(select(ProductMatchDecision)).all() == []


def test_mappa_uuid_ripunta_prodotto_locale(db):
    _enable(db, "on")
    local_uuid, central_uuid = _uuid(), _uuid()
    local = Product(uuid=local_uuid, nome_canonico="Nome vecchio inventato",
                    nome_normalizzato="nome vecchio inventato", status="active",
                    identity_state="provisional", source="legacy_product", version=1)
    db.add(local)
    db.commit()
    assert record_uuid_map(db, local_uuid, central_uuid,
                           reason="bootstrap_match", decided_by="utente-inventato") is not None
    change = _change(1, "product", central_uuid, _product_payload(central_uuid))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["applied"] == 1
    db.expunge_all()
    products = db.scalars(select(Product)).all()
    assert [p.uuid for p in products] == [central_uuid]
    assert products[0].nome_canonico == "Prodotto inventato 100 g"


def test_mappa_uuid_target_esistente_conflitto(db):
    _enable(db, "on")
    local_uuid, central_uuid = _uuid(), _uuid()
    for value, name in ((local_uuid, "Locale inventato"), (central_uuid, "Centrale inventato")):
        db.add(Product(uuid=value, nome_canonico=name,
                       nome_normalizzato=normalize_text(name), status="active",
                       identity_state="confirmed", source="review_queue", version=1))
    db.commit()
    record_uuid_map(db, local_uuid, central_uuid, decided_by="utente-inventato")
    change = _change(1, "product", central_uuid,
                     _product_payload(central_uuid, "Nome centrale nuovo inventato"))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    assert len(db.scalars(select(Product)).all()) == 2


def test_snapshot_imposta_cursore(db):
    _enable(db, "on")
    changes, _, _ = _full_changes()

    async def transport(action, body):
        assert action == "identity_snapshot"
        return _page(changes, snapshot_seq=7)

    result = _run(pull_identity_sync(db, actor="utente-inventato",
                                     transport=transport, snapshot=True))
    assert result["applied"] == 7 and get_pull_cursor(db) == 7


def test_diagnostica_pull_e_migrazione_c3(db, tmp_path):
    block = sync_diagnostics(db)["central_identity_sync"]
    assert block["pull_applied"] is True
    assert block["economic_effect"] in {"none", "push_pull_conflicts_c4"}
    assert block["pull"]["cursor"] == 0
    assert set(block["pull"]["inbox"]) == {"applied", "duplicate", "skipped_own", "conflict"}
    path = tmp_path / "inventato.db"
    connection = sqlite3.connect(path)
    try:
        db_migrations._central_identity_sync_c3(connection)
        db_migrations._central_identity_sync_c3(connection)
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()
    assert {"identity_inbox", "identity_uuid_map"} <= tables
