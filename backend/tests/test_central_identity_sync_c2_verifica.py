"""Regressioni verifica C2 56a30cb: dati inventati, transport simulato."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select

from app.data_quality import build_data_quality_report, data_quality_csv
from app import identity_sync
from app.identity_sync import (
    _shadow_batches, deactivate_primary_local, push_identity_sync,
    retry_dead_letters, set_sync_mode, sync_diagnostics,
)
from app.models import (
    AppSetting, IdentityOutbox, IdentitySyncEntityState, ProductAlias,
    ProductMatchDecision, Supplier,
)
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed
from tests.test_central_identity_sync_c2_finale import _alias_envelope, _product_envelope

ACTOR = "utente-inventato"


def _provisional(db, name="Provvisorio inventato 100 g"):
    product = _product(db, name)
    product.identity_state = "provisional"
    product.source = None
    db.flush()
    return product


def test_counter_spedizione_altro_actor_e_retry_stabile(db):
    _seed(db)
    decision = db.scalar(select(ProductMatchDecision))
    decision.actor = "altro-inventato"
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, calls = _push_transport()
    first = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert first["skipped_actor_mismatch"] == 1
    first_counters = [e["device_counter"] for a, p in calls if a == "identity_push"
                      for e in p["events"]]
    assert first_counters == sorted(first_counters)
    decision_event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_type == "decision"))
    assert decision_event.shipping_counter is None and decision_event.attempts == 0
    transport2, calls2 = _push_transport()
    asyncio.run(push_identity_sync(db, actor="altro-inventato", transport=transport2))
    second_counters = [e["device_counter"] for a, p in calls2 if a == "identity_push"
                       for e in p["events"]]
    assert second_counters and min(second_counters) > max(first_counters)


def test_counter_barriera_esito_ignoto_e_retry_stesso(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    calls = []

    async def fail_transport(action, payload):
        calls.append((action, payload))
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        raise RuntimeError("gateway_unavailable")

    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=fail_transport))
    assigned = [(e.event_uuid, e.shipping_counter) for e in db.scalars(
        select(IdentityOutbox).where(IdentityOutbox.shipping_counter.is_not(None)))]
    assert assigned
    _product(db, "Nuovo inventato dopo failure 100 g")
    db.commit()
    transport, calls2 = _push_transport()
    # Backoff non scaduto: nessun primo invio nuovo supera gli assegnati.
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert not [p for a, p in calls2 if a == "identity_push"]
    for event in db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.shipping_counter.is_not(None))):
        event.next_attempt_at = datetime.now() - timedelta(seconds=1)
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    retried = [(e["event_uuid"], e["device_counter"]) for a, p in calls2
               if a == "identity_push" for e in p["events"]]
    assert set(assigned) <= set(retried)


def test_referente_alias_counter_minore_e_multi_prodotto_stesso_batch(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier); db.flush()
    a = _provisional(db, "Provvisorio A inventato 100 g")
    b = _provisional(db, "Provvisorio B inventato 100 g")
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="mark_variants", actor=ACTOR,
        source_key="inventata-multi", product_id=a.id, related_product_id=b.id,
        idempotency_key="inventata-multi")
    db.add(decision); db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = [p["events"] for action, p in calls if action == "identity_push"]
    assert result["accepted"] == 3 and len(batches) == 1
    assert {e["entity_uuid"] for e in batches[0]} == {a.uuid, b.uuid, decision.uuid}


def test_referente_ackato_soddisfa_prodotto_provisional(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier); db.flush()
    product = _provisional(db)
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA", normalized="descrizione inventata",
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by=ACTOR, version=1)
    db.add(alias); db.flush()
    alias_state_payload = identity_sync.alias_payload(db, alias)
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.uuid, central_revision=1,
        status="acked", payload_json=json.dumps(alias_state_payload),
        payload_hash=identity_sync._payload_hash(alias_state_payload)))
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    # Simula alias già ackato rimosso dall'outbox: resta solo prodotto.
    for event in list(db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.entity_type == "alias"))):
        db.delete(event)
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["accepted"] >= 1
    assert any(e["entity_uuid"] == product.uuid for a, p in calls
               if a == "identity_push" for e in p["events"])


def test_snapshot_undo_non_piu_sospeso_c4(db):
    # C4: la decisione undo dello snapshot parte come le altre; gli
    # effetti restano dietro barriera solo finché non è ackata.
    _seed(db)
    original = db.scalar(select(ProductMatchDecision))
    undo = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="undo", actor=ACTOR,
        source_key=original.source_key, product_id=original.product_id,
        alias_id=original.alias_id, undo_of_id=original.id,
        idempotency_key="undo-inventato")
    db.add(undo); db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    # L'undo dipende dalla decisione originale: parte al giro successivo,
    # quando la dipendenza è ackata (ordine causale, mai in parallelo).
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    pushed_uuids = {e["entity_uuid"] for a, p in calls if a == "identity_push"
                    for e in p["events"]}
    assert undo.uuid in pushed_uuids
    assert db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == undo.uuid)).status == "acked"


def test_shadow_catena_union_find_cap_200():
    envelopes = []
    products = [_product_envelope(i + 1, provisional=True) for i in range(150)]
    envelopes.extend(products)
    for i in range(149):
        decision_uuid = str(uuid.uuid4())
        envelopes.append({
            "contract_version": "identity-sync-v1", "event_uuid": str(uuid.uuid4()),
            "device_id": str(uuid.uuid4()), "device_counter": 151 + i,
            "entity_type": "decision", "entity_uuid": decision_uuid,
            "change_type": "decision", "base_revision": 0, "actor": ACTOR,
            "occurred_at": "2026-12-16T00:00:00Z",
            "payload": {"decision_uuid": decision_uuid, "action": "mark_variants",
                        "actor": ACTOR,
                        "product_uuid": products[i]["entity_uuid"],
                        "related_product_uuid": products[i + 1]["entity_uuid"],
                        "source_key": "a" * 64,
                        "idempotency_key": f"catena-{i}"},
        })
    batches = _shadow_batches(envelopes)
    assert all(len(batch) <= 200 for batch, _ in batches)
    primaries = [u for _, ps in batches for u in ps]
    assert sorted(primaries) == sorted(e["event_uuid"] for e in envelopes)


def test_dead_letter_retry_nuovo_evento_e_deactivate_primary(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = db.scalars(select(IdentityOutbox)).first()
    old_uuid = event.event_uuid
    event.status = "dead_letter"; event.attempts = 3
    event.shipping_counter = 999; event.last_error_code = "base_revision_divergent"
    db.commit()
    result = retry_dead_letters(db)
    db.refresh(event)
    assert result["requeued"] == 1
    assert event.event_uuid != old_uuid and event.shipping_counter is None
    diagnostics = deactivate_primary_local(db)
    assert diagnostics["mode"] == "off"
    assert diagnostics["primary_confirmed"] is False
    assert diagnostics["central_primary_verified"] is False


def test_device_cambiato_snapshot_recupera_evento_mai_tentato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    old_device = sync_diagnostics(db)["central_identity_sync"]["device_id"]
    db.get(AppSetting, "central_identity_device_id").value = str(uuid.uuid4())
    db.commit()
    set_sync_mode(db, "off", actor=ACTOR)
    result = set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    assert result["device_id"] != old_device
    assert all(e.device_id == result["device_id"] for e in db.scalars(
        select(IdentityOutbox).where(IdentityOutbox.status == "pending")))


def test_csv_diagnostica_basi_sottoinsiemi_e_last_push(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, _ = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    report = build_data_quality_report(db)
    block = report["central_identity_sync"]
    assert sum(block["outbox"]["pending_by_entity"].values()) == block["outbox"]["pending"]
    assert sum(block["outbox"]["error_codes"].values()) == (
        block["outbox"]["conflict"] + block["outbox"]["dead_letter"]
        + block["outbox"]["suspended"])
    csv_text = data_quality_csv(report)
    for expected in (
        "contract_version", "primary_locally_confirmed",
        "central_primary_verified_at", "pull_applied", "preparatory_until",
        "outbox_unknown_outcome_assigned", "outbox_pushing_by_entity",
        "outbox_conflict_by_entity", "outbox_dead_letter_by_entity",
        "oldest_pending_at", "oldest_suspended_at", "last_push_ok",
        "sottoinsieme di acked", "base conflict+dead_letter+suspended",
        "C3: pull applicato con cursore e inbox",
    ):
        assert expected in csv_text, expected
