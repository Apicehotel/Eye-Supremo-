import json
import sqlite3
from datetime import date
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
from app.product_identity import (
    get_product_identity_mode,
    identity_diagnostics,
    set_product_identity_mode,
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
    assert third["groups"]["rows_product_id_filled"] == 1
    assert row.product_id == match.product_id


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
