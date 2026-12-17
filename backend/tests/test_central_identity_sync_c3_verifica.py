"""Regressioni verifica C3: soli dati inventati, nessun centrale reale.

Copre: snapshot multipagina ancorato/coerente, mappa UUID atomica
(pre-check + rollback savepoint su conflict), decisioni con dipendenze
mancanti fail-closed, relazione con UUID divergente, shadow
incomplete/coerente, last_pull validato, binding UUID row_assertion.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.identity_pull import (
    LAST_PULL_KEY,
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
    row_assertion_entity_uuid,
)
from app.models import (
    IdentityInbox,
    Product,
    ProductAlias,
    ProductMatchDecision,
    ProductRelationship,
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


def _page(changes, *, snapshot_seq=None, has_more=False):
    page = {
        "ok": True,
        "contract_version": "identity-sync-v1",
        "changes": changes,
        "next_since": changes[-1]["seq"] if changes else 0,
        "has_more": has_more,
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


def _product(db, product_uuid: str, name: str = "Prodotto inventato") -> Product:
    product = Product(uuid=product_uuid, nome_canonico=name,
                      nome_normalizzato=normalize_text(name), status="active",
                      identity_state="confirmed", source="review_queue", version=1)
    db.add(product)
    db.flush()
    return product


# --- Snapshot multipagina ancorato -------------------------------------

def test_snapshot_multipagina_ancorato_al_tetto(db):
    _enable(db, "on")
    product_a, product_b = _uuid(), _uuid()
    changes = [
        _change(1, "product", product_a, _product_payload(product_a)),
        _change(2, "product", product_b,
                _product_payload(product_b, "Prodotto inventato 200 g")),
    ]
    bodies = []

    async def transport(action, body):
        bodies.append(dict(body))
        if body["since_seq"] == 0:
            return _page(changes[:1], snapshot_seq=2, has_more=True)
        return _page(changes[1:], snapshot_seq=2)

    result = _run(pull_identity_sync(db, actor="utente-inventato",
                                     transport=transport, snapshot=True))
    assert result["applied"] == 2 and result["cursor"] == 2
    # La seconda pagina deve dichiarare il tetto ricevuto dalla prima.
    assert bodies[1]["snapshot_seq"] == 2


def test_snapshot_tetto_cambiato_tra_pagine_bloccante(db):
    _enable(db, "on")
    product_a, product_b = _uuid(), _uuid()
    changes = [
        _change(1, "product", product_a, _product_payload(product_a)),
        _change(2, "product", product_b,
                _product_payload(product_b, "Prodotto inventato 200 g")),
    ]

    async def transport(action, body):
        if body["since_seq"] == 0:
            return _page(changes[:1], snapshot_seq=2, has_more=True)
        return _page(changes[1:], snapshot_seq=99)

    result = _run(pull_identity_sync(db, actor="utente-inventato",
                                     transport=transport, snapshot=True))
    assert result["blocked"] is True
    assert result["error_code"] == "pull_response_invalid"
    # Solo la prima pagina è stata applicata: cursore fermo a 1.
    assert get_pull_cursor(db) == 1


def test_snapshot_change_oltre_il_tetto_invalido(db):
    _enable(db, "on")
    product_a = _uuid()
    change = _change(5, "product", product_a, _product_payload(product_a))

    async def transport(action, body):
        return _page([change], snapshot_seq=4)

    result = _run(pull_identity_sync(db, actor="utente-inventato",
                                     transport=transport, snapshot=True))
    assert result["blocked"] is True
    assert get_pull_cursor(db) == 0


# --- Mappa UUID atomica --------------------------------------------------

def test_mappa_rollback_quando_applicazione_conflitto(db):
    _enable(db, "on")
    local_uuid, central_uuid, missing_target = _uuid(), _uuid(), _uuid()
    local = _product(db, local_uuid, "Locale inventato")
    local_id = local.id
    db.commit()
    assert record_uuid_map(db, local_uuid, central_uuid,
                           reason="bootstrap_match",
                           decided_by="utente-inventato") is not None
    db.commit()
    change = _change(1, "product", central_uuid,
                     _product_payload(central_uuid, status="merged",
                                      merged_into_uuid=missing_target),
                     change_type="merge")
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    db.expunge_all()
    kept = db.scalars(select(Product)).first()
    # Il ripuntamento è stato annullato col savepoint: UUID locale intatto.
    assert kept.id == local_id and kept.uuid == local_uuid


def test_mappa_precheck_due_locali_target_esistente(db):
    _enable(db, "on")
    local_a, local_b, central_uuid = _uuid(), _uuid(), _uuid()
    _product(db, local_a, "Locale A inventato")
    _product(db, local_b, "Locale B inventato")
    _product(db, central_uuid, "Centrale inventato")
    db.commit()
    record_uuid_map(db, local_a, central_uuid, decided_by="utente-inventato")
    record_uuid_map(db, local_b, central_uuid, decided_by="utente-inventato")
    db.commit()
    change = _change(1, "product", central_uuid,
                     _product_payload(central_uuid, "Nome centrale nuovo"))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    db.expunge_all()
    uuids = sorted(p.uuid for p in db.scalars(select(Product)).all())
    assert uuids == sorted([local_a, local_b, central_uuid])


# --- Decisioni: dipendenze mancanti fail-closed --------------------------

def _decision_payload(decision_uuid: str, **over):
    payload = {
        "decision_uuid": decision_uuid, "idempotency_key": "inventata-x",
        "action": "confirm_same", "actor": "utente-inventato",
        "source_key": "b" * 64, "product_uuid": None,
        "related_product_uuid": None, "alias_uuid": None,
        "before_summary": None, "after_summary": {"status": "confirmed"},
        "undo_of_uuid": None, "conflict_id": None,
    }
    payload.update(over)
    return payload


def test_decisione_prodotto_mancante_conflitto(db):
    _enable(db, "on")
    decision_uuid = _uuid()
    change = _change(1, "decision", decision_uuid,
                     _decision_payload(decision_uuid, product_uuid=_uuid()))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    assert db.scalars(select(ProductMatchDecision)).all() == []
    inbox = db.scalars(select(IdentityInbox)).first()
    assert inbox.error_code == "dependency_missing"


def test_decisione_alias_mancante_conflitto(db):
    _enable(db, "on")
    decision_uuid = _uuid()
    change = _change(1, "decision", decision_uuid,
                     _decision_payload(decision_uuid, alias_uuid=_uuid()))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    assert db.scalars(select(ProductMatchDecision)).all() == []


def test_decisione_solo_alias_risolve_prodotto(db):
    _enable(db, "on")
    product_uuid, alias_uuid, decision_uuid = _uuid(), _uuid(), _uuid()
    product = _product(db, product_uuid)
    db.add(ProductAlias(uuid=alias_uuid, product_id=product.id,
                        descrizione="DESCRIZIONE INVENTATA",
                        normalized="descrizione inventata", scope="global",
                        status="confirmed", confirmed=True, method="human",
                        version=1))
    db.commit()
    change = _change(1, "decision", decision_uuid,
                     _decision_payload(decision_uuid, alias_uuid=alias_uuid))
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["applied"] == 1
    decision = db.scalars(select(ProductMatchDecision)).first()
    assert decision.product_id == product.id and decision.alias_id is not None


# --- Relazione UUID divergente -------------------------------------------

def test_relazione_uuid_divergente_conflitto(db):
    _enable(db, "on")
    product_a, product_b = _uuid(), _uuid()
    first = _product(db, product_a, "Prodotto A inventato")
    second = _product(db, product_b, "Prodotto B inventato")
    existing_uuid = _uuid()
    db.add(ProductRelationship(uuid=existing_uuid, source_product_id=first.id,
                               target_product_id=second.id,
                               relation_type="variant_of", status="confirmed",
                               method="human", version=1))
    db.commit()
    new_uuid = _uuid()
    change = _change(1, "relationship", new_uuid, {
        "relationship_uuid": new_uuid, "source_uuid": product_a,
        "target_uuid": product_b, "relation_type": "variant_of",
        "status": "confirmed", "method": "human",
        "decided_by": "utente-inventato", "decided_at": "2026-12-15T10:00:00Z"})
    counts = apply_changes(db, [change], apply=True, own_device_id=DEVICE)
    db.commit()
    assert counts["conflict"] == 1
    inbox = db.scalars(select(IdentityInbox)).first()
    assert inbox.error_code == "uuid_divergent"
    rel = db.scalars(select(ProductRelationship)).first()
    assert rel.uuid == existing_uuid


# --- Shadow: incomplete e coerenza decisioni ------------------------------

def test_shadow_incomplete_se_altre_pagine(db):
    _enable(db, "shadow")
    product_a = _uuid()
    change = _change(1, "product", product_a, _product_payload(product_a))

    async def transport(action, body):
        return _page([change], has_more=True)

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["would_apply"] == 1 and result["incomplete"] is True
    diagnostics = pull_diagnostics(db)
    assert diagnostics["last_pull"]["incomplete"] is True


def test_shadow_decisione_sospesa_classificata_conflitto(db):
    _enable(db, "shadow")
    decision_uuid = _uuid()
    change = _change(1, "decision", decision_uuid, _decision_payload(
        decision_uuid, action="undo", undo_of_uuid=_uuid()))

    async def transport(action, body):
        return _page([change])

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["would_apply"] == 0 and result["conflict"] == 1


def test_shadow_decisione_riferimento_mancante_conflitto(db):
    _enable(db, "shadow")
    decision_uuid = _uuid()
    change = _change(1, "decision", decision_uuid,
                     _decision_payload(decision_uuid, product_uuid=_uuid()))

    async def transport(action, body):
        return _page([change])

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["would_apply"] == 0 and result["conflict"] == 1


# --- Row assertion: binding UUID ------------------------------------------

def _row_assertion_payload(product_uuid: str, invoice_hash: str = "hash-inventato-1"):
    return {
        "row_key": f"{invoice_hash}:0", "invoice_source_hash": invoice_hash,
        "row_index": 0, "product_uuid": product_uuid, "mode": "on",
        "reliable": True, "applied": True, "match_status": "confirmed",
        "match_band": "confirmed", "match_method": "human",
        "match_score": None, "identity_state": "confirmed",
        "product_status": "active", "contract_version": "product-identity-v1",
        "supplier_code": None, "supplier_code_normalized": None,
    }


def test_row_assertion_uuid_non_legato_bloccante(db):
    _enable(db, "on")
    product_uuid = _uuid()
    payload = _row_assertion_payload(product_uuid)
    change = _change(1, "row_assertion", _uuid(), payload)

    async def transport(action, body):
        return _page([change])

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result["blocked"] is True
    assert result["error_code"] == "pull_response_invalid"
    assert get_pull_cursor(db) == 0


def test_row_assertion_uuid_legato_senza_prodotto_locale_conflitto_c6(db):
    # C6: l'asserzione non è più sospesa a priori; senza prodotto locale
    # resta conflitto fail-closed per dipendenza mancante (inbox, cursore
    # avanza, nessuna applicazione inventata).
    _enable(db, "on")
    product_uuid = _uuid()
    payload = _row_assertion_payload(product_uuid)
    entity_uuid = row_assertion_entity_uuid(
        payload["row_key"], product_uuid, payload["invoice_source_hash"])
    change = _change(1, "row_assertion", entity_uuid, payload)

    async def transport(action, body):
        return _page([change])

    result = _run(pull_identity_sync(db, actor="utente-inventato", transport=transport))
    assert result.get("blocked") is not True
    assert result["conflict"] == 1 and result["cursor"] == 1
    inbox = db.scalars(select(IdentityInbox)).first()
    assert inbox.error_code == "dependency_missing"


# --- last_pull validato -----------------------------------------------------

def _last_pull_json(**over):
    summary = {
        "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "mode": "on", "dry_run": False, "blocked": False, "error_code": None,
        "cursor": 3, "applied": 2, "duplicate": 1, "skipped_own": 0,
        "conflict": 0, "would_apply": 0, "pulled": 3, "pages": 1,
        "incomplete": False,
    }
    summary.update(over)
    return json.dumps(summary)


def test_last_pull_incoerente_scarto(db):
    _set_setting(db, LAST_PULL_KEY, _last_pull_json(pulled=99))
    db.commit()
    assert pull_diagnostics(db)["last_pull"] is None


def test_last_pull_corrotto_scarto(db):
    _set_setting(db, LAST_PULL_KEY, _last_pull_json(at="non-una-data"))
    db.commit()
    assert pull_diagnostics(db)["last_pull"] is None
    _set_setting(db, LAST_PULL_KEY, "{json rotto")
    db.commit()
    assert pull_diagnostics(db)["last_pull"] is None


def test_last_pull_valido_conservato(db):
    _set_setting(db, LAST_PULL_KEY, _last_pull_json())
    db.commit()
    last_pull = pull_diagnostics(db)["last_pull"]
    assert last_pull is not None
    assert last_pull["pulled"] == 3 and last_pull["cursor"] == 3
