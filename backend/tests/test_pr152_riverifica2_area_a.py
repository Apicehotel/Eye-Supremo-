"""PR #152 riverifica2 area A. Solo dati inventati."""
import asyncio
import json
import time
import uuid
from datetime import date
from decimal import Decimal

from app import central_service
from app.central_cache import cached_row_search
from app.central_service import central_invoice_search
from app.models import CentralInvoiceCache, InvoiceRow, InvoiceRowMatch, Product, ProductAlias, Supplier
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    central_identity_badge,
    central_identity_contract,
    identity_dict_reliable_shape,
    validate_central_identity_contract,
)
from app.routers import api as api_router

CANONICAL = "Prodotto Riverifica Inventato"


def _product(db, name, **kwargs):
    product = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source="manual",
        **kwargs,
    )
    db.add(product)
    db.flush()
    return product


def _alias(db, product, description, *, status="confirmed"):
    alias = ProductAlias(
        product_id=product.id, supplier_id=None, descrizione=description,
        normalized=normalize_text(description), scope="global", status=status,
        confirmed=status == "confirmed", method="human", score=Decimal("1"),
    )
    db.add(alias)
    db.flush()
    return alias


def _row_match(product, *, status="confirmed", band=None, description="RIGA INVENTATA"):
    row = InvoiceRow(
        invoice_id=1, product_id=product.id if product else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal("1"), unita_originale="pz", unita_normalizzata="pz",
        prezzo_unitario=Decimal("10"), prezzo_normalizzato=Decimal("10"),
        totale_riga=Decimal("10"), confidence=Decimal("1"),
        codice_articolo_fornitore="COD-INV",
        codice_articolo_normalizzato="CODINV",
    )
    match = InvoiceRowMatch(
        invoice_row_id=1, product_id=product.id if product else None,
        status=status, method="human" if status == "confirmed" else "matcher",
        score=Decimal("0.9"),
        evidence_json=json.dumps({"band": band}) if band else "{}",
    )
    return row, match


def _contract(product_uuid, *, mode="shadow", status="confirmed", band=None, reliable=False):
    return {
        "contract_version": "product-identity-v1",
        "mode": mode,
        "state": "suggested" if status == "suggested" else status,
        "reliable": reliable,
        "applied": reliable,
        "would_be_reliable": bool(
            not reliable and (
                (mode == "shadow" and status in {"confirmed", "auto_high"})
                or (status == "suggested" and (band or status) == "auto_high")
            )
        ),
        "would_include_in_on": bool(
            reliable or (mode == "shadow" and status in {"confirmed", "auto_high"})
        ),
        "exclusion_reason": (
            None if reliable or (mode == "shadow" and status in {"confirmed", "auto_high"})
            else "identity_suggested" if status == "suggested"
            else f"identity_{status}"
        ),
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": None if reliable else product_uuid,
        "canonical_name": CANONICAL if reliable else "RIGA INVENTATA",
        "candidate_canonical_name": None if reliable else CANONICAL,
        "fallback_name": "RIGA INVENTATA",
        "identity_state": "confirmed",
        "product_status": "active",
        "match_status": status,
        "match_band": band or status,
        "supplier_id_local": 7,
    }


def test_real_contract_producer_shadow_on_suggested_candidate_matrix(db):
    supplier = Supplier(ragione_sociale="Fornitore Riverifica SRL")
    db.add(supplier)
    db.flush()
    product = _product(db, CANONICAL)

    for mode, status, band in (
        ("off", "confirmed", None),
        ("shadow", "confirmed", None),
        ("on", "confirmed", None),
        ("shadow", "suggested", "auto_high"),
        ("on", "suggested", "auto_high"),
        ("on", "suggested", "suggested"),
        ("on", "conflict", None),
        ("on", "rejected", None),
    ):
        row, match = _row_match(product, status=status, band=band)
        contract = central_identity_contract(
            mode=mode, row=row, match=match, product=product, supplier=supplier,
        )
        validated = validate_central_identity_contract(contract)
        if mode == "off":
            assert contract["state"] == "legacy"
            assert contract["applied"] is False
            assert contract["would_include_in_on"] is False
            assert contract["candidate_product_uuid"] is None
            assert validated["exclusion_reason"] is None
        elif status == "confirmed" and mode == "shadow":
            assert contract["product_uuid"] is None
            assert contract["candidate_product_uuid"] == product.uuid
            assert contract["applied"] is False
            assert contract["would_be_reliable"] is True
            assert contract["would_include_in_on"] is True
            assert contract["exclusion_reason"] is None
            assert validated["would_include_in_on"] is True
            # Produttore shadow mai economico per consumatore on;
            # produttore on è preview per consumatore shadow.
            assert central_identity_badge(contract, consumer_mode="on")["reliable"] is False
            assert central_identity_badge(contract, consumer_mode="on")["would_include_in_on"] is False
        elif status == "confirmed" and mode == "on":
            assert contract["product_uuid"] == product.uuid
            assert contract["candidate_product_uuid"] is None
            assert contract["applied"] is True
            assert contract["would_include_in_on"] is True
            assert validated["reliable"] is True
            preview = central_identity_badge(contract, consumer_mode="shadow")
            assert preview["reliable"] is False
            assert preview["applied"] is False
            assert preview["would_include_in_on"] is True
            assert preview["candidate_product_uuid"] == product.uuid
        elif status == "suggested":
            assert contract["product_uuid"] is None
            assert contract["candidate_product_uuid"] == product.uuid
            assert contract["applied"] is False
            assert contract["would_include_in_on"] is False
            assert contract["exclusion_reason"] == "identity_suggested"
            assert contract["would_be_reliable"] is (band == "auto_high")
            assert validated["candidate_product_uuid"] == product.uuid
            assert validated["would_include_in_on"] is False
        else:
            assert contract["candidate_product_uuid"] is None
            assert contract["candidate_canonical_name"] is None
            assert validated["candidate_product_uuid"] is None


def test_validator_incoherent_flags_fail_closed():
    product_uuid = str(uuid.uuid4())
    shadow = _contract(product_uuid, mode="shadow")
    on = _contract(product_uuid, mode="on", reliable=True)
    suggested = _contract(
        product_uuid, mode="on", status="suggested", band="auto_high",
    )
    cases = [
        {**shadow, "applied": True},
        {**shadow, "reliable": True},
        {**shadow, "would_include_in_on": False},
        {**shadow, "would_be_reliable": False},
        {**shadow, "state": "suggested"},
        {**shadow, "exclusion_reason": "identity_suggested"},
        {**on, "applied": False},
        {**on, "would_include_in_on": False},
        {**on, "exclusion_reason": "identity_unknown"},
        {**suggested, "would_include_in_on": True},
        {**suggested, "applied": True},
        {**suggested, "would_be_reliable": False},
        {**suggested, "state": "confirmed"},
        {
            **suggested, "match_status": "conflict", "match_band": "conflict",
            "state": "conflict", "would_be_reliable": False,
            "exclusion_reason": "identity_conflict",
        },
    ]
    for contract in cases:
        validated = validate_central_identity_contract(contract)
        assert validated["reliable"] is False, contract
        assert validated["would_be_reliable"] is False, contract
        assert validated["would_include_in_on"] is False, contract
        assert validated["product_uuid"] is None, contract
        assert validated["candidate_product_uuid"] is None, contract

    # Shape locale/slim: applied incoerente col modo consumatore blocca.
    identity = {
        "state": "confirmed", "match_status": "confirmed", "band": "confirmed",
        "identity_state": "confirmed", "product_status": "active",
        "canonical_name": CANONICAL, "product_uuid": product_uuid,
        "reliable": True, "applied": False, "would_be_reliable": True,
        "would_include_in_on": True, "exclusion_reason": None,
    }
    assert identity_dict_reliable_shape(identity, mode="on") is False
    assert identity_dict_reliable_shape({**identity, "applied": True}, mode="on") is True


def test_catalog_global_alias_blocks_different_active_uuid_canonical_names(db):
    active_b = _product(db, "Prodotto Catalogo B Inventato")
    archived = _product(db, "Prodotto Catalogo Archiviato Inventato", status="archived")
    other = _product(db, "Prodotto Catalogo Altro Inventato")
    _alias(db, archived, "Alias Archiviato Riverifica")
    _alias(db, other, "Alias Altro Riverifica")
    _alias(db, active_b, "Alias Rifiutato Riverifica", status="rejected")
    _alias(db, active_b, "Alias Pulito Riverifica")
    _alias(db, other, "Alias Pulito Riverifica", status="rejected")
    set_product_identity_mode(db, "on")
    db.commit()

    for alias_name in (
        "Alias Archiviato Riverifica",
        "Alias Altro Riverifica",
        "Alias Rifiutato Riverifica",
    ):
        item = {
            "nome_canonico": active_b.nome_canonico,
            "canonical_names": [active_b.nome_canonico, alias_name],
            "product_uuid": active_b.uuid, "uuid": active_b.uuid,
            "catalog_key": f"uuid:{active_b.uuid}",
            "purchases": 9, "avg_price": 99,
        }
        enriched = api_router._enrich_catalog_identity(
            db, [dict(item)], alias_name.lower(), add_alias_candidates=False,
        )[0]
        assert enriched["alias_conflict"] is True, alias_name
        assert enriched["canonical_name_ambiguous"] is True
        assert enriched["identity"]["state"] == "conflict"
        assert enriched["purchases"] == 0
        assert enriched["purchases_unverified"] == 9
        assert enriched.get("product_uuid") in (None, "")

    # Dedupe stesso UUID con nomi multipli: il nome in conflitto arrivato
    # dalla seconda voce blocca la voce fusa in enrich.
    pool = [
        {
            "nome_canonico": active_b.nome_canonico,
            "canonical_names": [active_b.nome_canonico],
            "product_uuid": active_b.uuid, "catalog_key": f"uuid:{active_b.uuid}",
            "purchases": 9,
        },
        {
            "nome_canonico": "Alias Archiviato Riverifica",
            "canonical_names": ["Alias Archiviato Riverifica"],
            "product_uuid": active_b.uuid, "catalog_key": f"uuid:{active_b.uuid}",
            "purchases": 9,
        },
    ]
    deduped = api_router._dedupe_catalog_pool(db, [dict(item) for item in pool])
    assert len(deduped) == 1
    assert "Alias Archiviato Riverifica" in deduped[0]["canonical_names"]
    enriched = api_router._enrich_catalog_identity(
        db, deduped, "alias archiviato riverifica", add_alias_candidates=False,
    )[0]
    assert enriched["alias_conflict"] is True
    assert enriched["purchases"] == 0

    # Rejected verso altra identità non blocca B pulito.
    clean = api_router._enrich_catalog_identity(
        db,
        [{
            "nome_canonico": active_b.nome_canonico,
            "canonical_names": [active_b.nome_canonico, "Alias Pulito Riverifica"],
            "product_uuid": active_b.uuid, "uuid": active_b.uuid,
            "catalog_key": f"uuid:{active_b.uuid}", "purchases": 9,
        }],
        "alias pulito riverifica", add_alias_candidates=False,
    )[0]
    assert not clean.get("alias_conflict")
    assert clean["product_uuid"] == active_b.uuid


def _cache_invoice(db, hash_, supplier, number, rows):
    payload = {
        "invoice_number": number, "invoice_date": "2026-02-01",
        "supplier_name": supplier, "total": 30, "rows": rows,
    }
    db.add(CentralInvoiceCache(
        source_hash=hash_, invoice_number=number, invoice_date=date(2026, 2, 1),
        supplier_name=supplier, total=Decimal("30"),
        search_text=f"{number} {supplier} " + " ".join(
            row["normalized_description"] for row in rows
        ),
        payload_json=json.dumps(payload),
    ))


def _cache_row(description, contract=None, code=None):
    row = {
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "unit_price": 10, "line_total": 10,
        "normalized_price": 10, "normalized_unit": "pz",
        "analysis_status": "product",
    }
    if contract is not None:
        row["product_identity"] = contract
    if code:
        row["supplier_code"] = code
    return row


def test_cache_off_shadow_alias_code_candidate_only_preview_separate(db):
    product_uuid = str(uuid.uuid4())
    _cache_invoice(db, "riverifica-cache", "Fornitore Cache Inventato SRL", "C1", [
        _cache_row(CANONICAL),
        _cache_row("XYZ SOLO ALIAS", contract=_contract(product_uuid, mode="shadow")),
        _cache_row("ABC SOLO CODICE", code="ZXQ123"),
        _cache_row(
            "DEF SOLO CANDIDATO",
            contract=_contract(
                product_uuid, mode="shadow", status="suggested", band="auto_high",
            ),
        ),
    ])
    db.commit()

    set_product_identity_mode(db, "off")
    db.commit()
    page = cached_row_search(db, CANONICAL, limit=10)
    assert page["total"] == 1
    assert page["identity_preview_total"] == 0
    assert cached_row_search(db, "ZXQ123", limit=10)["total"] == 0

    set_product_identity_mode(db, "shadow")
    db.commit()
    page = cached_row_search(db, CANONICAL, limit=10)
    assert page["total"] == 1
    assert page["supplier_count"] == 1
    assert page["suppliers_would_include"] == []
    assert page["identity_preview_total"] == 2
    assert {
        item["original_description"] for item in page["identity_preview_results"]
    } == {"XYZ SOLO ALIAS", "DEF SOLO CANDIDATO"}
    assert page["identity_preview_supplier_count_would_include"] == 1
    code_page = cached_row_search(db, "ZXQ123", limit=10)
    assert code_page["total"] == 0
    assert code_page["identity_preview_total"] == 1

    set_product_identity_mode(db, "on")
    db.commit()
    page = cached_row_search(db, CANONICAL, limit=10)
    assert page["total"] == 3
    assert page["identity_preview_total"] == 0


def _online_item(number, supplier, description, contract=None):
    item = {
        "id": number, "source_hash": number, "invoice_number": number,
        "invoice_date": "2026-02-01", "supplier_name": supplier,
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "unit_price": 10, "line_total": 10,
        "normalized_price": 10, "normalized_unit": "pz",
    }
    if contract is not None:
        item["product_identity"] = contract
    return item


def _fake_online(monkeypatch, items, calls):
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
            if "riverifica" in (json or {}).get("query", "").lower():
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


def test_online_offset_tier_scope_truncation_legal_form_preview(db, monkeypatch):
    product_uuid = str(uuid.uuid4())
    items = [
        _online_item("U1", "Alfa S.R.L.", CANONICAL),
        _online_item(
            "A1", "Beta SRL", "XYZ SOLO ALIAS",
            contract=_contract(product_uuid, mode="shadow"),
        ),
        _online_item(
            "R1", "Beta S.p.A.", CANONICAL,
            contract=_contract(product_uuid, mode="on", reliable=True),
        ),
        _online_item(
            "R2", "Beta SPA", CANONICAL,
            contract=_contract(product_uuid, mode="on", reliable=True),
        ),
    ]
    # Copia stessa occorrenza con forma legale diversa: dedupe a occorrenze
    # tra termini non deve raddoppiare R1 se il gateway la ripete.
    calls = []
    _fake_online(monkeypatch, items, calls)

    set_product_identity_mode(db, "shadow")
    db.commit()
    result = asyncio.run(central_invoice_search(CANONICAL, limit=2, offset=1))
    assert result["offset"] == 1
    assert result["total"] == 3  # alias-only fuori dal totale legacy
    assert result["identity_preview_total"] == 1
    assert result["identity_preview_results"][0]["invoice_number"] == "A1"
    assert result["supplier_count"] == 2  # Beta SRL/SPA un fornitore
    assert result["scope"] in {
        "fetched_pool_complete_for_terms", "fetched_pool_capped_per_term",
    }
    assert result["total_is_fetched_pool"] is True
    assert result["fetched_total"] == 4

    set_product_identity_mode(db, "off")
    db.commit()
    result = asyncio.run(central_invoice_search(CANONICAL, limit=10))
    assert result["total"] == 3
    assert result["identity_preview_total"] == 0

    set_product_identity_mode(db, "on")
    db.commit()
    result = asyncio.run(central_invoice_search(CANONICAL, limit=2, offset=2))
    assert result["identity_tiers"] == ["reliable", "would_be", "other"]
    assert [item["invoice_number"] for item in result["items"]] == ["A1", "U1"]
    assert result["has_more"] is False
    assert result["next_offset"] is None

    # Troncamento fetched dichiarato: pool cappato, has_more noto falso
    # oltre la fine, incertezza separata.
    truncated = central_service._central_search_result(
        [_online_item("T1", "Alfa SRL", CANONICAL)],
        cap=1, mode="on", query=CANONICAL, offset=5,
        extra={"fetched_truncated": True, "scope": "fetched_pool_capped_per_term"},
    )
    assert truncated["items"] == []
    assert truncated["has_more"] is False
    assert truncated["has_more_unknown"] is True
    assert truncated["offset_beyond_fetched_pool"] is True
    assert truncated["scope"] == "fetched_pool_capped_per_term"


def test_catalog_pagination_beyond_pool_and_mixed_cap(client, db, monkeypatch):
    for index in range(3):
        _product(db, f"Prodotto Pagina Inventato {index}")
    set_product_identity_mode(db, "on")
    db.commit()

    async def no_central(term, limit):
        return {"enabled": False, "items": []}

    monkeypatch.setattr(api_router, "central_product_page", no_central)
    meta = client.get("/api/products", params={
        "q": "Prodotto Pagina Inventato", "skip": 10, "limit": 2, "meta": 1,
    }).json()
    assert meta["source"] == "local"
    assert meta["total"] == 3
    assert meta["returned"] == 0
    assert meta["has_more"] is False
    assert meta["has_more_unknown"] is False
    assert meta["next_skip"] is None
    assert meta["offset_beyond_pool"] is True
    assert meta["page_start"] is None

    async def capped_central(term, limit):
        return {
            "enabled": True, "total": 9999,
            "items": [
                {
                    "nome_canonico": f"Prodotto Misto Inventato {index:04d}",
                    "product_uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"misto-{index}")),
                    "purchases": 1,
                }
                for index in range(limit)
            ],
        }

    monkeypatch.setattr(api_router, "central_product_page", capped_central)
    meta = client.get("/api/products", params={
        "q": "Prodotto Misto Inventato", "skip": 2500, "limit": 50, "meta": 1,
    }).json()
    assert meta["source"] == "central"
    assert meta["fetch_limit_per_term"] == 500
    assert meta["fetch_limit_requested"] == 2000
    assert meta["central_rpc_limit"] == 500
    assert meta["alias_fetch_limit"] == 2000
    assert meta["max_reachable"] == 500 * meta["fetch_terms"] + 2000
    assert meta["fetch_truncated"] is True
    assert meta["truncated"] is True
    assert meta["returned"] == 0
    assert meta["has_more"] is False
    assert meta["has_more_unknown"] is True
    assert meta["pagination_capped"] is True
    assert meta["central_total_basis"] in {"single_term_total", "max_term_total_not_merged_pool"}


def test_catalog_20k_page_batch_sql_performance(db, monkeypatch):
    rows = []
    for index in range(20000):
        name = f"Prodotto Inventato {index:05d}"
        rows.append({
            "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"catalogo-{index}")),
            "nome_canonico": name,
            "nome_normalizzato": normalize_text(name),
            "status": "active",
            "identity_state": "confirmed",
            "source": "manual",
        })
    db.execute(Product.__table__.insert(), rows)
    set_product_identity_mode(db, "on")
    db.commit()
    db.expunge_all()

    async def no_central(term, limit):
        return {"enabled": False, "items": []}

    monkeypatch.setattr(api_router, "central_product_page", no_central)
    started = time.perf_counter()
    result = asyncio.run(api_router.products(
        q="prodotto inventato", skip=0, limit=50, meta=True, db=db,
    ))
    elapsed = time.perf_counter() - started
    assert result["source"] == "local"
    assert result["total"] == 20000
    assert result["returned"] == 50
    # Prima: ~8,7 s (match tassonomia ripetuto + ORM/batch completi).
    assert elapsed < 4.0, elapsed
