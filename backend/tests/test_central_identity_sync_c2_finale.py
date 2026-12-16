"""Regressioni finali C2 backend: soli dati inventati, nessun centrale reale.

Copre ciclo prodotto<->referente in shadow, segreto dispositivo locale,
referente alias/decisione, diagnostica ack mancanti, mapping errori
central_service/router. Nessun segreto reale: quelli generati vivono solo
nel DB temporaneo del test e non devono comparire nelle risposte.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import select

from app import central_service
from app.data_quality import build_data_quality_report, data_quality_csv
from app.identity_sync import (
    DEVICE_SECRET_KEY,
    _shadow_batches,
    _shadow_context,
    get_device_id,
    get_device_secret,
    push_identity_sync,
    set_sync_mode,
    sync_diagnostics,
)
from app.models import (
    AppSetting,
    IdentityOutbox,
    IdentitySyncEntityState,
    ProductAlias,
    ProductMatchDecision,
    Supplier,
)
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed

ACTOR = "utente-inventato"


def _supplier(db, *, weak=False):
    supplier = Supplier(
        ragione_sociale="Fornitore Inventato Srl",
        partita_iva=None if weak else "01234567897",
    )
    db.add(supplier)
    db.flush()
    return supplier


def _alias(db, product, supplier, description="DESCRIZIONE INVENTATA"):
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione=description, normalized=description.lower(),
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by=ACTOR, version=1,
    )
    db.add(alias)
    db.flush()
    return alias


def _provisional(db, name="Prodotto provvisorio inventato 100 g"):
    product = _product(db, name)
    product.identity_state = "provisional"
    product.source = None
    db.flush()
    return product


def _delete_secret(db):
    row = db.get(AppSetting, DEVICE_SECRET_KEY)
    if row is not None:
        db.delete(row)
    db.commit()


# --- Shadow: ciclo prodotto <-> referente ---------------------------------

def _envelope(counter, entity_type, entity_uuid, payload):
    return {
        "contract_version": "identity-sync-v1", "event_uuid": str(uuid.uuid4()),
        "device_id": str(uuid.uuid4()), "device_counter": counter,
        "entity_type": entity_type, "entity_uuid": entity_uuid,
        "change_type": "upsert", "base_revision": 0, "actor": ACTOR,
        "occurred_at": "2026-12-16T00:00:00Z", "payload": payload,
    }


def _product_envelope(counter, *, provisional=False):
    product_uuid = str(uuid.uuid4())
    name = f"Prodotto inventato {counter} 100 g"
    return _envelope(counter, "product", product_uuid, {
        "product_uuid": product_uuid, "canonical_name": name,
        "normalized_name": name.lower(), "status": "active",
        "identity_state": "provisional" if provisional else "confirmed",
        "referenced_by_confirmed": True, "source": None,
    })


def _alias_envelope(counter, product_uuid):
    alias_uuid = str(uuid.uuid4())
    return _envelope(counter, "alias", alias_uuid, {
        "alias_uuid": alias_uuid, "product_uuid": product_uuid,
        "scope": "supplier", "supplier_key": "01234567897",
        "supplier_key_weak": False, "description": "DESCRIZIONE INVENTATA",
        "normalized": "descrizione inventata", "supplier_code": None,
        "supplier_code_normalized": None, "status": "confirmed",
        "method": "human", "decided_by": ACTOR,
    })


def test_shadow_context_ciclo_prodotto_referente_no_recursion():
    product = _product_envelope(1, provisional=True)
    alias = _alias_envelope(2, product["entity_uuid"])
    decision_uuid = str(uuid.uuid4())
    decision = _envelope(3, "decision", decision_uuid, {
        "decision_uuid": decision_uuid, "action": "confirm_same",
        "actor": ACTOR, "product_uuid": product["entity_uuid"],
        "alias_uuid": alias["entity_uuid"], "source_key": "a" * 64,
        "idempotency_key": "decisione-inventata-ciclo",
    })
    envelopes = [product, alias, decision]
    by_key = {(e["entity_type"], e["entity_uuid"]): e for e in envelopes}
    memo: dict = {}
    # Prodotto -> referente; referente -> prodotto: ciclo legittimo.
    product_context = _shadow_context(envelopes, product, by_key, memo=memo)
    assert alias["event_uuid"] in {e["event_uuid"] for e in product_context}
    assert product["event_uuid"] not in {e["event_uuid"] for e in product_context}
    alias_context = _shadow_context(envelopes, alias, by_key, memo=memo)
    assert product["event_uuid"] in {e["event_uuid"] for e in alias_context}
    assert alias["event_uuid"] not in {e["event_uuid"] for e in alias_context}
    decision_context = _shadow_context(envelopes, decision, by_key, memo=memo)
    assert {product["event_uuid"], alias["event_uuid"]} <= {
        e["event_uuid"] for e in decision_context}


def test_shadow_batches_oltre_200_referente_stesso_batch_primari_unici():
    envelopes = [_product_envelope(i) for i in range(1, 200)]
    provisional = _product_envelope(200, provisional=True)
    alias = _alias_envelope(201, provisional["entity_uuid"])
    envelopes += [provisional, alias]
    batches = _shadow_batches(envelopes)
    assert all(len(batch) <= 200 for batch, _primaries in batches)
    primaries = [uuid_ for _batch, primary_uuids in batches
                 for uuid_ in primary_uuids]
    assert sorted(primaries) == sorted(e["event_uuid"] for e in envelopes)
    provisional_batch = next(
        batch for batch, primary_uuids in batches
        if provisional["event_uuid"] in primary_uuids)
    # Mai prodotto provisional da solo: referente nello stesso batch.
    assert alias["event_uuid"] in {e["event_uuid"] for e in provisional_batch}


# --- Segreto dispositivo ----------------------------------------------------

def test_device_secret_solo_shadow_on_stabile_e_mai_esposto(db):
    _seed(db)
    assert get_device_secret(db) is None
    off = set_sync_mode(db, "off", actor=ACTOR)
    assert get_device_secret(db) is None
    assert off["device_secret_configured"] is False

    shadow = set_sync_mode(db, "shadow", actor=ACTOR)
    secret = get_device_secret(db)
    assert secret and len(secret) >= 43
    assert shadow["device_secret_configured"] is True
    assert secret not in json.dumps(shadow)
    # Stabile tra riattivazioni e off (identità device continua), non ruotato.
    set_sync_mode(db, "off", actor=ACTOR)
    assert get_device_secret(db) == secret
    set_sync_mode(db, "shadow", actor=ACTOR)
    assert get_device_secret(db) == secret

    calls = []

    async def shadow_transport(action, payload):
        calls.append((action, payload))
        return {
            "contract_version": "identity-sync-v1", "dry_run": True,
            "persisted": False,
            "results": [{"event_uuid": e["event_uuid"], "status": "accepted",
                         "code": "valid_dry_run", "extra_fields_ignored": 0}
                        for e in payload["events"]],
        }

    result = asyncio.run(push_identity_sync(
        db, actor=ACTOR, transport=shadow_transport))
    assert secret not in json.dumps(result)
    assert calls and all(
        payload["device_secret"] == secret for _action, payload in calls)
    # Solo envelope gateway: mai dentro payload eventi/outbox/diagnostica.
    assert all(secret not in json.dumps(e["payload"])
               for _action, payload in calls for e in payload["events"])

    on = set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    assert get_device_secret(db) == secret
    assert secret not in json.dumps(on)
    assert secret not in json.dumps(sync_diagnostics(db))
    report = build_data_quality_report(db)
    assert secret not in json.dumps(report)
    assert secret not in data_quality_csv(report)
    assert all(secret not in event.payload_json
               for event in db.scalars(select(IdentityOutbox)))

    transport, push_calls = _push_transport()
    pushed = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert secret not in json.dumps(pushed)
    assert push_calls and all(
        payload["device_secret"] == secret for _action, payload in push_calls)
    assert all(secret not in json.dumps(e["payload"])
               for action, payload in push_calls if action == "identity_push"
               for e in payload["events"])


def test_device_secret_mancante_o_invalido_blocca_shadow_e_on(db):
    _seed(db)
    set_sync_mode(db, "shadow", actor=ACTOR)
    _delete_secret(db)
    calls = []

    async def transport(action, payload):
        calls.append(action)
        raise AssertionError("transport non deve essere chiamato")

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["blocked"] is True
    assert result["error_code"] == "device_secret_missing_local"
    assert calls == []

    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    _delete_secret(db)
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["blocked"] is True
    assert result["error_code"] == "device_secret_missing_local"
    assert calls == []  # nemmeno register
    assert all(e.status == "pending" and e.attempts == 0
               for e in db.scalars(select(IdentityOutbox)))

    # Valore invalido legacy: bloccato, non rigenerato in silenzio dal push.
    db.add(AppSetting(key=DEVICE_SECRET_KEY, value="corto-inventato"))
    db.commit()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["error_code"] == "device_secret_missing_local"
    assert db.get(AppSetting, DEVICE_SECRET_KEY).value == "corto-inventato"
    assert calls == []


# --- Referente alias / decisione ---------------------------------------------

def test_alias_debole_prodotto_provisional_sospeso_mai_pushato(db):
    supplier = _supplier(db, weak=True)
    product = _provisional(db)
    alias = _alias(db, product, supplier)
    db.commit()

    set_sync_mode(db, "shadow", actor=ACTOR)
    shadow_events = []

    async def shadow_transport(action, payload):
        shadow_events.extend(payload["events"])
        return {
            "contract_version": "identity-sync-v1", "dry_run": True,
            "persisted": False,
            "results": [{"event_uuid": e["event_uuid"], "status": "accepted",
                         "code": "valid_dry_run", "extra_fields_ignored": 0}
                        for e in payload["events"]],
        }

    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=shadow_transport))
    assert not {product.uuid, alias.uuid} & {
        e["entity_uuid"] for e in shadow_events}

    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    alias_event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == alias.uuid))
    assert alias_event is not None and alias_event.status == "suspended"
    assert alias_event.last_error_code == "dependency_missing_local"
    assert db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == product.uuid,
        IdentityOutbox.status == "pending")) is None
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["accepted"] == 0
    assert not [payload for action, payload in calls
                if action == "identity_push"]


def test_alias_syncabile_prodotto_provisional_stesso_batch_push(db):
    supplier = _supplier(db)
    product = _provisional(db)
    alias = _alias(db, product, supplier)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = {e.entity_type: e for e in db.scalars(select(IdentityOutbox))}
    assert events["product"].status == events["alias"].status == "pending"
    product_payload = json.loads(events["product"].payload_json)
    assert product_payload["identity_state"] == "provisional"
    assert product_payload["referenced_by_confirmed"] is True
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["accepted"] == 2
    batches = [payload["events"] for action, payload in calls
               if action == "identity_push"]
    assert len(batches) == 1
    assert {e["entity_uuid"] for e in batches[0]} == {product.uuid, alias.uuid}


def test_decisione_referente_prodotto_provisional_stesso_batch(db):
    product = _provisional(db)
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="confirm_same", actor=ACTOR,
        source_key="supplier:999|name:descrizione inventata",
        product_id=product.id, idempotency_key="decisione-inventata-ref",
    )
    db.add(decision)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = {e.entity_type: e for e in db.scalars(select(IdentityOutbox))}
    assert events["product"].status == events["decision"].status == "pending"
    assert json.loads(events["product"].payload_json)[
        "referenced_by_confirmed"] is True
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["accepted"] == 2
    batches = [payload["events"] for action, payload in calls
               if action == "identity_push"]
    assert len(batches) == 1
    assert {e["entity_uuid"] for e in batches[0]} == {
        product.uuid, decision.uuid}


def test_decisione_altro_actor_non_referente_prodotto_non_pushato(db):
    product = _provisional(db)
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="confirm_same", actor="altro-inventato",
        source_key="supplier:999|name:descrizione inventata",
        product_id=product.id, idempotency_key="decisione-inventata-altro",
    )
    db.add(decision)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    assert db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == product.uuid,
        IdentityOutbox.status == "pending")) is None
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    pushed = [e for action, payload in calls if action == "identity_push"
              for e in payload["events"]]
    assert product.uuid not in {e["entity_uuid"] for e in pushed}
    decision_event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == decision.uuid))
    assert decision_event.status == "pending" and decision_event.attempts == 0


def test_push_cap_200_prodotto_provisional_e_referente_stesso_batch(db):
    supplier = _supplier(db)
    for index in range(199):
        _product(db, f"Prodotto inventato filler {index} 100 g")
    product = _provisional(db)
    alias = _alias(db, product, supplier)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = [payload["events"] for action, payload in calls
               if action == "identity_push"]
    assert result["accepted"] == 201
    assert all(len(batch) <= 200 for batch in batches)
    provisional_batch = next(
        batch for batch in batches
        if any(e["entity_uuid"] == product.uuid for e in batch))
    assert alias.uuid in {e["entity_uuid"] for e in provisional_batch}


# --- Diagnostica acked decisions missing local --------------------------------

def test_acked_decisions_missing_local_solo_revisioni_ackate(db):
    _seed(db)
    local_decision = db.scalar(select(ProductMatchDecision))
    db.add_all([
        IdentitySyncEntityState(
            entity_type="decision", entity_uuid=str(uuid.uuid4()),
            central_revision=2, status="acked"),
        IdentitySyncEntityState(
            entity_type="decision", entity_uuid=local_decision.uuid,
            central_revision=1, status="acked"),
        # Conflitto mai ackato: revisione 0 non è un ack.
        IdentitySyncEntityState(
            entity_type="decision", entity_uuid=str(uuid.uuid4()),
            central_revision=0, status="conflict"),
        IdentitySyncEntityState(
            entity_type="product", entity_uuid=str(uuid.uuid4()),
            central_revision=3, status="acked"),
    ])
    db.commit()
    diagnostics = sync_diagnostics(db)["central_identity_sync"]
    assert diagnostics["acked_decisions_missing_local"] == 1
    report = build_data_quality_report(db)
    assert report["central_identity_sync"][
        "acked_decisions_missing_local"] == 1
    assert "acked_decisions_missing_local" in data_quality_csv(report)


# --- Register bloccato ---------------------------------------------------------

def test_register_errore_409_422_blocca_senza_push(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    for code in ("device_secret_mismatch", "device_identity_unbound_requires_manual_claim"):
        calls = []

        async def transport(action, payload, _code=code, _calls=calls):
            _calls.append(action)
            raise RuntimeError(_code)

        result = asyncio.run(push_identity_sync(
            db, actor=ACTOR, transport=transport))
        assert result["blocked"] is True and result["error_code"] == code
        assert calls == ["identity_register_device"]
    assert all(e.status == "pending" and e.attempts == 0
               for e in db.scalars(select(IdentityOutbox)))


def test_register_risposta_non_ok_blocca_senza_push(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    calls = []

    async def transport(action, payload):
        calls.append(action)
        return {"ok": False, "code": "primary_device_mismatch",
                "persisted": False}

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["blocked"] is True
    assert result["error_code"] == "primary_device_mismatch"
    assert calls == ["identity_register_device"]


# --- central_service: 409/422 ---------------------------------------------------

class _FakeResponse:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data
        self.is_success = 200 <= status_code < 300
        # Shape reale httpx: il producer legge response.text per rifiutare
        # chiavi JSON duplicate prima del parsing.
        self.text = json.dumps(data)

    def json(self):
        return self._data


def _fake_gateway(monkeypatch, status_code, data):
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            return _FakeResponse(status_code, data)

    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(
        central_service, "_credentials",
        lambda: ("utente-inventato", "pin-inventato"))
    monkeypatch.setattr(central_service.httpx, "AsyncClient", FakeClient)


@pytest.mark.parametrize("action,status,data,expected", [
    ("identity_register_device", 409,
     {"ok": False, "code": "device_secret_mismatch"}, "device_secret_mismatch"),
    ("identity_register_device", 422,
     {"ok": False, "code": "device_secret_required", "results": []},
     "device_secret_required"),
    ("identity_revoke_device", 409,
     {"ok": False, "code": "primary_revoke_requires_transfer_or_confirm"},
     "primary_revoke_requires_transfer_or_confirm"),
    ("identity_transfer_primary", 422,
     {"ok": False, "code": "device_not_registered", "results": []},
     "device_not_registered"),
    ("identity_push", 409,
     {"ok": False, "code": "device_revoked", "results": []}, "device_revoked"),
    ("identity_push", 422,
     {"ok": False, "code": "gateway_batch_invalid"}, "gateway_batch_invalid"),
    ("identity_shadow_check", 422,
     {"ok": False, "code": "device_secret_required"},
     "device_secret_required"),
    # Code libero/non macchina: mai riecheggiato.
    ("identity_register_device", 409,
     {"ok": False, "code": "testo libero inventato!"}, "gateway_http_409"),
])
def test_central_service_errori_non_sono_successi(
        monkeypatch, action, status, data, expected):
    _fake_gateway(monkeypatch, status, data)
    with pytest.raises(RuntimeError, match=f"^{expected}$"):
        asyncio.run(central_service.central_identity_gateway_action(action, {}))


@pytest.mark.parametrize("action", ["identity_push", "identity_shadow_check"])
def test_central_service_422_con_results_restituito(monkeypatch, action):
    data = {"ok": False, "code": "partial_results",
            "results": [{"event_uuid": str(uuid.uuid4()),
                         "status": "rejected", "code": "invalid_payload"}]}
    _fake_gateway(monkeypatch, 422, data)
    assert asyncio.run(
        central_service.central_identity_gateway_action(action, {})) == data


def test_central_service_successo_restituito(monkeypatch):
    data = {"ok": True, "code": "device_registered", "persisted": True}
    _fake_gateway(monkeypatch, 200, data)
    assert asyncio.run(central_service.central_identity_gateway_action(
        "identity_register_device", {})) == data


# --- Router revoke/transfer ------------------------------------------------------

def _router_gateway(monkeypatch, behaviour):
    calls = []

    async def fake(action, payload):
        calls.append((action, payload))
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour

    monkeypatch.setattr(
        "app.routers.product_identity_eye.central_identity_gateway_action", fake)
    return calls


def test_router_revoke_transfer_inviano_secret_locale_non_esposto(
        client, db, monkeypatch):
    set_sync_mode(db, "shadow", actor=ACTOR)
    secret = get_device_secret(db)
    device_id = get_device_id(db)
    calls = _router_gateway(monkeypatch, {"ok": True, "code": "device_revoked"})
    response = client.post(
        "/api/eye/product-identity/sync/device/revoke",
        json={"confirm_revoke": True, "confirm_revoke_primary": True})
    assert response.status_code == 200, response.text
    assert secret not in response.text
    assert calls[0][0] == "identity_revoke_device"
    assert calls[0][1]["device_id"] == device_id
    assert calls[0][1]["device_secret"] == secret
    assert response.json()["mode"] == "off"
    assert response.json()["primary_confirmed"] is False
    assert response.json()["central_primary_verified"] is False

    calls = _router_gateway(
        monkeypatch, {"ok": True, "code": "primary_transferred"})
    target = str(uuid.uuid4())
    response = client.post(
        "/api/eye/product-identity/sync/device/transfer-primary",
        json={"confirm_primary_transfer": True, "target_device_id": target})
    assert response.status_code == 200, response.text
    assert secret not in response.text
    assert calls[0][0] == "identity_transfer_primary"
    assert calls[0][1]["device_secret"] == secret
    assert calls[0][1]["target_device_id"] == target
    assert response.json()["mode"] == "off"
    assert response.json()["primary_confirmed"] is False


@pytest.mark.parametrize("error,status,code", [
    (RuntimeError("device_secret_mismatch"), 409, "device_secret_mismatch"),
    (RuntimeError("primary_device_required"), 409, "primary_device_required"),
    (RuntimeError("gateway_unavailable"), 503, "gateway_unavailable"),
    (RuntimeError("identity_rate_limited"), 503, "identity_rate_limited"),
    (RuntimeError("device_not_registered"), 422, "device_not_registered"),
    (RuntimeError("testo libero inventato!"), 422, "device_operation_failed"),
])
def test_router_device_error_mapping(
        client, db, monkeypatch, error, status, code):
    set_sync_mode(db, "shadow", actor=ACTOR)
    secret = get_device_secret(db)
    _router_gateway(monkeypatch, error)
    response = client.post(
        "/api/eye/product-identity/sync/device/revoke",
        json={"confirm_revoke": True})
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code
    assert secret not in response.text


@pytest.mark.parametrize("result,code", [
    ({"ok": False, "code": "primary_revoke_requires_transfer_or_confirm"},
     "primary_revoke_requires_transfer_or_confirm"),
    ({"ok": False, "code": "testo libero inventato!"},
     "device_operation_failed"),
    ({"code": "device_revoked"}, "device_revoked"),
])
def test_router_device_risposta_non_ok_e_409(
        client, db, monkeypatch, result, code):
    set_sync_mode(db, "shadow", actor=ACTOR)
    _router_gateway(monkeypatch, result)
    response = client.post(
        "/api/eye/product-identity/sync/device/transfer-primary",
        json={"confirm_primary_transfer": True,
              "target_device_id": str(uuid.uuid4())})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == code


def test_router_revoke_altro_device_o_secret_mancante_non_chiama_gateway(
        client, db, monkeypatch):
    set_sync_mode(db, "shadow", actor=ACTOR)
    secret = get_device_secret(db)
    calls = _router_gateway(monkeypatch, {"ok": True, "code": "device_revoked"})
    response = client.post(
        "/api/eye/product-identity/sync/device/revoke",
        json={"confirm_revoke": True, "device_id": str(uuid.uuid4())})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "device_mismatch_local"
    assert calls == [] and secret not in response.text

    _delete_secret(db)
    response = client.post(
        "/api/eye/product-identity/sync/device/revoke",
        json={"confirm_revoke": True})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "device_secret_missing_local"
    assert calls == []
    response = client.post(
        "/api/eye/product-identity/sync/device/transfer-primary",
        json={"confirm_primary_transfer": True,
              "target_device_id": str(uuid.uuid4())})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "device_secret_missing_local"
    assert calls == []
