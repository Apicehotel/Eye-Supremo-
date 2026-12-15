"""PR #152 riverifica3 area A. Solo dati inventati."""
import asyncio
import json
import uuid
from datetime import date
from decimal import Decimal

from app import central_service
from app.agent_orchestrator import _slim_excluded_points, _slim_identity, _slim_selector_matches
from app.central_cache import cached_row_search, cached_search
from app.central_service import central_invoice_search, central_product_page
from app.data_quality import _csv_value
from app.models import (
    AppSetting, CentralInvoiceCache, Invoice, InvoiceRow, InvoiceRowMatch,
    Product, ProductAlias, ProductConfig, ProductTracking, Supplier,
)
from app.db_migrations import normalize_supplier_code
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    central_identity_contract, config_for_product_or_row,
    identity_coverage_diagnostics, identity_search_candidates_with_meta,
    product_identity_payloads, reliability_summary, sanitize_canonical_names,
    stable_product_configs, stable_product_tracking, supplier_occurrence_key,
)
from app.report_service import historical_product_report
from app.routers import api as api_router
from app.routers.reports_eye import _central_entries_for_mode, _normalization_config
from app.search_index import invoice_search_page

_counter = 0


def _product(db, name, **kwargs):
    item = Product(
        nome_canonico=name, nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source="manual", **kwargs,
    )
    db.add(item); db.flush(); return item


def _alias(db, product, description, *, status="confirmed", scope="global", supplier_id=None, code=None):
    item = ProductAlias(
        product_id=product.id, supplier_id=supplier_id, descrizione=description,
        normalized=normalize_text(description), scope=scope, status=status,
        confirmed=status == "confirmed", method="human",
        score=Decimal("1"), supplier_code=code,
        supplier_code_normalized=normalize_supplier_code(code) if code else None,
    )
    db.add(item); db.flush(); return item


def _supplier(db, name="Fornitore Riverifica3 SRL"):
    item = Supplier(ragione_sociale=name); db.add(item); db.flush(); return item


def _row(db, supplier, description, *, product=None, price="10.00", status="confirmed"):
    global _counter; _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"R3-{_counter}", data=date(2026, 1, 10),
        imponibile=Decimal(price), iva=Decimal("0"), totale=Decimal(price),
    )
    db.add(invoice); db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id, product_id=product.id if product else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal("1"), unita_originale="pz", unita_normalizzata="pz",
        prezzo_unitario=Decimal(price), prezzo_normalizzato=Decimal(price),
        totale_riga=Decimal(price), confidence=Decimal("1"),
    )
    db.add(row); db.flush()
    if product:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id, status=status,
            method="human" if status == "confirmed" else "matcher",
            score=Decimal("1") if status == "confirmed" else Decimal("0.8"),
            evidence_json="{}",
        )); db.flush()
    return row


def _contract(product_uuid, canonical, *, mode="shadow", status="confirmed", reliable=False):
    band = status
    would = bool(not reliable and mode == "shadow" and status in {"confirmed", "auto_high"})
    return {
        "contract_version": "product-identity-v1", "mode": mode, "state": status,
        "reliable": reliable, "applied": reliable,
        "would_be_reliable": would, "would_include_in_on": bool(reliable or would),
        "exclusion_reason": None if reliable or would else f"identity_{status}",
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": None if reliable else product_uuid,
        "canonical_name": canonical if reliable else "DESCRIZIONE INVENTATA",
        "candidate_canonical_name": None if reliable else canonical,
        "fallback_name": "DESCRIZIONE INVENTATA", "identity_state": "confirmed",
        "product_status": "active", "match_status": status, "match_band": band,
        "supplier_id_local": 7,
    }


def _cache_row(db, number, description, *, contract=None, price=10.0, supplier="Fornitore Cache Inventato"):
    row = {
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "original_unit": "pz", "normalized_unit": "pz",
        "unit_price": price, "normalized_price": price, "line_total": price,
        "analysis_status": "product",
    }
    if contract is not None:
        row["product_identity"] = contract
    payload = {
        "invoice_number": number, "invoice_date": "2026-01-10",
        "supplier_name": supplier, "total": price, "rows": [row],
    }
    item = CentralInvoiceCache(
        source_hash=f"hash-{number}", invoice_number=number,
        invoice_date=date(2026, 1, 10), supplier_name=supplier,
        total=Decimal(str(price)),
        search_text=f"{number} {description} {supplier}",
        payload_json=json.dumps(payload),
    )
    db.add(item); db.flush(); return item


def test_stable_config_tracking_alias_conflict_table_legacy_and_normalization(db):
    product = _product(db, "Prodotto Config R3")
    archived = _product(db, "Prodotto Archivio R3", status="archived")
    _alias(db, archived, "Prodotto Config R3")
    db.add(ProductConfig(product_id=product.id, pieces_per_pack=Decimal("6"), normalization_unit="pz"))
    db.add(ProductTracking(product_id=product.id, enabled=True))
    db.add(AppSetting(key="product_configs", value=json.dumps({
        "Prodotto Config R3": {"pieces_per_pack": 6, "normalization_unit": "pz"},
        "Nome Legacy Ambiguo R3": {"pieces_per_pack": 3},
    })))
    db.add(AppSetting(key="product_tracking", value=json.dumps({
        "Prodotto Config R3": True, "Nome Legacy Ambiguo R3": True,
    })))
    other = _product(db, "Prodotto Altro R3")
    _alias(db, other, "Nome Legacy Ambiguo R3")
    rejected_owner = _product(db, "Prodotto Respinto R3")
    _alias(db, rejected_owner, "Prodotto Respinto R3", status="rejected")
    db.add(ProductConfig(product_id=rejected_owner.id, pieces_per_pack=Decimal("2")))
    clean = _product(db, "Prodotto Pulito R3")
    _alias(db, other, "Prodotto Pulito R3", status="rejected")
    db.add(ProductConfig(product_id=clean.id, pieces_per_pack=Decimal("4")))
    set_product_identity_mode(db, "on"); db.commit()

    configs = stable_product_configs(db, include_stable=True)
    assert "Prodotto Config R3" not in configs
    assert "Nome Legacy Ambiguo R3" not in configs
    assert configs[f"product:{product.uuid}"]["name_key_unique"] is False
    assert "Prodotto Respinto R3" not in configs
    assert configs[f"product:{rejected_owner.uuid}"]["name_key_unique"] is False
    assert configs["Prodotto Pulito R3"]["name_key_unique"] is True
    tracking = stable_product_tracking(db, include_stable=True)
    assert "Prodotto Config R3" not in tracking
    assert "Nome Legacy Ambiguo R3" not in tracking
    assert tracking[f"product:{product.uuid}"]["name_key_unique"] is False
    # UUID stabile resta usabile, nome ambiguo no.
    assert config_for_product_or_row(db, configs, product=product, description="Prodotto Config R3", allow_stable=True)
    assert config_for_product_or_row(db, configs, product=None, description="Prodotto Config R3", allow_stable=True) is None
    assert _normalization_config(db, ["Prodotto Config R3"]) == (None, "pz")
    assert _normalization_config(db, ["Prodotto Pulito R3"])[0] == 4
    # off legacy preservato
    set_product_identity_mode(db, "off"); db.commit()
    assert "Prodotto Config R3" in stable_product_configs(db, include_stable=False)
    assert _normalization_config(db, ["Prodotto Config R3"])[0] == 6


def test_catalog_central_partial_all_fail_and_rpc_error(client, db, monkeypatch):
    local = _product(db, "Prodotto Catalogo R3")
    set_product_identity_mode(db, "on"); db.commit()
    calls = []

    async def partial(term, limit):
        calls.append(term)
        if term.lower() == "prodotto":
            return {"enabled": True, "items": [], "total": None, "fetch_failed": True,
                    "message": "RPC inventata fallita"}
        return {"enabled": True, "total": 1, "items": [{
            "nome_canonico": "Prodotto Catalogo R3",
            "product_uuid": local.uuid, "canonical_names": "Prodotto Catalogo R3",
            "purchases": 1,
        }]}

    monkeypatch.setattr(api_router, "central_product_page", partial)
    meta = client.get("/api/products", params={"q": "Prodotto Catalogo R3", "meta": 1}).json()
    assert meta["source"] == "central_partial"
    assert meta["fetch_partial"] is True and meta["fetch_failed"] is False
    assert meta["central_total"] is None and meta["message"]
    assert meta["truncated"] is True and meta["total"] >= 1
    assert any(term["error"] and term["total"] is None for term in meta["central_terms"])
    assert meta["items"][0]["canonical_names"] == ["Prodotto Catalogo R3"]

    async def all_fail(term, limit):
        calls.append(term)
        return {"enabled": True, "items": [], "total": None, "fetch_failed": True,
                "message": "RPC inventata giù"}

    monkeypatch.setattr(api_router, "central_product_page", all_fail)
    meta = client.get("/api/products", params={"q": "Prodotto Catalogo R3", "meta": 1}).json()
    assert meta["source"] == "local_central_unavailable"
    assert meta["fetch_failed"] is True and meta["central_total"] is None
    assert meta["total"] == 1 and meta["message"]
    meta = client.get("/api/products", params={"q": "Assente R3 XYZ", "meta": 1}).json()
    assert meta["source"] == "central_unavailable"
    assert meta["total"] == 0 and meta["central_total"] is None
    assert meta["fetch_failed"] is True and meta["truncated"] is True
    assert meta["has_more"] is False and meta["has_more_unknown"] is True

    async def boom(term, limit):
        raise RuntimeError("rete inventata")

    monkeypatch.setattr(api_router, "central_product_page", boom)
    meta = client.get("/api/products", params={"q": "Prodotto Catalogo R3", "meta": 1}).json()
    assert meta["source"] == "local_central_unavailable"
    assert meta["fetch_failed"] is True and meta["central_total"] is None


def test_central_product_page_http_error_total_null(monkeypatch):
    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(central_service.settings, "supabase_url", "https://example.invalid")
    monkeypatch.setattr(central_service.settings, "supabase_publishable_key", "key")
    import httpx

    def handler(request):
        return httpx.Response(500, json={"message": "errore inventato"})

    original = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    page = asyncio.run(central_product_page("prodotto", 10))
    assert page["total"] is None and page["fetch_failed"] is True
    assert page["truncated"] is True and page["message"]


def test_report_multi_price_zero_local_shadow_on_and_central(db):
    supplier = _supplier(db)
    product_a = _product(db, "Prodotto Multi R3 A")
    product_b = _product(db, "Prodotto Multi R3 B")
    _row(db, supplier, "PRODOTTO MULTI R3", product=product_a, price="10.00")
    _row(db, supplier, "PRODOTTO MULTI R3", product=product_b, price="0.00")
    for mode in ("shadow", "on"):
        set_product_identity_mode(db, mode); db.commit()
        report = historical_product_report(db, "Prodotto Multi R3")
        assert report["identity"]["label"] == "identity_multiple_candidates"
        assert report["identity"]["preview_product_uuids"] == sorted([product_a.uuid, product_b.uuid]) if mode == "shadow" else True
        if mode == "on":
            assert report["summary"] is None
            assert len(report["identity_matches"]) == 1
            assert report["identity_matches"][0]["label"] == "identity_multiple_candidates"
        reasons = {p["identity"]["exclusion_reason"] for p in report["excluded_identity_points"]}
        assert "invalid_price" in reasons
    # centrale: stesso contratto reale shape, prezzo0 secondo UUID
    entries = []
    for product, price in ((product_a, 10.0), (product_b, 0.0)):
        row = InvoiceRow(
            invoice_id=1, product_id=product.id, descrizione_originale="PRODOTTO MULTI R3",
            descrizione_normalizzata="prodotto multi r3", quantita=Decimal("1"),
            unita_originale="pz", unita_normalizzata="pz",
            prezzo_unitario=Decimal(str(price)), prezzo_normalizzato=Decimal(str(price)),
            totale_riga=Decimal(str(price)), confidence=Decimal("1"),
        )
        match = InvoiceRowMatch(invoice_row_id=1, product_id=product.id, status="confirmed",
                                method="human", score=Decimal("1"), evidence_json="{}")
        entries.append({
            "supplier": "Fornitore Centrale R3", "unit": "pz", "date": "2026-01-10",
            "price": price, "quantity": 1, "invoice": f"C-{product.id}",
            "description": "Prodotto Multi R3", "spend_eur": price,
            "product_identity": central_identity_contract(
                mode="on", row=row, match=match, product=product, supplier=supplier),
        })
    set_product_identity_mode(db, "on"); db.commit()
    included, identity, matches, excluded = _central_entries_for_mode(
        db, entries, product_name="Prodotto Multi R3")
    assert included == [] and identity["label"] == "identity_multiple_candidates"
    assert len(matches) == 1 and matches[0]["label"] == "identity_multiple_candidates"
    assert {p["identity"]["exclusion_reason"] for p in excluded} == {
        "identity_multiple_candidates", "invalid_price"}


def test_dedupe_excluded_total_rows_basis_and_identical_lines(db):
    supplier = _supplier(db)
    product = _product(db, "Prodotto Dedupe R3")
    _row(db, supplier, "PRODOTTO DEDUPE R3", product=product, price="10.00", status="suggested")
    # copia cache stessa occorrenza + linea identica distinta locale
    _cache_row(db, "R3-1", "PRODOTTO DEDUPE R3", price=10.0,
               supplier="Fornitore Riverifica3 SRL")
    set_product_identity_mode(db, "on"); db.commit()
    report = historical_product_report(db, "Prodotto Dedupe R3")
    assert report["identity"]["total_rows_basis"].endswith("before_occurrence_dedupe")
    assert report["excluded_points_basis"] == "occurrence_deduped_across_sources"
    assert report["excluded_points_total"] <= report["identity"]["excluded_rows"]


def test_search_preview_offset_supplier_counts_and_exact_cap(db, monkeypatch):
    supplier = _supplier(db)
    product = _product(db, "Prodotto Ricerca Inventato")
    for index in range(3):
        _row(db, supplier, f"PRODOTTO RICERCA INVENTATO {index}", product=product, price="10.00")
        _alias(db, product, f"XYZQ ALIAS {index}")
        _row(db, supplier, f"XYZQ ALIAS {index}", product=product, price="12.00")
    set_product_identity_mode(db, "shadow"); db.commit()
    page = invoice_search_page(db, "Prodotto Ricerca Inventato", limit=1, offset=0, identity_preview_offset=2)
    assert page["identity_preview_offset"] == 2
    assert page["identity_preview_total"] == 3, page
    assert page["identity_preview_returned"] == 1
    assert page["identity_preview_has_more"] is False
    assert page["counts_basis"]
    assert page["supplier_count_would_include"] == len(page["suppliers_would_include"])
    assert page["identity_preview_supplier_count_would_include"] == len(
        page["identity_preview_suppliers_would_include"])
    unlimited = invoice_search_page(db, "Prodotto Ricerca Inventato", limit=0, offset=1)
    assert unlimited["limit"] is None and unlimited["unlimited"] is True
    assert unlimited["truncated"] is False


def test_central_preview_offset_and_partial_message(db, monkeypatch):
    product_uuid = str(uuid.uuid4())
    rows = []
    for index in range(3):
        rows.append({
            "id": index, "invoice_number": f"CENT-{index}", "invoice_date": "2026-01-10",
            "supplier_name": "Fornitore Centrale R3",
            "original_description": f"XYZQ CENTRALE {index}",
            "normalized_description": f"xyzq centrale {index}",
            "quantity": 1, "original_unit": "pz", "normalized_unit": "pz",
            "unit_price": 10, "normalized_price": 10, "line_total": 10,
            "analysis_status": "product",
            "product_identity": _contract(product_uuid, "Prodotto Centrale Inventato"),
        })

    import httpx
    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(central_service.settings, "supabase_url", "https://example.invalid")
    monkeypatch.setattr(central_service.settings, "supabase_publishable_key", "key")
    monkeypatch.setattr(central_service.settings, "central_function", "eye")

    def handler(request):
        return httpx.Response(200, json={"items": rows, "total": len(rows)})

    original = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    set_product_identity_mode(db, "shadow"); db.commit()
    result = asyncio.run(central_invoice_search(
        "Prodotto Centrale Inventato", 1, offset=0, identity_preview_offset=2))
    assert result["identity_preview_offset"] == 2
    assert result["identity_preview_total"] == 3, result
    assert result["identity_preview_returned"] == 1
    assert result["counts_basis"]


def test_cache_limit_zero_preview_offset_counts(db):
    product_uuid = str(uuid.uuid4())
    for index in range(3):
        _cache_row(db, f"MAIN3-{index}", "Prodotto Cache Inventato", price=10 + index)
        _cache_row(db, f"PREV3-{index}", f"XYZQ CACHE {index}",
                   contract=_contract(product_uuid, "Prodotto Cache Inventato"), price=20 + index)
    set_product_identity_mode(db, "shadow"); db.commit()
    page = cached_row_search(db, "Prodotto Cache Inventato", limit=0, offset=1, identity_preview_offset=2)
    assert page["limit"] is None and page["unlimited"] is True
    assert page["truncated"] is False
    assert page["identity_preview_offset"] == 2
    assert page["identity_preview_total"] == 3, page
    assert page["identity_preview_returned"] == 1
    assert page["identity_preview_truncated"] is False
    assert page["counts_basis"]
    simple = cached_search(db, "Prodotto Cache Inventato", 0, offset=2)
    assert simple["limit"] is None and simple["truncated"] is False


def test_bucket_alias_supplier_id_legal_canonical_csv_slim(db):
    summary = reliability_summary([
        {"spend_eur": 10, "identity": {"state": "suggested", "exclusion_reason": "invalid_price"}},
        {"spend_eur": 5, "identity": {"state": "suggested", "exclusion_reason": "identity_other_product"}},
    ], mode="on")
    assert {item["reason"] for item in summary["excluded"]} == {"invalid_price", "identity_other_product"}

    supplier = _supplier(db)
    product = _product(db, "Prodotto Alias Forte R3")
    _alias(db, product, "ALIAS CODICE R3", scope="supplier", supplier_id=None, code="ABC123")
    _alias(db, product, "ALIAS GLOBALE CODICE R3", scope="global", supplier_id=supplier.id, code="DEF456")
    _alias(db, product, "ALIAS FORTE R3", scope="supplier", supplier_id=supplier.id, code="GHI789")
    set_product_identity_mode(db, "on"); db.commit()
    candidates, meta = identity_search_candidates_with_meta(
        db, "ABC123", supplier_id=supplier.id)
    assert all(c["product"].id != product.id or c.get("match_kind") != "supplier_code" for c in candidates) or not candidates
    candidates, _ = identity_search_candidates_with_meta(
        db, "GHI789", supplier_id=supplier.id)
    assert any(c["product"].id == product.id for c in candidates)

    assert supplier_occurrence_key("Weiß GmbH") == supplier_occurrence_key("Weiss")
    assert supplier_occurrence_key("Müller S.à.r.l.") == supplier_occurrence_key("Müller")
    assert sanitize_canonical_names("Nome Singolo R3") == ["Nome Singolo R3"]
    assert sanitize_canonical_names({"x": 1}) == []
    assert sanitize_canonical_names([" A ", None, 3, "A", "B"]) == ["A", "B"]
    for prefix in ("\xa0", "\ufeff", "\u200b", "\x0b", "\u2003"):
        assert _csv_value(f"{prefix}=1+1").startswith("'")
    assert _csv_value("\xa0-12,50") == "-12,50"

    slim = _slim_excluded_points([{
        "invoice": "X", "description": "RIGA", "identity": {
            "mode": "on", "state": "suggested", "reliable": True,
            "would_be_reliable": True, "would_include_in_on": True,
            "candidate_product_uuid": str(uuid.uuid4()),
            "candidate_canonical_name": "Candidato R3",
            "identity_state": "confirmed", "product_status": "active",
            "band": "suggested", "exclusion_reason": "identity_suggested",
            "label": "identity_preview",
        },
    }])[0]["identity"]
    assert slim["would_include_in_on"] is False and slim["reliable"] is False
    assert slim["candidate_product_uuid"] is None and slim["label"] != "identity_preview"
    matches = _slim_selector_matches({"identity_matches": [{
        "canonical_name": "Prodotto Slim R3", "canonical_names": "Prodotto Slim R3",
        "product_uuid": str(uuid.uuid4()), "purchases": 1, "observations": 1,
        "avg_price": 10, "total_spend_eur": 10, "unit": "pz", "units": ["pz"],
        "label": "identity_preview", "exclusion_reason": "identity_multiple_candidates",
        "identity": {"state": "confirmed", "identity_state": "confirmed",
                     "product_status": "active", "reliable": True,
                     "would_include_in_on": False,
                     "exclusion_reason": "identity_multiple_candidates"},
    }]})
    if matches:
        assert matches[0]["canonical_names"] == ["Prodotto Slim R3"]
        assert matches[0]["label"] is None


def test_rejected_successor_diagnostics_payload(db):
    successor = _product(db, "Prodotto Successore R3")
    predecessor = _product(db, "Prodotto Predecessore R3", status="merged", merged_into_id=successor.id)
    _alias(db, successor, "ALIAS SUCCESSORE R3")
    _alias(db, predecessor, "ALIAS SUCCESSORE R3", status="rejected")
    db.commit()
    diagnostics = identity_coverage_diagnostics(db)
    assert diagnostics["aliases"]["rejected_conflicts"] >= 1
    assert diagnostics["aliases"]["conflicts"] >= 1
    payload = product_identity_payloads(db, [successor.id], mode="on", include_aliases=True)[successor.id]
    assert any(alias.get("from_predecessor") for alias in payload["aliases"])


def test_spending_csv_identity_and_history_limit_zero(client, db):
    supplier = _supplier(db)
    product = _product(db, "Prodotto Storico R3")
    _row(db, supplier, "PRODOTTO STORICO R3", product=product)
    set_product_identity_mode(db, "on"); db.commit()
    response = client.get("/api/reports/spending.csv")
    assert response.status_code == 200
    assert "identity_mode" in response.text
    assert "invoice_totals_not_identity_filtered" in response.text
    detail = client.get(f"/api/products/{product.id}", params={"history_limit": 0}).json()
    pagination = detail["history_pagination"]
    assert pagination["limit"] == 0 and pagination["returned"] == 0
    assert pagination["has_more"] is True and pagination["next_offset"] is None
    assert pagination["limit_zero"] is True and pagination["can_progress"] is False
    assert pagination["truncated"] is True
