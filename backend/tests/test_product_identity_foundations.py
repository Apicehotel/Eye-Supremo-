import json
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select

from app.data_quality import build_data_quality_report, data_quality_csv
from app.importers import parse_xml
from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductTracking,
    Supplier,
)
from app.dashboard_service import dashboard_snapshot
from app.product_identity import (
    get_product_identity_mode,
    identity_diagnostics,
    set_product_identity_mode,
    visible_products_clause,
)
from app.product_identity_import import import_legacy_product_identity
from app.schemas import InvoiceIn
from app.services import create_invoice


def _supplier_invoice_row(db, description="Succo inventato fragola 200 ml", *, product_id=None, total="12.50"):
    supplier = Supplier(ragione_sociale="Fornitore Inventato")
    db.add(supplier)
    db.flush()
    invoice = Invoice(
        supplier_id=supplier.id,
        numero="TEST-1",
        data=date(2026, 1, 10),
        imponibile=Decimal(total),
        iva=Decimal("0"),
        totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product_id,
        descrizione_originale=description,
        descrizione_normalizzata=description.lower(),
        quantita=Decimal("1"),
        prezzo_unitario=Decimal(total),
        totale_riga=Decimal(total),
        confidence=Decimal("1"),
    )
    db.add(row)
    db.commit()
    return supplier, invoice, row


def test_product_identity_migration_from_previous_schema_is_idempotent(tmp_path, monkeypatch):
    from app import db_migrations
    from app.config import settings

    database = tmp_path / "eye-supremo.db"
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE audit_log (id INTEGER PRIMARY KEY, created_at TEXT);
            CREATE TABLE sync_state (id INTEGER PRIMARY KEY, status TEXT);
            CREATE TABLE user_profiles (id INTEGER PRIMARY KEY);
            CREATE TABLE suppliers (id INTEGER PRIMARY KEY, ragione_sociale TEXT);
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, nome_canonico TEXT, categoria TEXT,
                sottocategoria TEXT, marca TEXT, codice TEXT, unita_base TEXT, note TEXT
            );
            CREATE TABLE product_aliases (
                id INTEGER PRIMARY KEY, product_id INTEGER REFERENCES products(id),
                descrizione TEXT, normalized TEXT, confirmed BOOLEAN,
                UNIQUE(product_id, normalized)
            );
            CREATE TABLE invoices (
                id INTEGER PRIMARY KEY, supplier_id INTEGER REFERENCES suppliers(id),
                numero TEXT, data DATE, totale NUMERIC
            );
            CREATE TABLE invoice_rows (
                id INTEGER PRIMARY KEY, invoice_id INTEGER REFERENCES invoices(id),
                product_id INTEGER REFERENCES products(id), descrizione_originale TEXT,
                descrizione_normalizzata TEXT, quantita NUMERIC, unita_originale TEXT,
                unita_normalizzata TEXT, prezzo_unitario NUMERIC, totale_riga NUMERIC,
                prezzo_normalizzato NUMERIC, codice_articolo_fornitore TEXT
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO suppliers VALUES (1, 'Fornitore Inventato');
            INSERT INTO products VALUES (1, 'Succo inventato fragola 200 ml', NULL, NULL, 'Marca Test', NULL, 'pz', NULL);
            INSERT INTO product_aliases VALUES (1, 1, 'SUCCO TEST FRAGOLA', 'succo test fragola', 1);
            INSERT INTO invoices VALUES (1, 1, 'TEST-1', '2026-01-10', 12.50);
            INSERT INTO invoice_rows VALUES (
                1, 1, 1, 'SUCCO TEST FRAGOLA', 'succo test fragola', 1, 'PZ', 'pz',
                12.50, 12.50, 12.50, ' abc 123 '
            );
            """
        )
        connection.commit()

    engine = create_engine(f"sqlite:///{database}")
    first = db_migrations.run_safe_migrations(engine)
    with sqlite3.connect(database) as connection:
        product_uuid = connection.execute("SELECT uuid FROM products WHERE id=1").fetchone()[0]
        alias_uuid = connection.execute("SELECT uuid FROM product_aliases WHERE id=1").fetchone()[0]
    second = db_migrations.run_safe_migrations(engine)

    assert "2026-12-13-01" in first["applied"]
    assert first["backup"] and Path(first["backup"]).is_file()
    assert second["applied"] == []
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT uuid FROM products WHERE id=1").fetchone()[0] == product_uuid
        assert connection.execute("SELECT uuid FROM product_aliases WHERE id=1").fetchone()[0] == alias_uuid
        assert connection.execute(
            "SELECT status, identity_state, source, nome_normalizzato FROM products WHERE id=1"
        ).fetchone() == ("active", "provisional", "legacy_product", "succo inventato fragola 200 ml")
        assert connection.execute(
            "SELECT scope, status, method, confirmed FROM product_aliases WHERE id=1"
        ).fetchone() == ("global", "confirmed", "legacy_alias", 1)
        assert connection.execute(
            "SELECT descrizione_originale, totale_riga, codice_articolo_normalizzato FROM invoice_rows WHERE id=1"
        ).fetchone() == ("SUCCO TEST FRAGOLA", 12.5, "ABC 123")
        assert connection.execute(
            "SELECT value FROM settings WHERE key='product_identity_v1_mode'"
        ).fetchone() == ("off",)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {
            "invoice_row_matches",
            "product_match_decisions",
            "product_relationships",
            "product_review_items",
            "product_configs",
            "product_tracking",
        } <= tables
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO invoice_row_matches(invoice_row_id, status, method) VALUES (1, 'confirmed', 'test')"
            )
            connection.execute(
                "INSERT INTO invoice_row_matches(invoice_row_id, status, method) VALUES (1, 'confirmed', 'test')"
            )


def test_legacy_groups_import_idempotent_and_flag_off_does_not_fill_product_id(db):
    _, _, row = _supplier_invoice_row(db, "Succo test fragola")
    groups = [["succo test fragola", "succo inventato fragola"], ["succo inventato fragola", "succo fragola test"]]
    db.add(AppSetting(key="product_groups", value=json.dumps(groups)))
    db.commit()

    first = import_legacy_product_identity(db)
    db.refresh(row)
    assert first["mode"] == "off"
    assert first["groups"]["groups"] == 1
    assert first["groups"]["products_created"] == 1
    assert first["groups"]["aliases_created"] == 3
    assert row.product_id is None  # nessuna variazione visibile con flag off
    match = db.scalar(select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id))
    assert match.status == "confirmed"
    assert match.method == "legacy_group"
    assert db.get(AppSetting, "product_groups").value == json.dumps(groups)

    second = import_legacy_product_identity(db)
    assert second["groups"]["products_created"] == 0
    assert second["groups"]["aliases_created"] == 0
    assert db.scalar(select(func.count()).select_from(Product)) == 1
    assert db.scalar(select(func.count()).select_from(ProductAlias)) == 3
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 1

    set_product_identity_mode(db, "shadow")
    db.commit()
    third = import_legacy_product_identity(db)
    db.refresh(row)
    assert third["groups"]["rows_product_id_filled"] == 0
    assert row.product_id is None  # shadow osserva, non applica

    set_product_identity_mode(db, "on")
    db.commit()
    fourth = import_legacy_product_identity(db)
    db.refresh(row)
    assert fourth["groups"]["rows_product_id_filled"] == 1
    assert row.product_id == match.product_id

    set_product_identity_mode(db, "off")
    db.commit()
    fifth = import_legacy_product_identity(db)
    db.refresh(row)
    assert fifth["rolled_back_product_ids"] == 1
    assert row.product_id is None  # rollback dei soli riempimenti tracciati


def test_legacy_group_conflicts_and_malformed_json_are_not_invented(db):
    first = Product(nome_canonico="Prodotto inventato A", nome_normalizzato="prodotto inventato a")
    second = Product(nome_canonico="Prodotto inventato B", nome_normalizzato="prodotto inventato b")
    db.add_all([first, second])
    db.flush()
    db.add_all(
        [
            ProductAlias(
                product_id=first.id,
                descrizione="nome condiviso test",
                normalized="nome condiviso test",
                status="confirmed",
                confirmed=True,
            ),
            AppSetting(
                key="product_groups",
                value=json.dumps([["prodotto inventato a", "prodotto inventato b"]]),
            ),
            AppSetting(key="product_configs", value="{non-json"),
            AppSetting(key="product_tracking", value=json.dumps({"nome condiviso test": True})),
        ]
    )
    db.commit()

    report = import_legacy_product_identity(db)

    assert report["groups"]["conflicts"] == 1
    assert report["unresolved"]["product_groups"][0]["reason"] == "prodotti_esistenti_distinti"
    assert "product_configs_json_non_leggibile" in report["errors"]
    assert report["tracking"]["resolved"] == 1
    assert db.scalar(select(func.count()).select_from(Product)) == 2
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 0


def test_configs_tracking_resolved_unresolved_and_removal_dual_write(db):
    product = Product(
        nome_canonico="Acqua inventata 1 l",
        nome_normalizzato="acqua inventata 1 l",
        identity_state="legacy",
        source="legacy_product",
    )
    db.add(product)
    db.flush()
    db.add_all(
        [
            AppSetting(
                key="product_configs",
                value=json.dumps(
                    {
                        "Acqua inventata 1 l": {
                            "configured_name": "Acqua test",
                            "manufacturer": "Marca Test",
                            "pieces_per_pack": 6,
                            "normalization_unit": "bott",
                        },
                        "Prodotto inesistente test": {"configured_name": "Ignoto"},
                    }
                ),
            ),
            AppSetting(
                key="product_tracking",
                value=json.dumps({"Acqua inventata 1 l": True, "Altro ignoto": True}),
            ),
        ]
    )
    db.commit()

    report = import_legacy_product_identity(db)
    assert report["configs"] == {"total": 2, "resolved": 1, "unresolved": 1}
    assert report["tracking"] == {"total": 2, "resolved": 1, "unresolved": 1}
    config = db.get(ProductConfig, product.id)
    assert config.display_name == "Acqua test"
    assert config.pieces_per_pack == Decimal("6")
    assert db.get(ProductTracking, product.id).enabled is True

    db.get(AppSetting, "product_configs").value = "{}"
    db.get(AppSetting, "product_tracking").value = "{}"
    db.commit()
    import_legacy_product_identity(db)
    assert db.get(ProductConfig, product.id) is None
    assert db.get(ProductTracking, product.id) is None


def test_legacy_row_backfill_distinguishes_exact_alias_from_unknown(db):
    product = Product(nome_canonico="Prodotto inventato", nome_normalizzato="prodotto inventato")
    db.add(product)
    db.flush()
    db.add(
        ProductAlias(
            product_id=product.id,
            descrizione="alias esatto test",
            normalized="alias esatto test",
            status="confirmed",
            confirmed=True,
        )
    )
    db.commit()
    _, _, exact = _supplier_invoice_row(db, "Alias esatto test", product_id=product.id)
    _, _, unknown = _supplier_invoice_row(db, "Descrizione diversa test", product_id=product.id)
    _, _, unmatched = _supplier_invoice_row(db, "Senza collegamento test")

    report = import_legacy_product_identity(db)

    assert report["backfill"] == {"rows_legacy_unknown": 1, "rows_confirmed_alias": 1}
    exact_match = db.scalar(
        select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == exact.id)
    )
    unknown_match = db.scalar(
        select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == unknown.id)
    )
    assert (exact_match.status, exact_match.method) == ("confirmed", "legacy_alias")
    assert (unknown_match.status, unknown_match.method) == ("legacy_unknown", "legacy_unknown")
    assert db.scalar(
        select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == unmatched.id)
    ) is None


def test_xml_supplier_article_code_multiple_values_and_persistence(db, tmp_path):
    xml = tmp_path / "fattura-codici.xml"
    xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <FatturaElettronica>
          <FatturaElettronicaHeader><CedentePrestatore><DatiAnagrafici>
            <IdFiscaleIVA><IdCodice>01234567890</IdCodice></IdFiscaleIVA>
            <Anagrafica><Denominazione>Fornitore Inventato</Denominazione></Anagrafica>
          </DatiAnagrafici></CedentePrestatore></FatturaElettronicaHeader>
          <FatturaElettronicaBody>
            <DatiGenerali><DatiGeneraliDocumento>
              <Numero>TEST-XML-1</Numero><Data>2026-01-10</Data>
              <ImportoTotaleDocumento>12.50</ImportoTotaleDocumento><Divisa>EUR</Divisa>
            </DatiGeneraliDocumento></DatiGenerali>
            <DatiBeniServizi><DettaglioLinee>
              <CodiceArticolo><CodiceTipo>EAN</CodiceTipo><CodiceValore>8000000000000</CodiceValore></CodiceArticolo>
              <CodiceArticolo><CodiceTipo>Codice articolo fornitore</CodiceTipo><CodiceValore> abc 123 </CodiceValore></CodiceArticolo>
              <Descrizione>Succo inventato fragola</Descrizione><Quantita>1</Quantita>
              <UnitaMisura>PZ</UnitaMisura><PrezzoUnitario>12.50</PrezzoUnitario>
              <PrezzoTotale>12.50</PrezzoTotale><AliquotaIVA>0</AliquotaIVA>
            </DettaglioLinee></DatiBeniServizi>
          </FatturaElettronicaBody>
        </FatturaElettronica>
        """,
        encoding="utf-8",
    )

    preview = parse_xml(xml)
    assert preview["rows"][0]["codice_articolo_fornitore"] == "abc 123"
    assert preview["rows"][0]["codice_articolo_normalizzato"] == "ABC 123"

    supplier = Supplier(ragione_sociale="Fornitore Inventato")
    db.add(supplier)
    db.flush()
    invoice = create_invoice(
        db,
        InvoiceIn(
            supplier_id=supplier.id,
            numero=preview["invoice"]["numero"],
            data=preview["invoice"]["data"],
            imponibile=preview["invoice"]["imponibile"],
            iva=preview["invoice"]["iva"],
            totale=preview["invoice"]["totale"],
            rows=preview["rows"],
        ),
    )
    row = db.scalar(select(InvoiceRow).where(InvoiceRow.invoice_id == invoice.id))
    assert row.codice_articolo_fornitore == "abc 123"
    assert row.codice_articolo_normalizzato == "ABC 123"


def test_identity_flag_and_diagnostics_in_data_quality(db):
    assert get_product_identity_mode(db) == "off"
    with pytest.raises(ValueError):
        set_product_identity_mode(db, "automatico")
    set_product_identity_mode(db, "shadow")
    db.commit()
    import_legacy_product_identity(db)

    diagnostics = identity_diagnostics(db)
    assert diagnostics["mode"] == "shadow"
    report = build_data_quality_report(db)
    assert report["product_identity_foundation"]["mode"] == "shadow"
    assert "product_identity_foundation;mode;;shadow" in data_quality_csv(report)


def test_malformed_legacy_json_never_deletes_imported_identity(db):
    _, _, row = _supplier_invoice_row(db, "Succo malformato test")
    db.add_all(
        [
            AppSetting(
                key="product_groups",
                value=json.dumps([["succo malformato test", "succo malformato alias"]]),
            ),
            AppSetting(
                key="product_configs",
                value=json.dumps({"Succo malformato test": {"configured_name": "Succo test"}}),
            ),
            AppSetting(key="product_tracking", value=json.dumps({"Succo malformato test": True})),
        ]
    )
    set_product_identity_mode(db, "on")
    db.commit()
    import_legacy_product_identity(db)
    db.refresh(row)
    product_id = row.product_id
    assert product_id is not None
    assert db.get(ProductConfig, product_id) is not None
    assert db.get(ProductTracking, product_id) is not None

    for key in ("product_groups", "product_configs", "product_tracking"):
        db.get(AppSetting, key).value = "{malformato"
    db.commit()
    report = import_legacy_product_identity(db)
    db.refresh(row)

    assert report["groups"]["skipped"] is True
    assert report["configs"]["skipped"] is True
    assert report["tracking"]["skipped"] is True
    assert {
        "product_groups_json_non_leggibile",
        "product_configs_json_non_leggibile",
        "product_tracking_json_non_leggibile",
    } <= set(report["errors"])
    assert row.product_id == product_id
    assert db.get(ProductConfig, product_id) is not None
    assert db.get(ProductTracking, product_id) is not None
    assert {
        alias.status
        for alias in db.scalars(
            select(ProductAlias).where(ProductAlias.method == "legacy_group")
        ).all()
    } == {"confirmed"}


def test_group_import_preserves_human_and_supplier_aliases(db):
    supplier = Supplier(ragione_sociale="Fornitore Alias Test")
    product = Product(
        nome_canonico="Prodotto alias test",
        nome_normalizzato="prodotto alias test",
        source="legacy_product",
    )
    db.add_all([supplier, product])
    db.flush()
    supplier_alias = ProductAlias(
        product_id=product.id,
        supplier_id=supplier.id,
        descrizione="nome fornitore test",
        normalized="nome fornitore test",
        scope="supplier",
        status="confirmed",
        confirmed=True,
        method="human",
        decided_by="domenico-test",
        supplier_code="COD-1",
        supplier_code_normalized="COD-1",
    )
    human_alias = ProductAlias(
        product_id=product.id,
        descrizione="nome umano test",
        normalized="nome umano test",
        scope="global",
        status="confirmed",
        confirmed=True,
        method="human",
        decided_by="domenico-test",
    )
    db.add_all([supplier_alias, human_alias])
    db.add(
        AppSetting(
            key="product_groups",
            value=json.dumps(
                [["prodotto alias test", "nome fornitore test", "nome umano test"]]
            ),
        )
    )
    db.commit()
    supplier_version = supplier_alias.version
    human_version = human_alias.version

    import_legacy_product_identity(db)
    db.refresh(supplier_alias)
    db.refresh(human_alias)
    assert (supplier_alias.scope, supplier_alias.supplier_id, supplier_alias.method) == (
        "supplier",
        supplier.id,
        "human",
    )
    assert supplier_alias.version == supplier_version
    assert (human_alias.scope, human_alias.method, human_alias.version) == (
        "global",
        "human",
        human_version,
    )
    # I gruppi legacy sono decisioni umane globali: per il nome fornitore
    # nasce un alias globale legacy separato (originale preservato e ambito
    # dichiarato nelle evidenze); per quello umano globale nessun duplicato.
    legacy_aliases = db.scalars(
        select(ProductAlias).where(ProductAlias.method == "legacy_group")
    ).all()
    assert {alias.normalized for alias in legacy_aliases} == {
        "prodotto alias test",
        "nome fornitore test",
    }
    supplier_legacy = next(
        alias for alias in legacy_aliases if alias.normalized == "nome fornitore test"
    )
    assert json.loads(supplier_legacy.evidence_json)["legacy_group_scope"] == (
        "global_human_decision"
    )

    db.get(AppSetting, "product_groups").value = "[]"
    db.commit()
    import_legacy_product_identity(db)
    db.refresh(supplier_alias)
    db.refresh(human_alias)
    assert supplier_alias.status == "confirmed"
    assert human_alias.status == "confirmed"
    assert {
        alias.status
        for alias in db.scalars(
            select(ProductAlias).where(ProductAlias.method == "legacy_group")
        ).all()
    } == {"superseded"}


def test_rejected_suggested_and_wrong_scope_aliases_do_not_resolve(db):
    product = Product(
        nome_canonico="Prodotto memoria test",
        nome_normalizzato="prodotto memoria test",
        source="legacy_product",
    )
    other_supplier = Supplier(ragione_sociale="Altro Fornitore Test")
    db.add_all([product, other_supplier])
    db.flush()
    db.add_all(
        [
            ProductAlias(
                product_id=product.id,
                descrizione="nome rifiutato test",
                normalized="nome rifiutato test",
                scope="global",
                status="rejected",
                confirmed=False,
                method="human",
            ),
            ProductAlias(
                product_id=product.id,
                descrizione="nome suggerito test",
                normalized="nome suggerito test",
                scope="global",
                status="suggested",
                confirmed=False,
                method="matcher",
            ),
            ProductAlias(
                product_id=product.id,
                supplier_id=other_supplier.id,
                descrizione="nome altro fornitore test",
                normalized="nome altro fornitore test",
                scope="supplier",
                status="confirmed",
                confirmed=True,
                method="human",
            ),
            ProductAlias(
                product_id=product.id,
                descrizione="nome scaduto test",
                normalized="nome scaduto test",
                scope="global",
                status="confirmed",
                confirmed=True,
                method="human",
                valid_to=date(2025, 12, 31),
            ),
            AppSetting(
                key="product_configs",
                value=json.dumps(
                    {
                        "Nome rifiutato test": {"configured_name": "X"},
                        "Nome suggerito test": {"configured_name": "Y"},
                        "Nome altro fornitore test": {"configured_name": "Z"},
                    }
                ),
            ),
        ]
    )
    db.commit()
    # Righe già collegate: alias di altro fornitore o scaduto non giustificano
    # un match confirmed.
    _, _, wrong_supplier = _supplier_invoice_row(
        db, "Nome altro fornitore test", product_id=product.id
    )
    _, _, expired = _supplier_invoice_row(db, "Nome scaduto test", product_id=product.id)

    report = import_legacy_product_identity(db)

    assert report["configs"]["resolved"] == 0
    assert report["configs"]["unresolved"] == 3
    for row in (wrong_supplier, expired):
        match = db.scalar(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
        )
        assert (match.status, match.method) == ("legacy_unknown", "legacy_unknown")


def test_flag_off_and_shadow_hide_legacy_products_from_search_and_dashboard(db, client):
    _, _, row = _supplier_invoice_row(db, "Prodotto visibilita test")
    db.add(
        AppSetting(
            key="product_groups",
            value=json.dumps([["prodotto visibilita test", "prodotto visibilita alias"]]),
        )
    )
    db.commit()
    before = dashboard_snapshot(db)["kpis"]["products"]
    import_legacy_product_identity(db)

    assert dashboard_snapshot(db)["kpis"]["products"] == before
    assert client.get(
        "/api/products", params={"q": "prodotto visibilita alias"}
    ).json() == []
    visible = visible_products_clause(db)
    assert db.scalar(
        select(func.count(Product.id)).where(visible, Product.source == "legacy_group")
    ) == 0

    set_product_identity_mode(db, "shadow")
    db.commit()
    import_legacy_product_identity(db)
    db.refresh(row)
    assert row.product_id is None
    assert dashboard_snapshot(db)["kpis"]["products"] == before

    set_product_identity_mode(db, "on")
    db.commit()
    import_legacy_product_identity(db)
    assert dashboard_snapshot(db)["kpis"]["products"] == before + 1
    names = [
        item["nome_canonico"]
        for item in client.get(
            "/api/products", params={"q": "prodotto visibilita"}
        ).json()
    ]
    assert names  # visibile con identità attiva (nome collassato dalla ricerca)


def test_alias_uniqueness_allows_supplier_scoped_variants(db):
    from sqlalchemy.exc import IntegrityError

    product = Product(nome_canonico="Prodotto unicita test", nome_normalizzato="prodotto unicita test")
    first = Supplier(ragione_sociale="Fornitore Uno Test")
    second = Supplier(ragione_sociale="Fornitore Due Test")
    db.add_all([product, first, second])
    db.flush()
    db.add_all(
        [
            ProductAlias(
                product_id=product.id, descrizione="stesso nome", normalized="stesso nome",
                scope="global", status="confirmed", confirmed=True,
            ),
            ProductAlias(
                product_id=product.id, supplier_id=first.id, descrizione="stesso nome",
                normalized="stesso nome", scope="supplier", status="confirmed",
                confirmed=True, supplier_code="A1", supplier_code_normalized="A1",
            ),
            ProductAlias(
                product_id=product.id, supplier_id=second.id, descrizione="stesso nome",
                normalized="stesso nome", scope="supplier", status="confirmed",
                confirmed=True, supplier_code="B1", supplier_code_normalized="B1",
            ),
            ProductAlias(
                product_id=product.id, supplier_id=first.id, descrizione="stesso nome",
                normalized="stesso nome", scope="supplier", status="confirmed",
                confirmed=True, supplier_code="A2", supplier_code_normalized="A2",
            ),
        ]
    )
    db.commit()
    assert db.scalar(select(func.count()).select_from(ProductAlias)) == 4

    db.add(
        ProductAlias(
            product_id=product.id, supplier_id=first.id, descrizione="stesso nome",
            normalized="stesso nome", scope="supplier", status="suggested",
            confirmed=False, supplier_code="a1", supplier_code_normalized="A1",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_migration_02_rebuilds_pr1_alias_table_and_repairs_duplicate_uuids(tmp_path, monkeypatch):
    from app import db_migrations
    from app.config import settings

    database = tmp_path / "eye-supremo-pr1.db"
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    duplicate_uuid = "11111111-1111-4111-8111-111111111111"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            f"""
            CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations VALUES
              ('2026-10-20-01','x'),('2026-10-20-02','x'),('2026-10-29-01','x'),
              ('2026-11-09-01','x'),('2026-12-13-01','x');
            CREATE TABLE suppliers (id INTEGER PRIMARY KEY, ragione_sociale TEXT);
            CREATE TABLE products (
              id INTEGER PRIMARY KEY, uuid TEXT, nome_canonico TEXT, nome_normalizzato TEXT,
              status TEXT, identity_state TEXT, source TEXT, created_at TEXT, updated_at TEXT, version INTEGER
            );
            CREATE TABLE product_aliases (
              id INTEGER PRIMARY KEY, uuid TEXT, product_id INTEGER REFERENCES products(id),
              supplier_id INTEGER REFERENCES suppliers(id), descrizione TEXT, normalized TEXT,
              supplier_code TEXT, supplier_code_normalized TEXT, scope TEXT, status TEXT,
              confirmed BOOLEAN, method TEXT, score NUMERIC, algorithm_version TEXT,
              evidence_json TEXT, decided_by TEXT, decided_at TEXT, valid_from DATE,
              valid_to DATE, created_at TEXT, updated_at TEXT, version INTEGER,
              UNIQUE(product_id, normalized)
            );
            CREATE TABLE invoices (id INTEGER PRIMARY KEY, supplier_id INTEGER, numero TEXT, data DATE, totale NUMERIC);
            CREATE TABLE invoice_rows (
              id INTEGER PRIMARY KEY, invoice_id INTEGER REFERENCES invoices(id),
              product_id INTEGER REFERENCES products(id), descrizione_originale TEXT,
              descrizione_normalizzata TEXT, codice_articolo_fornitore TEXT,
              codice_articolo_normalizzato TEXT
            );
            CREATE TABLE invoice_row_matches (
              id INTEGER PRIMARY KEY, invoice_row_id INTEGER UNIQUE REFERENCES invoice_rows(id),
              product_id INTEGER REFERENCES products(id), alias_id INTEGER REFERENCES product_aliases(id),
              status TEXT, method TEXT
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO suppliers VALUES (1,'Fornitore Test'),(2,'Altro Fornitore Test');
            INSERT INTO products VALUES
              (1,'{duplicate_uuid}','Prodotto test','prodotto test','active','legacy','legacy_product',NULL,NULL,1),
              (2,'{duplicate_uuid}','Altro prodotto test','altro prodotto test','active','provisional','legacy_product',NULL,NULL,1);
            INSERT INTO product_aliases VALUES
              (1,'{duplicate_uuid}',1,1,'nome test','nome test','A1','A1','supplier','rejected',0,'human',NULL,NULL,NULL,'domenico-test',NULL,NULL,NULL,NULL,NULL,3);
            INSERT INTO invoices VALUES (1,1,'T1','2026-01-10',10);
            INSERT INTO invoice_rows VALUES (1,1,1,'nome test','nome test',NULL,NULL);
            INSERT INTO invoice_row_matches VALUES (1,1,1,1,'legacy_unknown','legacy_unknown');
            """
        )
        connection.commit()

    engine = create_engine(f"sqlite:///{database}")
    result = db_migrations.run_safe_migrations(engine)
    assert result["applied"] == ["2026-12-13-02", "2026-12-15-01", "2026-12-15-02", "2026-12-15-03", "2026-12-16-01", "2026-12-16-02", "2026-12-16-03", "2026-12-18-01"]
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        uuids = [row[0] for row in connection.execute("SELECT uuid FROM products ORDER BY id")]
        assert len(set(uuids)) == 2
        assert connection.execute(
            "SELECT scope,status,method,version FROM product_aliases WHERE id=1"
        ).fetchone() == ("supplier", "rejected", "human", 3)
        assert connection.execute(
            "SELECT alias_id FROM invoice_row_matches WHERE id=1"
        ).fetchone() == (1,)
        # Ora stessa descrizione globale + altro fornitore è ammessa.
        connection.execute(
            "INSERT INTO product_aliases(product_id,descrizione,normalized,scope,status,confirmed) "
            "VALUES (1,'nome test','nome test','global','confirmed',1)"
        )
        connection.execute(
            "INSERT INTO product_aliases(product_id,supplier_id,descrizione,normalized,scope,status,confirmed,supplier_code,supplier_code_normalized) "
            "VALUES (1,2,'nome test','nome test','supplier','confirmed',1,'B1','B1')"
        )
        connection.commit()
    # Riesecuzione parziale: rimuovi solo la registrazione -02 e riapplica.
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version='2026-12-13-02'")
        connection.commit()
    assert db_migrations.run_safe_migrations(engine)["applied"] == ["2026-12-13-02"]
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM product_aliases").fetchone()[0] == 3
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_config_resolution_conflicts_and_import_without_version_churn(db):
    product = Product(
        nome_canonico="Prodotto config test",
        nome_normalizzato="prodotto config test",
        source="legacy_product",
    )
    db.add(product)
    db.flush()
    db.add_all(
        [
            AppSetting(
                key="product_configs",
                value=json.dumps(
                    {
                        "Prodotto config test": {"configured_name": "Configurato"},
                        "Nome sorgente ignoto": {"configured_name": "Prodotto config test"},
                    }
                ),
            ),
            AppSetting(
                key="product_tracking",
                value=json.dumps({"Prodotto config test": True}),
            ),
        ]
    )
    db.commit()
    report = import_legacy_product_identity(db)
    # configured_name non risolve l'identità della sorgente ignota.
    assert report["configs"] == {"total": 2, "resolved": 1, "unresolved": 1}
    config = db.get(ProductConfig, product.id)
    tracking = db.get(ProductTracking, product.id)
    versions = (config.version, config.updated_at, tracking.version, tracking.updated_at)
    import_legacy_product_identity(db)
    db.refresh(config)
    db.refresh(tracking)
    assert (config.version, config.updated_at, tracking.version, tracking.updated_at) == versions

    # Due sorgenti sullo stesso prodotto: conflitto, nessuna sovrascrittura.
    db.get(AppSetting, "product_configs").value = json.dumps(
        {
            "Prodotto config test": {"configured_name": "Primo"},
            "prodotto config test": {"configured_name": "Secondo"},
        }
    )
    db.commit()
    report = import_legacy_product_identity(db)
    db.refresh(config)
    assert report["configs"]["resolved"] == 0
    assert report["configs"]["unresolved"] == 2
    assert config.display_name == "Configurato"


def test_xml_only_ean_long_code_and_client_normalized_code(db, tmp_path):
    long_code = "CODICE-LUNGO-" + "X" * 180
    xml = tmp_path / "fattura-ean.xml"
    xml.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
        <FatturaElettronica><FatturaElettronicaBody>
        <DatiGenerali><DatiGeneraliDocumento><Numero>T-EAN</Numero><Data>2026-01-10</Data>
        <ImportoTotaleDocumento>10</ImportoTotaleDocumento></DatiGeneraliDocumento></DatiGenerali>
        <DatiBeniServizi>
        <DettaglioLinee>
          <CodiceArticolo><CodiceTipo>EAN</CodiceTipo><CodiceValore>8000000000000</CodiceValore></CodiceArticolo>
          <Descrizione>Prodotto solo EAN test</Descrizione><Quantita>1</Quantita>
          <PrezzoUnitario>10</PrezzoUnitario><PrezzoTotale>10</PrezzoTotale>
        </DettaglioLinee>
        <DettaglioLinee>
          <CodiceArticolo><CodiceTipo>Articolo</CodiceTipo><CodiceValore>{long_code}</CodiceValore></CodiceArticolo>
          <Descrizione>Prodotto codice lungo test</Descrizione><Quantita>1</Quantita>
          <PrezzoUnitario>10</PrezzoUnitario><PrezzoTotale>10</PrezzoTotale>
        </DettaglioLinee>
        </DatiBeniServizi></FatturaElettronicaBody></FatturaElettronica>
        """,
        encoding="utf-8",
    )
    preview = parse_xml(xml)
    assert preview["rows"][0]["codice_articolo_fornitore"] is None
    assert preview["rows"][1]["codice_articolo_fornitore"] == long_code

    supplier = Supplier(ragione_sociale="Fornitore Codice Test")
    db.add(supplier)
    db.flush()
    rows = [dict(preview["rows"][1], codice_articolo_normalizzato="SBAGLIATO")]
    invoice = create_invoice(
        db,
        InvoiceIn(
            supplier_id=supplier.id, numero="T-LONG", data=date(2026, 1, 10),
            imponibile=Decimal("10"), iva=Decimal("0"), totale=Decimal("10"), rows=rows,
        ),
    )
    row = db.scalar(select(InvoiceRow).where(InvoiceRow.invoice_id == invoice.id))
    assert row.codice_articolo_fornitore == long_code
    assert row.codice_articolo_normalizzato == long_code.upper()


def test_rollback_preserves_preexisting_product_id(db):
    product = Product(
        nome_canonico="Prodotto preesistente test",
        nome_normalizzato="prodotto preesistente test",
        source="legacy_product",
    )
    db.add(product)
    db.flush()
    _, _, row = _supplier_invoice_row(
        db, "Prodotto preesistente test", product_id=product.id
    )
    import_legacy_product_identity(db)
    db.refresh(row)
    assert row.product_id == product.id


def test_null_legacy_json_never_deletes_imported_identity(db):
    _, _, row = _supplier_invoice_row(db, "Succo null test")
    db.add_all(
        [
            AppSetting(
                key="product_groups",
                value=json.dumps([["succo null test", "succo null alias"]]),
            ),
            AppSetting(
                key="product_configs",
                value=json.dumps({"Succo null test": {"configured_name": "Succo test"}}),
            ),
            AppSetting(key="product_tracking", value=json.dumps({"Succo null test": True})),
        ]
    )
    set_product_identity_mode(db, "on")
    db.commit()
    import_legacy_product_identity(db)
    db.refresh(row)
    product_id = row.product_id
    assert product_id is not None

    for key in ("product_groups", "product_configs", "product_tracking"):
        db.get(AppSetting, key).value = "null"
    db.commit()
    report = import_legacy_product_identity(db)
    db.refresh(row)

    assert report["groups"]["skipped"] is True
    assert report["configs"]["skipped"] is True
    assert report["tracking"]["skipped"] is True
    assert {
        "product_groups_formato_non_valido",
        "product_configs_formato_non_valido",
        "product_tracking_formato_non_valido",
    } <= set(report["errors"])
    assert row.product_id == product_id
    assert db.get(ProductConfig, product_id) is not None
    assert db.get(ProductTracking, product_id) is not None
    assert {
        alias.status
        for alias in db.scalars(
            select(ProductAlias).where(ProductAlias.method == "legacy_group")
        ).all()
    } == {"confirmed"}


def test_startup_malformed_groups_still_imports_other_sections_and_rolls_back(db):
    from fastapi.testclient import TestClient

    from app.main import app

    _, _, row = _supplier_invoice_row(db, "Succo avvio test")
    db.add_all(
        [
            AppSetting(
                key="product_groups",
                value=json.dumps([["succo avvio test", "succo avvio alias"]]),
            ),
            AppSetting(
                key="product_configs",
                value=json.dumps({"Succo avvio test": {"configured_name": "Prima"}}),
            ),
            AppSetting(key="product_tracking", value=json.dumps({"Succo avvio test": True})),
        ]
    )
    set_product_identity_mode(db, "on")
    db.commit()
    import_legacy_product_identity(db)
    db.refresh(row)
    product_id = row.product_id
    assert product_id is not None

    # All'avvio i gruppi sono malformati e il flag è tornato off: rollback e
    # sezioni valide devono comunque essere eseguiti.
    set_product_identity_mode(db, "off")
    db.get(AppSetting, "product_groups").value = "{malformato"
    db.get(AppSetting, "product_configs").value = json.dumps(
        {"Succo avvio test": {"configured_name": "Dopo avvio"}}
    )
    db.get(AppSetting, "product_tracking").value = json.dumps(
        {"Succo avvio test": False}
    )
    db.commit()
    db.expunge_all()

    with TestClient(app):
        pass

    row = db.get(InvoiceRow, row.id)
    config = db.get(ProductConfig, product_id)
    tracking = db.get(ProductTracking, product_id)
    report = json.loads(db.get(AppSetting, "product_identity_import_report").value)
    assert row.product_id is None
    assert config.display_name == "Dopo avvio"
    assert tracking.enabled is False
    assert report["groups"]["skipped"] is True
    assert report["rolled_back_product_ids"] == 1
    assert "product_groups_json_non_leggibile" in report["errors"]


def test_group_import_does_not_fill_against_existing_decisions(db):
    group_product = Product(
        nome_canonico="Prodotto gruppo decisione test",
        nome_normalizzato="prodotto gruppo decisione test",
        source="legacy_product",
    )
    other_product = Product(
        nome_canonico="Prodotto decisione test",
        nome_normalizzato="prodotto decisione test",
        source="legacy_product",
    )
    db.add_all([group_product, other_product])
    db.flush()
    cases = [
        ("rejected", "human", None),
        ("confirmed", "human", other_product.id),
        ("auto_high", "matcher", other_product.id),
        ("confirmed", "human", group_product.id),
    ]
    rows = []
    matches = []
    for status, method, product_id in cases:
        _, _, row = _supplier_invoice_row(db, "Nome gruppo decisione test")
        match = InvoiceRowMatch(
            invoice_row_id=row.id,
            product_id=product_id,
            status=status,
            method=method,
            evidence_json=json.dumps({"source": "decisione-test"}),
            decided_by="domenico-test",
        )
        db.add(match)
        rows.append(row)
        matches.append(match)
    db.add(
        AppSetting(
            key="product_groups",
            value=json.dumps(
                [["prodotto gruppo decisione test", "nome gruppo decisione test"]]
            ),
        )
    )
    set_product_identity_mode(db, "on")
    db.commit()
    versions = [match.version for match in matches]

    report = import_legacy_product_identity(db)

    for row, match, (status, method, product_id), version in zip(
        rows, matches, cases, versions
    ):
        db.refresh(row)
        db.refresh(match)
        assert (match.status, match.method, match.product_id, match.version) == (
            status,
            method,
            product_id,
            version,
        )
        if status == "confirmed" and product_id == group_product.id:
            assert row.product_id == group_product.id
        else:
            assert row.product_id is None
    assert report["groups"]["conflicts"] == 3
    assert {
        item["reason"] for item in report["unresolved"]["product_groups"]
    } == {"decisione_esistente_incompatibile"}


def test_rejected_global_alias_on_canonical_name_blocks_whole_group(db):
    product = Product(
        nome_canonico="Prodotto rifiutato gruppo test",
        nome_normalizzato="prodotto rifiutato gruppo test",
        source="legacy_product",
    )
    db.add(product)
    db.flush()
    db.add(
        ProductAlias(
            product_id=product.id,
            descrizione="prodotto rifiutato gruppo test",
            normalized="prodotto rifiutato gruppo test",
            scope="global",
            status="rejected",
            confirmed=False,
            method="human",
            decided_by="domenico-test",
        )
    )
    _, _, row = _supplier_invoice_row(db, "Altro nome gruppo rifiutato test")
    db.add(
        AppSetting(
            key="product_groups",
            value=json.dumps(
                [[
                    "prodotto rifiutato gruppo test",
                    "altro nome gruppo rifiutato test",
                ]]
            ),
        )
    )
    db.add(
        AppSetting(
            key="product_configs",
            value=json.dumps(
                {"Prodotto rifiutato gruppo test": {"configured_name": "X"}}
            ),
        )
    )
    set_product_identity_mode(db, "on")
    db.commit()

    report = import_legacy_product_identity(db)
    db.refresh(row)

    assert row.product_id is None
    assert report["configs"]["resolved"] == 0
    assert report["groups"]["aliases_created"] == 0
    assert report["groups"]["rows_matched"] == 0
    assert db.scalar(
        select(func.count()).select_from(ProductAlias).where(
            ProductAlias.method == "legacy_group"
        )
    ) == 0
    assert report["unresolved"]["product_groups"][0]["reason"] == "alias_rifiutato"


def test_expired_legacy_group_alias_blocks_group_without_reactivation(db):
    product = Product(
        nome_canonico="Prodotto scaduto gruppo test",
        nome_normalizzato="prodotto scaduto gruppo test",
        source="legacy_product",
    )
    db.add(product)
    db.flush()
    expired = ProductAlias(
        product_id=product.id,
        descrizione="nome scaduto gruppo test",
        normalized="nome scaduto gruppo test",
        scope="global",
        status="confirmed",
        confirmed=True,
        method="legacy_group",
        valid_to=date(2025, 12, 31),
        decided_by="migration",
    )
    db.add(expired)
    _, _, expired_row = _supplier_invoice_row(db, "Nome scaduto gruppo test")
    _, _, other_row = _supplier_invoice_row(db, "Altro nome scaduto gruppo test")
    db.add(
        AppSetting(
            key="product_groups",
            value=json.dumps(
                [[
                    "prodotto scaduto gruppo test",
                    "nome scaduto gruppo test",
                    "altro nome scaduto gruppo test",
                ]]
            ),
        )
    )
    set_product_identity_mode(db, "on")
    db.commit()
    version = expired.version

    report = import_legacy_product_identity(db)

    db.refresh(expired)
    db.refresh(expired_row)
    db.refresh(other_row)
    assert expired.status == "confirmed"
    assert expired.valid_to == date(2025, 12, 31)
    assert expired.version == version
    assert expired_row.product_id is None
    assert other_row.product_id is None
    assert report["groups"]["aliases_created"] == 0
    assert report["groups"]["rows_matched"] == 0
    assert {
        item["reason"] for item in report["unresolved"]["product_groups"]
    } == {"alias_fuori_validita"}


def test_data_health_and_central_detail_prefer_visible_product(db, client):
    hidden = Product(
        nome_canonico="Prodotto duplicato visibilita test",
        nome_normalizzato="prodotto duplicato visibilita test",
        source="legacy_group",
        identity_state="legacy",
    )
    visible = Product(
        nome_canonico="Prodotto duplicato visibilita test",
        nome_normalizzato="prodotto duplicato visibilita test",
        source="legacy_product",
    )
    db.add_all([hidden, visible])
    db.commit()

    health = client.get("/api/eye/data-health")
    assert health.status_code == 200
    local = health.json()["local_records"]
    assert local["products"] == 1
    assert local["products_legacy_hidden"] == 1
    assert local["total"] == (
        local["invoices"]
        + local["invoice_rows"]
        + local["suppliers"]
        + local["products"]
        + local["reviews_raw"]
    )

    detail = client.get(
        "/api/eye/central/products/Prodotto duplicato visibilita test"
    )
    assert detail.status_code == 200
    assert detail.json()["product"]["nome_canonico"] == visible.nome_canonico
