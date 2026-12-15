"""PR #152 area A: Ask/centrale/ricerca/dedupe. Solo dati inventati."""
import asyncio
import json
import uuid
from datetime import date
from decimal import Decimal

from app.agent_orchestrator import (
    _merge_ask_reports,
    _merge_selector_reports,
    _product_context,
    _report_from_rows,
    _slim_selector_matches,
)
from app.central_cache import cached_row_search
from app.central_service import central_invoice_search
from app.models import CentralInvoiceCache, Invoice, InvoiceRow, Product, ProductAlias, Supplier
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    central_identity_badge,
    occurrence_key,
    supplier_breakdown_normalized,
    supplier_occurrence_key,
    validate_central_identity_contract,
)
from app.report_service import report_from_entries

CANONICAL = "Prodotto Area A Inventato"


def _contract(product_uuid, *, mode="shadow", reliable=False,
              status="confirmed", band=None, canonical=CANONICAL):
    return {
        "contract_version": "product-identity-v1",
        "mode": mode,
        "reliable": reliable,
        "would_be_reliable": not reliable,
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": None if reliable else product_uuid,
        "canonical_name": canonical if reliable else None,
        "candidate_canonical_name": None if reliable else canonical,
        "identity_state": "confirmed",
        "product_status": "active",
        "match_status": status,
        "match_band": band or status,
        "supplier_id_local": 7,
    }


def _cache_invoice(db, hash_, supplier, number, invoice_date, contract=None,
                   description=CANONICAL, price=10):
    row = {
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "unit_price": price, "line_total": price,
        "normalized_price": price, "normalized_unit": "pz",
        "analysis_status": "product",
    }
    if contract is not None:
        row["product_identity"] = contract
    payload = {
        "invoice_number": number,
        "invoice_date": invoice_date.isoformat(),
        "supplier_name": supplier, "total": price, "rows": [row],
    }
    db.add(CentralInvoiceCache(
        source_hash=hash_, invoice_number=number, invoice_date=invoice_date,
        supplier_name=supplier, total=Decimal(str(price)),
        search_text=f"{number} {supplier} {description}",
        payload_json=json.dumps(payload),
    ))


def test_shadow_contract_validator_badge_matrix():
    product_uuid = str(uuid.uuid4())
    shadow_contract = _contract(product_uuid, mode="shadow")
    validated = validate_central_identity_contract(shadow_contract)
    assert validated["reliable"] is False
    assert validated["would_be_reliable"] is True
    assert validated["would_include_in_on"] is True
    assert validated["exclusion_reason"] is None
    assert validated["product_uuid"] is None
    assert validated["candidate_product_uuid"] == product_uuid

    # Consumatore shadow: preview dichiarata, mai economica.
    badge = central_identity_badge(shadow_contract, consumer_mode="shadow")
    assert badge["mode"] == "shadow"
    assert badge["producer_mode"] == "shadow"
    assert badge["reliable"] is False
    assert badge["applied"] is False
    assert badge["would_include_in_on"] is True
    assert badge["exclusion_reason"] is None
    assert badge["product_uuid"] is None
    assert badge["candidate_product_uuid"] == product_uuid
    assert badge["canonical_name"] == CANONICAL

    # Consumatore on, produttore shadow: mai economico.
    badge_on = central_identity_badge(shadow_contract, consumer_mode="on")
    assert badge_on["reliable"] is False
    assert badge_on["would_include_in_on"] is False
    assert badge_on["exclusion_reason"] == "central_identity_unverified"
    assert badge_on["product_uuid"] is None

    # Contratto on consumato in shadow: preview coerente.
    on_contract = _contract(product_uuid, mode="on", reliable=True)
    badge_preview = central_identity_badge(on_contract, consumer_mode="shadow")
    assert badge_preview["mode"] == "shadow"
    assert badge_preview["producer_mode"] == "on"
    assert badge_preview["reliable"] is False
    assert badge_preview["applied"] is False
    assert badge_preview["would_include_in_on"] is True
    assert badge_preview["exclusion_reason"] is None
    assert badge_preview["product_uuid"] is None
    assert badge_preview["candidate_product_uuid"] == product_uuid
    assert badge_preview["candidate_canonical_name"] == CANONICAL

    # Suggested/auto_high: would-be dichiarato, mai would-include.
    suggested = _contract(
        product_uuid, mode="shadow", status="suggested", band="auto_high"
    )
    for mode in ("shadow", "on"):
        badge_suggested = central_identity_badge(suggested, consumer_mode=mode)
        assert badge_suggested["would_be_reliable"] is True
        assert badge_suggested["would_include_in_on"] is False
        assert badge_suggested["exclusion_reason"] == "identity_suggested"

    assert central_identity_badge(shadow_contract, consumer_mode="off") is None
    # Shape sporca sui flag would/applied: contratto non verificato.
    for extra in ({"would_include_in_on": "true"}, {"applied": 1}):
        dirty = {**shadow_contract, **extra}
        assert validate_central_identity_contract(dirty)["would_include_in_on"] is False


def _seed_cache_search(db):
    product_uuid = str(uuid.uuid4())
    _cache_invoice(
        db, "area-a-unknown", "Alfa Inventata S.R.L.", "U1", date(2026, 3, 1)
    )
    _cache_invoice(
        db, "area-a-reliable-1", "Beta Inventata S.R.L.", "R1",
        date(2026, 1, 1), contract=_contract(product_uuid, mode="on", reliable=True),
    )
    _cache_invoice(
        db, "area-a-reliable-2", "Beta Inventata SRL", "R2",
        date(2026, 2, 1), contract=_contract(product_uuid, mode="shadow"),
    )
    db.commit()
    return product_uuid


def test_cache_search_ordering_counts_before_limit(db):
    product_uuid = _seed_cache_search(db)

    set_product_identity_mode(db, "off")
    db.commit()
    page = cached_row_search(db, CANONICAL, limit=1)
    assert page["total"] == 3
    assert page["items"][0]["supplier_name"] == "Alfa Inventata S.R.L."
    assert "identity" not in page["items"][0]
    assert page["identity"]["ordering"] == "legacy_supplier_diversified"
    assert page["supplier_count_reliable"] == 0
    assert page["supplier_count_would_include"] == 0
    assert page["supplier_count"] == 2  # Beta S.R.L./SRL un solo fornitore

    set_product_identity_mode(db, "shadow")
    db.commit()
    page = cached_row_search(db, CANONICAL, limit=1)
    # Ordine legacy dichiarato: il tier preview non precede il legacy.
    assert page["items"][0]["supplier_name"] == "Alfa Inventata S.R.L."
    assert page["identity"]["ordering"] == "legacy_supplier_diversified"
    assert page["supplier_count_reliable"] == 0
    assert page["supplier_count_would_include"] == 1
    assert page["suppliers_would_include"] == [
        {"supplier": "Beta Inventata SRL", "rows": 2}
    ]
    full = cached_row_search(db, CANONICAL, limit=10)
    badges = {
        item["invoice_number"]: item["identity"] for item in full["items"]
        if item.get("identity")
    }
    assert badges["R1"]["would_include_in_on"] is True
    assert badges["R1"]["reliable"] is False
    assert badges["R1"]["product_uuid"] is None
    assert badges["R1"]["candidate_product_uuid"] == product_uuid
    assert badges["R2"]["would_include_in_on"] is True
    assert badges["R2"]["exclusion_reason"] is None

    set_product_identity_mode(db, "on")
    db.commit()
    page = cached_row_search(db, CANONICAL, limit=1)
    # Tier affidabili prima del limit; conteggi su tutto il match set.
    # R2 è contratto shadow: in on non è economico, R1 sì.
    assert page["items"][0]["invoice_number"] == "R1"
    assert page["items"][0]["identity"]["reliable"] is True
    assert page["identity"]["ordering"] == "reliable_first_then_supplier_diversified"
    assert page["supplier_count_reliable"] == 1
    assert page["supplier_count_would_include"] == 1
    full = cached_row_search(db, CANONICAL, limit=10)
    badge_r2 = next(
        item["identity"] for item in full["items"]
        if item["invoice_number"] == "R2"
    )
    assert badge_r2["reliable"] is False
    assert badge_r2["would_include_in_on"] is False
    assert badge_r2["exclusion_reason"] == "central_identity_unverified"


def test_router_central_cache_propagates_identity_counts(db, client):
    _seed_cache_search(db)
    set_product_identity_mode(db, "shadow")
    db.commit()
    response = client.get(
        "/api/eye/central/invoices", params={"q": CANONICAL, "limit": 1}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "sqlite-cache"
    assert data["identity"]["mode"] == "shadow"
    assert data["identity"]["ordering"] == "legacy_supplier_diversified"
    assert data["supplier_count_reliable"] == 0
    assert data["supplier_count_would_include"] == 1
    assert data["suppliers_would_include"][0]["rows"] == 2
    assert data["total"] == 3
    assert data["count"] == 1


def _online_items(product_uuid, *, producer_mode):
    reliable = producer_mode == "on"
    return [
        {
            "id": "u1", "invoice_number": "U1", "invoice_date": "2026-03-01",
            "supplier_name": "Alfa Online S.R.L.",
            "original_description": CANONICAL, "quantity": 1,
            "unit_price": 30, "line_total": 30,
        },
        {
            "id": "u2", "invoice_number": "U2", "invoice_date": "2026-03-02",
            "supplier_name": "Gamma Online SPA",
            "original_description": CANONICAL, "quantity": 1,
            "unit_price": 20, "line_total": 20,
        },
        {
            "id": "r1", "invoice_number": "R1", "invoice_date": "2026-01-01",
            "supplier_name": "Beta Online S.R.L.",
            "original_description": CANONICAL, "quantity": 1,
            "unit_price": 10, "line_total": 10,
            "product_identity": _contract(
                product_uuid, mode=producer_mode, reliable=reliable
            ),
        },
        {
            "id": "r2", "invoice_number": "R2", "invoice_date": "2026-01-02",
            "supplier_name": "Beta Online SRL",
            "original_description": CANONICAL, "quantity": 1,
            "unit_price": 11, "line_total": 11,
            "product_identity": _contract(
                product_uuid, mode=producer_mode, reliable=reliable
            ),
        },
    ]


def _fake_central_http(monkeypatch, items, calls):
    class FakeResponse:
        is_success = True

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
            calls.append(dict(json or {}))
            if "inventat" in (json or {}).get("query", "").lower():
                limit = int((json or {}).get("limit") or 50)
                return FakeResponse({"items": items[:limit]})
            return FakeResponse({"items": []})

    monkeypatch.setattr("app.central_service.configured", lambda: True)
    monkeypatch.setattr("app.central_service.settings.supabase_url", "https://example.test")
    monkeypatch.setattr("app.central_service.settings.supabase_publishable_key", "key")
    monkeypatch.setattr("app.central_service.settings.central_username", "u")
    monkeypatch.setattr("app.central_service.settings.central_pin", "000000")
    monkeypatch.setattr("app.central_service.settings.central_function", "eye")
    monkeypatch.setattr("app.central_service.httpx.AsyncClient", FakeClient)


def test_online_central_search_tier_counts_before_limit(db, monkeypatch):
    product_uuid = str(uuid.uuid4())

    set_product_identity_mode(db, "on")
    db.commit()
    calls = []
    _fake_central_http(monkeypatch, _online_items(product_uuid, producer_mode="on"), calls)
    result = asyncio.run(central_invoice_search(CANONICAL, limit=2))
    # Fetch ampio prima di tier/limit: affidabili oltre il limit grezzo
    # entrano in pagina e nei conteggi.
    assert calls and all(call["limit"] == 500 for call in calls)
    assert [item["invoice_number"] for item in result["items"]] == ["R1", "R2"]
    assert all(item["identity"]["reliable"] for item in result["items"])
    assert result["total"] == 4
    assert result["count"] == 2
    assert result["supplier_count"] == 3
    assert result["supplier_count_reliable"] == 1
    assert result["suppliers_reliable"][0]["rows"] == 2
    assert result["supplier_count_would_include"] == 1
    assert result["identity"]["ordering"] == "reliable_first_then_supplier_diversified"
    assert result["identity"]["counts_basis"] == "fetched_deduped_before_limit"

    set_product_identity_mode(db, "shadow")
    db.commit()
    calls = []
    _fake_central_http(
        monkeypatch, _online_items(product_uuid, producer_mode="shadow"), calls
    )
    result = asyncio.run(central_invoice_search(CANONICAL, limit=2))
    assert calls and all(call["limit"] == 500 for call in calls)
    # Ordine legacy diversificato, preview solo dichiarata.
    assert [item["invoice_number"] for item in result["items"]] == ["U1", "U2"]
    assert result["identity"]["ordering"] == "legacy_supplier_diversified"
    assert result["supplier_count_reliable"] == 0
    assert result["supplier_count_would_include"] == 1
    assert result["suppliers_would_include"][0]["rows"] == 2

    set_product_identity_mode(db, "off")
    db.commit()
    calls = []
    _fake_central_http(monkeypatch, _online_items(product_uuid, producer_mode="on"), calls)
    result = asyncio.run(central_invoice_search(CANONICAL, limit=2))
    assert calls and all(call["limit"] == 2 for call in calls)
    assert [item["invoice_number"] for item in result["items"]] == ["U1", "U2"]
    assert all("identity" not in item for item in result["items"])
    assert result["supplier_count_reliable"] == 0
    assert result["identity"]["mode"] == "off"


def test_router_central_online_propagates_identity_counts(db, client, monkeypatch):
    product_uuid = str(uuid.uuid4())
    set_product_identity_mode(db, "shadow")
    db.commit()

    async def fake_central(query, limit=50, offset=0):
        return {
            "enabled": True,
            "items": _online_items(product_uuid, producer_mode="shadow"),
            "count": 4,
        }

    monkeypatch.setattr("app.routers.eye.central_invoice_search", fake_central)
    monkeypatch.setattr("app.routers.eye.central_configured", lambda: True)
    monkeypatch.setattr("app.routers.eye.refresh_central_cache", lambda: None)
    response = client.get(
        "/api/eye/central/invoices", params={"q": CANONICAL, "limit": 50}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "supabase"
    assert data["identity"]["mode"] == "shadow"
    assert data["supplier_count_reliable"] == 0
    assert data["supplier_count_would_include"] == 1
    reliable_preview = [
        item for item in data["items"]
        if (item.get("identity") or {}).get("would_include_in_on")
    ]
    assert len(reliable_preview) == 2
    assert all(item["identity"]["reliable"] is False for item in reliable_preview)


def test_ask_shadow_central_preview_merge_kg_legacy_pz_preview():
    product_uuid = str(uuid.uuid4())
    legacy_rows = [{
        "supplier": "Legacy Inventata Srl", "invoice": "L1",
        "description": CANONICAL, "date": "2026-01-01", "unit": "kg",
        "unit_price": 100, "row_total": 100, "source": "local",
    }]
    central_rows = [{
        "supplier": "Centrale Inventata Spa", "invoice": "C1",
        "description": "ALIAS SOLO CENTRALE", "date": "2026-01-02",
        "unit": "pz", "unit_price": 10, "row_total": 10,
        "source": "supabase", "preview_only": True,
        "product_identity": _contract(product_uuid, mode="shadow"),
    }]
    local_report = _report_from_rows(legacy_rows, CANONICAL, identity_mode="shadow")
    central_report = _report_from_rows(central_rows, CANONICAL, identity_mode="shadow")
    assert central_report["summary"] is None
    assert central_report["identity"]["included_rows"] == 1

    merged = _merge_ask_reports(local_report, central_report, identity_mode="shadow")
    assert merged["summary"]["unit"] == "kg"
    assert merged["summary"]["average_price"] == 100.0
    assert merged["identity"]["included_rows"] == 1
    assert merged["identity"]["included_absolute_spend_eur"] == 10.0
    assert merged["identity"]["preview_product_uuids"] == [product_uuid]
    assert merged["identity"]["preview_comparison_unit"] == "pz"
    assert len(merged["identity_matches"]) == 1
    match = merged["identity_matches"][0]
    assert match["unit"] == "pz"
    assert match["avg_price"] == 10.0
    assert match["label"] == "identity_preview"

    # Stesso esito se le righe unite hanno già summary legacy + preview.
    both_report = _report_from_rows(
        legacy_rows + central_rows, CANONICAL, identity_mode="shadow"
    )
    merged_both = _merge_ask_reports(local_report, both_report, identity_mode="shadow")
    assert merged_both["summary"]["average_price"] == 100.0
    assert merged_both["summary"]["unit"] == "kg"
    assert merged_both["identity"]["included_rows"] == 1
    assert merged_both["identity_matches"][0]["avg_price"] == 10.0

    # Selettore da solo: included_rows preview, summary legacy conservato.
    selector = _merge_selector_reports(
        local_report, central_report, identity_mode="shadow"
    )
    assert selector["summary"]["average_price"] == 100.0
    assert selector["identity"]["included_rows"] == 1
    assert selector["identity"]["product_uuid"] == product_uuid


def test_ask_context_shadow_central_alias_only(db, monkeypatch):
    supplier = Supplier(ragione_sociale="Legacy Ask Inventata Srl")
    db.add(supplier)
    db.flush()
    product = Product(
        nome_canonico=CANONICAL, nome_normalizzato=normalize_text(CANONICAL),
        status="active", identity_state="confirmed", source="manual",
    )
    db.add(product)
    db.flush()
    db.add(ProductAlias(
        product_id=product.id, supplier_id=supplier.id,
        descrizione="ALIAS SOLO CENTRALE",
        normalized=normalize_text("ALIAS SOLO CENTRALE"),
        scope="supplier", status="confirmed", confirmed=True,
        method="human", score=Decimal("1"),
    ))
    invoice = Invoice(
        supplier_id=supplier.id, numero="ASK-L1", data=date(2026, 1, 1),
        imponibile=Decimal("100"), iva=Decimal("0"), totale=Decimal("100"),
    )
    db.add(invoice)
    db.flush()
    db.add(InvoiceRow(
        invoice_id=invoice.id, descrizione_originale=CANONICAL,
        descrizione_normalizzata=normalize_text(CANONICAL),
        quantita=Decimal("1"), unita_originale="kg", unita_normalizzata="kg",
        prezzo_unitario=Decimal("100"), prezzo_normalizzato=Decimal("100"),
        totale_riga=Decimal("100"), confidence=Decimal("1"),
    ))
    set_product_identity_mode(db, "shadow")
    db.commit()

    async def fake_central(query, limit=50):
        return {"enabled": True, "items": [{
            "id": "c1", "source_hash": "c1", "invoice_number": "C1",
            "invoice_date": "2026-01-02",
            "supplier_name": "Centrale Ask Inventata Spa",
            "original_description": "ALIAS SOLO CENTRALE",
            "normalized_description": "alias solo centrale",
            "quantity": 1, "unit_price": 10, "line_total": 10,
            "normalized_price": 10, "normalized_unit": "pz",
            "product_identity": _contract(product.uuid, mode="shadow"),
        }], "count": 1}

    monkeypatch.setattr("app.agent_orchestrator.central_configured", lambda: True)
    monkeypatch.setattr("app.agent_orchestrator.central_invoice_search", fake_central)
    context = asyncio.run(_product_context(f"prezzo {CANONICAL}", "developer"))
    report = context["historical_product"]
    assert report["summary"]["unit"] == "kg"
    assert report["summary"]["average_price"] == 100.0
    assert report["identity"]["included_rows"] == 1
    assert len(report["identity_matches"]) == 1
    assert report["identity_matches"][0]["unit"] == "pz"
    assert report["identity_matches"][0]["avg_price"] == 10.0
    assert context["identity_totals"]["would_include_rows"] == 1


def test_occurrence_dedupe_supplier_legal_forms():
    forms = [
        "Fornitore Inventato S.R.L.", "Fornitore Inventato SRL",
        "Fornitore Inventato S.p.A.", "Fornitore Inventato SPA",
        "Fornitore Inventato S.a.s.", "Fornitore Inventato SAS",
        "Fornitore Inventato S.n.c.", "Fornitore Inventato SNC",
        "Fornitore Inventato S.r.l.s.", "Fornitore Inventato SRLS",
        "Fornitore Inventato S.a.p.a.", "Fornitore Inventato S.c.a.r.l.",
        "Fornitore Inventato Srl Unipersonale",
    ]
    keys = {
        occurrence_key({
            "supplier": name, "invoice": "F1", "date": "2026-01-01",
            "description": CANONICAL, "spend_eur": 10,
        })
        for name in forms
    }
    assert len(keys) == 1
    assert supplier_occurrence_key("Fornitore Inventato S.R.L.") == "fornitore inventato"
    # Nome diverso resta diverso; lettere singole non sono forma legale.
    assert supplier_occurrence_key("A B Inventato") == "a b inventato"
    assert supplier_occurrence_key("Altro Inventato SRL") != "fornitore inventato"

    def row(supplier, source):
        return {
            "supplier": supplier, "invoice": "F1", "description": CANONICAL,
            "date": "2026-01-01", "unit": "pz", "unit_price": 10,
            "row_total": 10, "source": source,
        }

    # Due linee identiche distinte locali + copie cache/centrale con
    # forma legale diversa: restano due, spesa e fornitori non raddoppiano.
    report = _report_from_rows([
        row("Fornitore Inventato S.R.L.", "local"),
        row("Fornitore Inventato S.R.L.", "local"),
        row("Fornitore Inventato SRL", "sqlite-cache"),
        row("Fornitore Inventato S.p.A.", "supabase"),
    ], CANONICAL, identity_mode="off")
    assert len(report["suppliers"]) == 1
    assert report["suppliers"][0]["observations"] == 2
    assert report["suppliers"][0]["total_spend_eur"] == 20.0
    breakdown = supplier_breakdown_normalized([
        {"supplier": "Fornitore Inventato S.R.L."},
        {"supplier": "Fornitore Inventato SPA"},
        {"supplier": "Altro Inventato SRL"},
    ])
    assert breakdown[0]["rows"] == 2
    assert len(breakdown) == 2


def test_slim_selector_strict_gate_and_report_preview_only():
    product_uuid = str(uuid.uuid4())
    valid = {
        "canonical_name": CANONICAL, "product_uuid": product_uuid,
        "purchases": 1, "observations": 1, "avg_price": 10.0,
        "unit": "pz", "units": ["pz"], "total_spend_eur": 10.0,
        "absolute_spend_eur": 10.0, "label": "identity_preview",
        "identity": {"state": "confirmed", "identity_state": "confirmed",
                     "product_status": "active", "product_uuid": product_uuid,
                     "reliable": True, "would_be_reliable": True,
                     "would_include_in_on": True},
    }
    bogus = [
        {**valid, "canonical_name": "  "},
        {**valid, "canonical_name": 123},
        {**valid, "product_uuid": "bogus"},
        {**valid, "product_uuid": product_uuid.upper()},
        {**valid, "avg_price": 0},
        {**valid, "avg_price": -5},
        {**valid, "avg_price": "10"},
        {**valid, "unit": ""},
        {**valid, "unit": None, "units": []},
        {**valid, "units": ["pz", "kg"]},
        {**valid, "total_spend_eur": None},
        {**valid, "purchases": True},
    ]
    slim = _slim_selector_matches({"identity_matches": [valid, *bogus]})
    assert len(slim) == 1
    assert slim[0]["product_uuid"] == product_uuid
    assert slim[0]["unit_label"] == "pz"

    report = report_from_entries("query inventata", [
        {"supplier": "Preview Inventata", "price": 10, "preview_only": True},
        {"supplier": "Preview Inventata", "_preview_only": True},
        {
            "supplier": "Legacy Inventata", "unit": "kg", "price": 100,
            "date": "2026-01-01", "description": CANONICAL, "spend_eur": 100,
        },
        {"supplier": "Senza Unita Inventata", "price": 50,
         "date": "2026-01-02", "description": CANONICAL, "spend_eur": 50},
    ], product=CANONICAL, note="nota inventata")
    assert report["summary"]["unit"] == "kg"
    assert report["summary"]["average_price"] == 100.0
    assert report_from_entries("query inventata", [
        {"supplier": "Preview Inventata", "price": 10, "preview_only": True},
    ], product=CANONICAL, note="nota inventata") is None
