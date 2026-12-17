"""C6 righe centrali con identità: soli dati inventati, nessun centrale reale.

Copre: cattura asserzioni riga affidabili in outbox (snapshot di
attivazione, before_flush e hook bulk matcher), mai suggerite/shadow;
push con ack; applicazione pull su PC ricevente (match locale creato
dall'asserzione centrale, duplicati e conflitti fail-closed);
diagnostica C6.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.identity_pull import apply_changes
from app.identity_sync import (
    SYNC_MODE_KEY,
    _set_setting,
    capture_row_assertions,
    get_device_id,
    get_device_secret,
    push_identity_sync,
    row_assertion_entity_uuid,
    set_sync_mode,
    sync_diagnostics,
)
from app.models import (
    AppSetting,
    IdentityInbox,
    IdentityOutbox,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    Supplier,
)

OTHER_DEVICE = "33333333-3333-4333-8333-333333333333"
HASH = "hash-inventato-c6"


def _uuid() -> str:
    return str(uuid.uuid4())


def _product(db, name="Prodotto inventato C6 100 g", **kwargs):
    fields = {
        "uuid": str(uuid.uuid4()), "nome_canonico": name,
        "nome_normalizzato": name.lower(), "categoria": "Inventata",
        "status": "active", "identity_state": "confirmed",
        "source": "review_queue", "version": 1,
    }
    fields.update(kwargs)
    product = Product(**fields)
    db.add(product)
    db.flush()
    return product


def _invoice_with_match(db, product, *, status="auto_high", invoice_hash=HASH):
    supplier = db.scalars(select(Supplier).where(
        Supplier.partita_iva == "01234567897")).first()
    if supplier is None:
        supplier = Supplier(ragione_sociale="Fornitore Inventato C6 Srl",
                            partita_iva="01234567897")
        db.add(supplier)
        db.flush()
    invoice = Invoice(supplier_id=supplier.id, numero="C6-1",
                      data=date(2026, 12, 1), hash_file=invoice_hash)
    db.add(invoice)
    db.flush()
    row = InvoiceRow(invoice_id=invoice.id, product_id=product.id,
                     descrizione_originale="DESCRIZIONE INVENTATA C6",
                     descrizione_normalizzata="descrizione inventata c6",
                     codice_articolo_fornitore="abc 123",
                     codice_articolo_normalizzato="ABC 123")
    db.add(row)
    db.flush()
    match = InvoiceRowMatch(invoice_row_id=row.id, product_id=product.id,
                            status=status, method="matcher",
                            score=Decimal("0.98"))
    db.add(match)
    db.flush()
    return supplier, invoice, row, match


def _row_events(db):
    return [e for e in db.scalars(select(IdentityOutbox))
            if e.entity_type == "row_assertion"]


def _enable_identity_on(db):
    db.add(AppSetting(key="product_identity_v1_mode", value="on"))
    db.commit()


# --- Cattura ---------------------------------------------------------------

def test_snapshot_attivazione_include_asserzione_affidabile_non_sospesa(db):
    product = _product(db)
    _invoice_with_match(db, product)
    db.commit()
    _enable_identity_on(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    events = _row_events(db)
    assert len(events) == 1
    event = events[0]
    assert event.status == "pending"
    assert event.last_error_code is None
    import json
    payload = json.loads(event.payload_json)
    assert payload["row_key"] == f"{HASH}:0"
    assert payload["product_uuid"] == str(product.uuid).lower()
    assert payload["match_status"] == "auto_high" and payload["reliable"] is True
    assert event.entity_uuid == row_assertion_entity_uuid(
        payload["row_key"], payload["product_uuid"], HASH)


def test_cattura_before_flush_e_invalidazione_se_non_piu_affidabile(db):
    product = _product(db)
    _invoice_with_match(db, product)
    db.commit()
    _enable_identity_on(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    assert len(_row_events(db)) == 1
    # Nuova fattura/riga/match dopo l'attivazione: cattura transazionale.
    _supplier2, _invoice2, _row2, _match2 = _invoice_with_match(
        db, product, invoice_hash="hash-inventato-c6-b")
    db.commit()
    events = _row_events(db)
    assert len(events) == 2
    assert all(e.status == "pending" for e in events)
    # Il match non è più affidabile: asserzione pendente invalidata.
    _match2.status = "suggested"
    db.commit()
    events = _row_events(db)
    assert len(events) == 1
    import json
    assert json.loads(events[0].payload_json)["invoice_source_hash"] == HASH


def test_capture_row_assertions_hook_bulk(db):
    product = _product(db)
    _supplier, _invoice, row, _match = _invoice_with_match(db, product)
    db.commit()
    _enable_identity_on(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    baseline = len(_row_events(db))
    _supplier2, _invoice2, row2, match2 = _invoice_with_match(
        db, product, status="suggested", invoice_hash="hash-inventato-c6-c")
    db.commit()
    assert len(_row_events(db)) == baseline
    match2.status = "confirmed"
    db.commit()
    # La modifica ORM ha già catturato; l'hook bulk è idempotente.
    assert capture_row_assertions(db, [row2.id]) >= 0
    db.commit()
    keys = {e.entity_uuid for e in _row_events(db)}
    assert row_assertion_entity_uuid(
        "hash-inventato-c6-c:0", str(product.uuid).lower(),
        "hash-inventato-c6-c") in keys
    assert capture_row_assertions(db, [row.id]) >= 0


def test_push_asserzione_ack(db):
    product = _product(db)
    _invoice_with_match(db, product)
    db.commit()
    _enable_identity_on(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")

    async def transport(action, payload):
        if action == "identity_register_device":
            return {"ok": True, "code": "device_registered", "persisted": True,
                    "device_id": payload["device_id"], "primary": True}
        results = []
        for index, event in enumerate(payload["events"], start=1):
            results.append({"event_uuid": event["event_uuid"], "status": "accepted",
                            "code": "accepted", "seq": index, "revision": 1,
                            "extra_fields_ignored": 0})
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": results,
                "accepted": len(results), "duplicate": 0, "conflict": 0, "rejected": 0}

    result = asyncio.run(push_identity_sync(
        db, actor="utente-inventato", transport=transport))
    assert result["accepted"] >= 1
    events = _row_events(db)
    assert len(events) == 1 and events[0].status == "acked"


def test_diagnostica_asserzioni_c6(db):
    product = _product(db)
    _invoice_with_match(db, product)
    db.commit()
    _enable_identity_on(db)
    set_sync_mode(db, "on", confirm_primary=True, actor="utente-inventato")
    block = sync_diagnostics(db)["central_identity_sync"]
    assert block["row_assertions_suspended_until_c6"] == 1
    assert "C6" in block["row_assertions_basis"]


# --- Pull (PC ricevente: consultazione) -------------------------------------

def _enable_pull(db, mode="on"):
    _set_setting(db, SYNC_MODE_KEY, mode)
    get_device_id(db, create=True)
    get_device_secret(db, create=True)
    db.commit()


def _assertion_payload(product_uuid: str, **over):
    payload = {
        "row_key": f"{HASH}:0", "invoice_source_hash": HASH, "row_index": 0,
        "product_uuid": product_uuid, "mode": "on", "reliable": True,
        "applied": True, "match_status": "confirmed", "match_band": "confirmed",
        "match_method": "human", "match_score": None,
        "identity_state": "confirmed", "product_status": "active",
        "contract_version": "product-identity-v1",
        "supplier_code": None, "supplier_code_normalized": None,
    }
    payload.update(over)
    return payload


def _change(seq: int, payload: dict):
    return {
        "seq": seq, "event_uuid": _uuid(), "entity_type": "row_assertion",
        "entity_uuid": row_assertion_entity_uuid(
            payload["row_key"], payload["product_uuid"],
            payload["invoice_source_hash"]),
        "revision": 1, "change_type": "upsert", "payload": payload,
        "actor": "utente-inventato", "device_id": OTHER_DEVICE,
        "base_revision": 0,
    }


def _local_invoice(db, product=None):
    supplier = Supplier(ragione_sociale="Fornitore Inventato C6 Srl",
                        partita_iva="01234567897")
    db.add(supplier)
    db.flush()
    invoice = Invoice(supplier_id=supplier.id, numero="C6-1",
                      data=date(2026, 12, 1), hash_file=HASH)
    db.add(invoice)
    db.flush()
    row = InvoiceRow(invoice_id=invoice.id,
                     descrizione_originale="DESCRIZIONE INVENTATA C6",
                     descrizione_normalizzata="descrizione inventata c6")
    db.add(row)
    db.commit()
    return invoice, row


def test_pull_applica_asserzione_su_match_locale(db):
    _enable_pull(db)
    product = _product(db)
    db.commit()
    _invoice, row = _local_invoice(db)
    change = _change(1, _assertion_payload(str(product.uuid)))
    counts = apply_changes(db, [change], apply=True, own_device_id="altro")
    db.commit()
    assert counts["applied"] == 1
    match = db.scalars(select(InvoiceRowMatch).where(
        InvoiceRowMatch.invoice_row_id == row.id)).first()
    assert match is not None and match.product_id == product.id
    assert match.status == "confirmed"
    # Replay con seq nuova ma stessa asserzione: duplicato, nessun doppione.
    counts = apply_changes(db, [_change(2, _assertion_payload(str(product.uuid)))],
                           apply=True, own_device_id="altro")
    db.commit()
    assert counts["duplicate"] == 1
    assert len(db.scalars(select(InvoiceRowMatch)).all()) == 1


def test_pull_asserzione_divergente_conflitto_senza_sovrascrivere(db):
    _enable_pull(db)
    product = _product(db)
    other = _product(db, "Prodotto inventato C6 altro")
    db.commit()
    _invoice, row = _local_invoice(db)
    db.add(InvoiceRowMatch(invoice_row_id=row.id, product_id=other.id,
                           status="confirmed", method="human"))
    db.commit()
    counts = apply_changes(db, [_change(1, _assertion_payload(str(product.uuid)))],
                           apply=True, own_device_id="altro")
    db.commit()
    assert counts["conflict"] == 1
    inbox = db.scalars(select(IdentityInbox)).first()
    assert inbox.error_code == "row_assertion_divergent"
    match = db.scalars(select(InvoiceRowMatch)).first()
    assert match.product_id == other.id


def test_pull_asserzione_fail_closed_casi_limite(db):
    _enable_pull(db)
    archived = _product(db, "Prodotto inventato C6 archiviato", status="archived")
    provisional = _product(db, "Prodotto inventato C6 provvisorio",
                           identity_state="provisional")
    db.commit()
    _local_invoice(db)
    for seq, target in ((1, archived), (2, provisional)):
        counts = apply_changes(db, [_change(seq, _assertion_payload(str(target.uuid)))],
                               apply=True, own_device_id="altro")
        db.commit()
        assert counts["conflict"] == 1
    codes = {i.error_code for i in db.scalars(select(IdentityInbox))}
    assert codes == {"row_assertion_identity_invalid"}
    # Fattura assente in locale: conflitto dichiarato, niente match.
    missing = _product(db, "Prodotto inventato C6 senza fattura")
    db.commit()
    payload = _assertion_payload(str(missing.uuid), invoice_source_hash="hash-assente-c6",
                                 row_key="hash-assente-c6:0")
    counts = apply_changes(db, [_change(3, payload)], apply=True, own_device_id="altro")
    db.commit()
    assert counts["conflict"] == 1
    assert db.scalars(select(InvoiceRowMatch)).all() == []


def test_pull_shadow_asserzione_would_apply_senza_scritture(db):
    _enable_pull(db, "shadow")
    product = _product(db)
    db.commit()
    _invoice, _row = _local_invoice(db)
    counts = apply_changes(db, [_change(1, _assertion_payload(str(product.uuid)))],
                           apply=False, own_device_id="altro")
    assert counts["would_apply"] == 1 and counts["conflict"] == 0
    assert db.scalars(select(InvoiceRowMatch)).all() == []
