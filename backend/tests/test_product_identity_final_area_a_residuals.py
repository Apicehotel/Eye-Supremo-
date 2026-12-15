"""Residui finali area A PR #152. Solo dati inventati."""
import asyncio
import json
import uuid
from datetime import date
from decimal import Decimal

from app import central_service
from app.agent_orchestrator import (
    _merge_selector_reports,
    _report_from_rows,
    _row_price,
    _slim_identity,
    _slim_selector_matches,
)
from app.central_cache import cached_row_search
from app.central_service import central_invoice_search, central_product_page
from app.models import (
    AppSetting,
    CentralInvoiceCache,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductTracking,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import identity_diagnostics, set_product_identity_mode
from app.product_identity_integration import (
    identity_coverage_diagnostics,
    mark_local_authoritative,
    resolve_product_reference,
)
from app.report_service import historical_product_report
from app.routers import api as api_router
from app.routers.api import _batch_local_products, _stable_configs_local, _stable_tracking_local

_counter = 0


def _supplier(db, name="Fornitore Finale Area A SRL"):
    item = Supplier(ragione_sociale=name)
    db.add(item)
    db.flush()
    return item


def _product(db, name, **kwargs):
    item = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source="manual",
        **kwargs,
    )
    db.add(item)
    db.flush()
    return item


def _alias(db, product, description, *, status="confirmed"):
    item = ProductAlias(
        product_id=product.id, supplier_id=None, descrizione=description,
        normalized=normalize_text(description), scope="global", status=status,
        confirmed=status == "confirmed",
        method="human" if status == "confirmed" else "matcher",
        score=Decimal("1") if status == "confirmed" else Decimal("0.8"),
    )
    db.add(item)
    db.flush()
    return item


def _row(db, supplier, description, *, product=None, total="10.00",
         invoice_date=date(2026, 1, 10), unit="pz"):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"FINALE-A-{_counter}",
        data=invoice_date, imponibile=Decimal(total), iva=Decimal("0"),
        totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product.id if product else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit,
        prezzo_unitario=Decimal(total), prezzo_normalizzato=Decimal(total),
        totale_riga=Decimal(total), confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    if product:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id, status="confirmed",
            method="human", score=Decimal("1"), evidence_json="{}",
        ))
        db.flush()
    return row


def _contract(product_uuid, canonical, *, mode="shadow", status="confirmed",
              band=None, reliable=False):
    band = band or status
    would = bool(
        not reliable and (
            (mode == "shadow" and status in {"confirmed", "auto_high"})
            or (status == "suggested" and band == "auto_high")
        )
    )
    would_include = bool(
        reliable or (mode == "shadow" and status in {"confirmed", "auto_high"})
    )
    return {
        "contract_version": "product-identity-v1",
        "mode": mode,
        "state": status,
        "reliable": reliable,
        "applied": reliable,
        "would_be_reliable": would,
        "would_include_in_on": would_include,
        "exclusion_reason": (
            None if would_include
            else "identity_suggested" if status == "suggested"
            else f"identity_{status}"
        ),
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": None if reliable else product_uuid,
        "canonical_name": canonical if reliable else "RIGA INVENTATA",
        "candidate_canonical_name": None if reliable else canonical,
        "fallback_name": "RIGA INVENTATA",
        "identity_state": "confirmed",
        "product_status": "active",
        "match_status": status,
        "match_band": band,
        "supplier_id_local": 7,
    }


def _cache_row(db, hash_, description, *, contract=None, code=None, price=10):
    row = {
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "unit_price": price, "line_total": price,
        "normalized_price": price, "normalized_unit": "pz",
        "analysis_status": "product",
    }
    if contract is not None:
        row["product_identity"] = contract
    if code:
        row["supplier_code"] = code
    payload = {
        "invoice_number": hash_, "invoice_date": "2026-02-01",
        "supplier_name": "Fornitore Cache Finale SRL", "total": price,
        "rows": [row],
    }
    db.add(CentralInvoiceCache(
        source_hash=hash_, invoice_number=hash_, invoice_date=date(2026, 2, 1),
        supplier_name="Fornitore Cache Finale SRL", total=Decimal(str(price)),
        search_text=f"{hash_} {description}", payload_json=json.dumps(payload),
    ))
    db.flush()


def test_report_third_uuid_other_and_shadow_only_candidate(db):
    supplier = _supplier(db)
    query = "Prodotto Finale Inventato"
    product_a = _product(db, "Prodotto Finale Alfa")
    product_b = _product(db, "Prodotto Finale Beta")
    product_c = _product(db, "Prodotto Finale Gamma")
    _alias(db, product_a, query)
    _alias(db, product_b, query)
    _row(db, supplier, query, product=product_a, total="10.00")
    _row(db, supplier, query, product=product_b, total="20.00")
    _row(db, supplier, query, product=product_c, total="30.00")
    set_product_identity_mode(db, "on")
    db.commit()

    report = historical_product_report(db, query)
    assert report["summary"] is None
    assert {m["product_uuid"] for m in report["identity_matches"]} == {
        product_a.uuid, product_b.uuid,
    }
    assert report["identity"]["included_rows"] == 0
    assert report["identity"]["excluded_rows"] == 3
    excluded = report["excluded_identity_points"]
    assert len(excluded) == 3
    other = [
        point for point in excluded
        if point["identity"].get("exclusion_reason") == "identity_other_product"
    ]
    assert len(other) == 1
    assert other[0]["identity"]["would_include_in_on"] is False
    assert other[0]["identity"]["reliable"] is False


def test_report_shadow_multi_candidate_only_one_present_no_stale_excluded(db):
    supplier = _supplier(db)
    query = "Prodotto Shadow Finale"
    product_a = _product(db, "Prodotto Shadow Alfa")
    product_b = _product(db, "Prodotto Shadow Beta")
    _alias(db, product_a, query)
    _alias(db, product_b, query)
    _row(db, supplier, query, product=product_a, total="10.00")
    set_product_identity_mode(db, "shadow")
    db.commit()

    report = historical_product_report(db, query)
    assert report["identity"]["included_rows"] == 1
    assert report["identity"]["excluded_rows"] == 0
    assert report["excluded_identity_points"] == []
    assert [m["product_uuid"] for m in report["identity_matches"]] == [product_a.uuid]
    assert report["identity_matches"][0]["label"] == "identity_preview"
    assert report["identity_matches"][0]["identity"]["would_include_in_on"] is True


def test_resolve_alias_global_conflicts_and_predecessor(db):
    product_a = _product(db, "Prodotto Alias Finale")
    archived = _product(db, "Prodotto Archivio Finale", status="archived")
    _alias(db, archived, "Prodotto Alias Finale")
    db.commit()
    assert resolve_product_reference(db, source_name="Prodotto Alias Finale") is None
    assert resolve_product_reference(
        db, product_uuid=product_a.uuid, source_name="Prodotto Alias Finale",
    ) is None

    clean = _product(db, "Prodotto Pulito Finale")
    other = _product(db, "Prodotto Altro Finale")
    _alias(db, other, "Prodotto Pulito Finale", status="rejected")
    db.commit()
    assert resolve_product_reference(
        db, source_name="Prodotto Pulito Finale",
    ).id == clean.id

    rejected_self = _product(db, "Prodotto Respinto Finale")
    _alias(db, rejected_self, "Prodotto Respinto Finale", status="rejected")
    db.commit()
    assert resolve_product_reference(
        db, source_name="Prodotto Respinto Finale",
    ) is None

    successor = _product(db, "Prodotto Successore Finale")
    predecessor = _product(
        db, "Prodotto Predecessore Finale", status="merged",
        merged_into_id=successor.id,
    )
    _alias(db, predecessor, "Alias Successore Finale")
    _alias(db, successor, "Alias Successore Finale")
    db.commit()
    assert resolve_product_reference(
        db, source_name="Alias Successore Finale",
    ).id == successor.id


def test_config_tracking_alias_conflict_stable_only_and_write_rejected(client, db):
    product = _product(db, "Prodotto Config Finale")
    archived = _product(db, "Prodotto Config Archivio", status="archived")
    _alias(db, archived, "Prodotto Config Finale")
    db.add(ProductConfig(product_id=product.id, display_name="Config Finale"))
    db.add(ProductTracking(product_id=product.id, enabled=True))
    set_product_identity_mode(db, "on")
    db.commit()

    configs = _stable_configs_local(db)
    assert f"product:{product.uuid}" in configs
    assert "Prodotto Config Finale" not in configs
    assert configs[f"product:{product.uuid}"]["name_key_unique"] is False
    tracking = _stable_tracking_local(db)
    assert f"product:{product.uuid}" in tracking
    assert "Prodotto Config Finale" not in tracking

    response = client.put("/api/product-config", json={
        "source_name": "Prodotto Config Finale",
        "product_uuid": product.uuid,
        "configured_name": "Nuova Config Finale",
    })
    assert response.status_code == 400


def test_cache_preview_offset_unlimited_rejected_and_multitoken(db):
    product_uuid = str(uuid.uuid4())
    canonical = "Prodotto Cache Finale"
    for index in range(3):
        _cache_row(
            db, f"MAIN-{index}", canonical, price=10 + index,
        )
        _cache_row(
            db, f"PREVIEW-{index}", f"SOLO ALIAS FINALE {index}",
            contract=_contract(product_uuid, canonical), price=20 + index,
        )
    set_product_identity_mode(db, "shadow")
    db.commit()

    page = cached_row_search(db, canonical, limit=1, offset=1)
    assert page["total"] == 3
    assert page["identity_preview_total"] == 3
    assert page["identity_preview_offset"] == 1
    assert page["identity_preview_returned"] == 1
    assert page["identity_preview_has_more"] is True
    assert page["identity_preview_next_offset"] == 2
    assert page["identity_preview_results"][0]["invoice_number"] == "PREVIEW-1"

    unlimited = cached_row_search(db, canonical, limit=None, offset=2)
    assert unlimited["count"] == 1
    assert unlimited["identity_preview_returned"] == 1
    assert unlimited["identity_preview_has_more"] is False
    assert unlimited["identity_preview_next_offset"] is None

    beyond = cached_row_search(db, canonical, limit=1, offset=9)
    assert beyond["offset_beyond_pool"] is True
    assert beyond["identity_preview_offset_beyond_pool"] is True
    assert beyond["has_more"] is False


def test_cache_rejected_candidate_only_and_multitoken_synonym(db):
    rejected_uuid = str(uuid.uuid4())
    _cache_row(
        db, "REJECTED-1", "DESCRIZIONE DIVERSA FINALE",
        contract=_contract(
            rejected_uuid, "Prodotto Rifiutato Finale", status="rejected",
        ),
        code="ZXQ123",
    )
    _cache_row(db, "FRAGOLA-1", "Marmellata fragola finale")
    _cache_row(db, "ALBICOCCA-1", "Marmellata albicocca finale")
    _cache_row(db, "BOMBOLONI-1", "Bomboloni classici finale")
    db.commit()

    for mode in ("off", "shadow", "on"):
        set_product_identity_mode(db, mode)
        db.commit()
        page = cached_row_search(db, "Prodotto Rifiutato Finale", limit=10)
        assert page["total"] == 0, mode
        assert page["identity_preview_total"] == 0, mode
    by_code = cached_row_search(db, "ZXQ123", limit=10)
    assert by_code["total"] == 1

    synonym = cached_row_search(db, "confettura fragola", limit=10)
    assert [item["invoice_number"] for item in synonym["items"]] == ["FRAGOLA-1"]
    partial = cached_row_search(db, "bomboloni crema", limit=10)
    assert partial["total"] == 0


def test_catalog_central_metadata_rpc_cap_exact_and_incoherent(client, db, monkeypatch):
    set_product_identity_mode(db, "on")
    db.commit()
    calls = []

    async def exact_central(term, limit):
        calls.append((term, limit))
        return {
            "enabled": True, "total": limit,
            "items": [
                {
                    "nome_canonico": f"Prodotto Catalogo Finale {index:04d}",
                    "product_uuid": str(uuid.uuid5(
                        uuid.NAMESPACE_URL, f"catalogo-finale-{index}",
                    )),
                    "purchases": 1,
                }
                for index in range(limit)
            ],
        }

    monkeypatch.setattr(api_router, "central_product_page", exact_central)
    meta = client.get("/api/products", params={
        "q": "Prodotto Catalogo Finale", "skip": 2500, "limit": 50, "meta": 1,
    }).json()
    assert calls and all(limit == 500 for _term, limit in calls)
    assert meta["fetch_limit_per_term"] == 500
    assert meta["central_rpc_limit"] == 500
    assert meta["fetch_truncated"] is False
    assert meta["central_total"] == 500
    assert meta["max_reachable"] == 500 * meta["fetch_terms"] + meta["alias_fetch_limit"]

    async def incoherent_central(term, limit):
        return {
            "enabled": True, "total": 1,
            "items": [
                {
                    "nome_canonico": f"Prodotto Incoerente Finale {index}",
                    "product_uuid": str(uuid.uuid5(
                        uuid.NAMESPACE_URL, f"incoerente-finale-{index}",
                    )),
                    "purchases": 1,
                }
                for index in range(3)
            ],
        }

    monkeypatch.setattr(api_router, "central_product_page", incoherent_central)
    meta = client.get("/api/products", params={
        "q": "Prodotto Incoerente Finale", "skip": 0, "limit": 2, "meta": 1,
    }).json()
    assert meta["central_total"] is None
    assert meta["central_total_basis"] == "term_total_incoherent_not_merged_pool"
    assert meta["fetch_truncated"] is True
    assert all(term["total_incoherent"] for term in meta["central_terms"])


def test_catalog_secondary_canonical_other_active_ambiguous(db):
    product_a = _product(db, "Prodotto Secondario Alfa")
    product_b = _product(db, "Prodotto Secondario Beta")
    set_product_identity_mode(db, "on")
    db.commit()
    item = {
        "nome_canonico": product_a.nome_canonico,
        "canonical_names": [product_a.nome_canonico, product_b.nome_canonico],
        "product_uuid": product_a.uuid,
        "purchases": 5,
    }
    assert _batch_local_products(db, [dict(item)])[0] is None
    with_other = [dict(item), {
        "nome_canonico": product_b.nome_canonico,
        "canonical_names": [product_b.nome_canonico],
        "product_uuid": product_b.uuid,
        "purchases": 1,
    }]
    resolved = _batch_local_products(db, with_other)
    assert resolved[0] is None
    assert with_other[0]["secondary_name_ambiguous"] is True
    assert with_other[0]["identity_ambiguous"] is True


def test_diagnostics_empty_canonical_and_alias_predecessor(db):
    supplier = _supplier(db)
    empty = _product(db, "   ")
    _row(db, supplier, "RIGA CANONICO VUOTO", product=empty)
    successor = _product(db, "Prodotto Diagnostica Successore")
    predecessor = _product(
        db, "Prodotto Diagnostica Predecessore", status="merged",
        merged_into_id=successor.id,
    )
    _alias(db, predecessor, "Alias Diagnostica Finale")
    _alias(db, successor, "Alias Diagnostica Finale")
    set_product_identity_mode(db, "on")
    db.commit()

    coverage = identity_coverage_diagnostics(db)
    assert coverage["products"]["empty_canonical_name"] >= 1
    assert coverage["products"]["empty_canonical_name_active_confirmed"] >= 1
    assert coverage["would_include_rows"] == 0
    diagnostics = identity_diagnostics(db)
    assert diagnostics["products"]["empty_canonical_name"] >= 1


def _local_identity(product_uuid, *, mode="shadow", state="confirmed", **extra):
    identity = {
        "mode": mode, "state": state, "match_status": state, "band": state,
        "identity_state": "confirmed", "product_status": "active",
        "reliable": mode == "on" and state in {"confirmed", "auto_high"},
        "applied": mode == "on" and state in {"confirmed", "auto_high"},
        "would_be_reliable": state in {"confirmed", "auto_high"},
        "would_include_in_on": state in {"confirmed", "auto_high"},
        "product_uuid": product_uuid,
        "canonical_name": "Prodotto Ask Finale",
        "exclusion_reason": None if state in {"confirmed", "auto_high"} else f"identity_{state}",
    }
    identity.update(extra)
    return identity


def test_ask_price_zero_selector_shadow_dominant_and_consumer_unknown():
    assert _row_price({"normalized_price": 0, "unit_price": 12}) == 12
    assert _row_price({"normalized_price": -1, "price": 9}) == 9

    product_uuid = str(uuid.uuid4())
    rows = []
    for index, unit in enumerate(("pz", "pz", "kg")):
        rows.append(mark_local_authoritative({
            "supplier": "Fornitore Ask Finale", "invoice": f"ASK-{index}",
            "description": "Alias Ask Finale", "date": "2026-01-01",
            "unit": unit, "unit_price": 10, "row_total": 10,
            "source": "local", "preview_only": True,
            "identity": _local_identity(product_uuid),
        }))
    report = _report_from_rows(rows, "prodotto ask finale", identity_mode="shadow")
    assert [(m["product_uuid"], m["unit"]) for m in report["identity_matches"]] == [
        (product_uuid, "pz"),
    ]
    assert report["identity"]["preview_comparison_unit"] == "pz"
    assert report["identity"]["included_rows"] == 2

    merged = _merge_selector_reports(report, report, identity_mode="shadow")
    assert [(m["product_uuid"], m["unit"]) for m in merged["identity_matches"]] == [
        (product_uuid, "pz"),
    ]
    unknown = _merge_selector_reports(report, report, identity_mode=None)
    assert unknown["identity_matches"] == []
    assert unknown["identity"]["consumer_mode_unknown"] is True

    slim = _slim_identity(rows[0])
    assert slim["mode"] == "unknown"
    assert slim["reliable"] is False
    assert slim["would_include_in_on"] is False
    assert slim["candidate_product_uuid"] is None


def test_ask_slim_suggested_qualified_and_extra_incoherent():
    product_uuid = str(uuid.uuid4())
    suggested_identity = _local_identity(
        product_uuid, mode="on", state="suggested", band="suggested",
        reliable=False, applied=False, would_be_reliable=False,
        would_include_in_on=False,
        candidate_product_uuid=product_uuid,
        canonical_name=None, candidate_canonical_name="Candidato Ask Finale",
        exclusion_reason="identity_suggested",
    )
    suggested_identity["product_uuid"] = None
    suggested = mark_local_authoritative({"identity": suggested_identity})
    slim = _slim_identity(suggested, identity_mode="on")
    assert slim["candidate_product_uuid"] == product_uuid
    assert slim["candidate_canonical_name"] == "Candidato Ask Finale"
    assert slim["would_be_reliable"] is False
    assert slim["would_include_in_on"] is False

    for extra in (
        {"reliable": True}, {"applied": True},
        {"would_include_in_on": True}, {"would_be_reliable": True},
    ):
        row = mark_local_authoritative({"identity": {
            **suggested["identity"], **extra,
        }})
        incoherent = _slim_identity(row, identity_mode="on")
        assert incoherent["candidate_product_uuid"] is None, extra
        assert incoherent["would_be_reliable"] is False, extra

    declared = {"identity": {
        "state": "suggested", "match_status": "suggested", "band": "suggested",
        "identity_state": "confirmed", "product_status": "active",
        "reliable": False, "applied": False, "would_be_reliable": False,
        "would_include_in_on": False,
        "exclusion_reason": "identity_suggested",
        "candidate_product_uuid": product_uuid,
        "candidate_canonical_name": "Candidato Ask Finale",
    }}
    slim = _slim_identity(declared, identity_mode="on")
    assert slim["candidate_product_uuid"] == product_uuid
    assert slim["candidate_canonical_name"] == "Candidato Ask Finale"


def test_ask_selector_extra_incoherent_rejected():
    product_uuid = str(uuid.uuid4())
    match = {
        "canonical_name": "Prodotto Ask Finale",
        "product_uuid": product_uuid,
        "purchases": 2, "observations": 2, "avg_price": 10,
        "unit": "pz", "units": ["pz"],
        "total_spend_eur": 20, "absolute_spend_eur": 20,
        "label": "identity_preview", "exclusion_reason": None,
        "identity": {
            "state": "confirmed", "match_status": "confirmed",
            "band": "confirmed", "identity_state": "confirmed",
            "product_status": "active", "reliable": False,
            "would_be_reliable": True, "would_include_in_on": True,
            "candidate_product_uuid": product_uuid,
            "candidate_canonical_name": "Prodotto Ask Finale",
            "exclusion_reason": None,
        },
    }
    assert len(_slim_selector_matches({"identity_matches": [match]})) == 1
    for extra in (
        {"observations": 3},
        {"absolute_spend_eur": 10},
        {"label": "identity_multiple_candidates"},
        {"identity": {**match["identity"], "band": "suggested"}},
        {"identity": {**match["identity"], "reliable": "true"}},
        {"identity": {**match["identity"], "candidate_canonical_name": "Altro"}},
    ):
        assert _slim_selector_matches({
            "identity_matches": [{**match, **extra}],
        }) == [], extra


def _fake_central(monkeypatch, responder):
    calls = []

    class FakeResponse:
        is_success = True
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None, headers=None):
            calls.append((url, dict(json or {})))
            return FakeResponse(responder(url, json or {}))

    monkeypatch.setattr("app.central_service.configured", lambda: True)
    monkeypatch.setattr("app.central_service.settings.supabase_url", "https://example.test")
    monkeypatch.setattr("app.central_service.settings.supabase_publishable_key", "key")
    monkeypatch.setattr("app.central_service.settings.central_username", "u")
    monkeypatch.setattr("app.central_service.settings.central_pin", "000000")
    monkeypatch.setattr("app.central_service.settings.central_function", "eye")
    monkeypatch.setattr("app.central_service.httpx.AsyncClient", FakeClient)
    return calls


def _online_item(number, description, contract=None):
    item = {
        "id": number, "source_hash": number, "invoice_number": number,
        "invoice_date": "2026-02-01", "supplier_name": "Fornitore Gateway Finale SRL",
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "unit_price": 10, "line_total": 10,
        "normalized_price": 10, "normalized_unit": "pz",
    }
    if contract is not None:
        item["product_identity"] = contract
    return item


def test_gateway_over_cap_total_incoherent_producer_mixed_partial(db, monkeypatch):
    product_uuid = str(uuid.uuid4())
    canonical = "Prodotto Gateway Finale"
    items = []
    for index in range(501):
        mode = "shadow" if index % 2 else "on"
        items.append(_online_item(
            f"GW-{index}", f"{canonical} {index}",
            contract=_contract(
                product_uuid, canonical, mode=mode, reliable=mode == "on",
            ),
        ))

    def responder(url, payload):
        if "gateway" in str(payload.get("query") or "").lower():
            return {"items": items, "total": 2}
        return {"items": [], "total": 0}

    _fake_central(monkeypatch, responder)
    set_product_identity_mode(db, "shadow")
    db.commit()
    result = asyncio.run(central_invoice_search(canonical, limit=10))
    assert result["count"] == 10
    assert result["total"] == 500
    assert result["fetched_over_cap"] is True
    assert result["fetched_total_incoherent"] is True
    assert result["fetched_truncated"] is True
    assert result["producer_modes_mixed"] is True
    assert result["ordering_scope"] == "fetched_deduped_before_limit"

    partial_items = [
        _online_item("PART-1", "Marmellata albicocca finale"),
        _online_item("FULL-1", "Marmellata fragola finale"),
    ]

    def partial_responder(url, payload):
        if payload.get("query") == "marmellata fragola":
            return {"items": partial_items, "total": 2}
        return {"items": [], "total": 0}

    _fake_central(monkeypatch, partial_responder)
    result = asyncio.run(central_invoice_search("marmellata fragola", limit=10))
    assert [item["invoice_number"] for item in result["items"]] == ["FULL-1"]


def test_central_product_page_rpc_cap_metadata(monkeypatch):
    def responder(url, payload):
        assert payload["p_limit"] == 500
        return {
            "total": 2,
            "items": [{"nome_canonico": f"Prodotto RPC Finale {index}"} for index in range(501)],
        }

    _fake_central(monkeypatch, responder)
    page = asyncio.run(central_product_page("Prodotto RPC Finale", limit=2000))
    assert page["fetch_limit"] == 500
    assert page["fetch_limit_requested"] == 2000
    assert page["rpc_limit"] == 500
    assert len(page["items"]) == 500
    assert page["fetched_over_cap"] is True
    assert page["total"] is None
    assert page["total_incoherent"] is True
    assert page["fetch_truncated"] is True


def test_history_report_limit_offset_metadata(db):
    supplier = _supplier(db)
    product = _product(db, "Prodotto Storico Finale")
    for index in range(5):
        _row(
            db, supplier, "Prodotto Storico Finale", product=product,
            total=f"{10 + index}.00", invoice_date=date(2026, 1, index + 1),
        )
    set_product_identity_mode(db, "on")
    db.commit()

    report = historical_product_report(
        db, "Prodotto Storico Finale", limit=2, offset=2,
    )
    sources = report["sources"]
    assert sources["local_total"] == 5
    assert sources["local_returned"] == 2
    assert sources["local_offset"] == 2
    assert sources["local_has_more"] is True
    assert sources["local_next_offset"] == 4
    assert sources["local_truncated"] is True

    beyond = historical_product_report(
        db, "Prodotto Storico Finale", limit=2, offset=9,
    )
    assert beyond["sources"]["local_total"] == 5
    assert beyond["sources"]["local_returned"] == 0
    assert beyond["sources"]["local_offset_beyond_total"] is True
    assert beyond["sources"]["local_has_more"] is False
