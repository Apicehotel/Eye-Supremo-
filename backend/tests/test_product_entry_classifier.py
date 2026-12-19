"""Test del classificatore tipo voce: tutti i nomi sono inventati."""

import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

from app.product_entry_classifier import (
    ENTRY_TYPE_PATTERN_VERSION,
    EntryType,
    classify_entry_name,
    count_entry_types,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Documento integrativo articolo 99 servizi dimostrativi", EntryType.FISCAL),
        ("Autofattura elettronica beni dimostrativi", EntryType.FISCAL),
        ("Reverse charge operazione dimostrativa", EntryType.FISCAL),
        ("Imposte", EntryType.FISCAL),
        ("Imposta di bollo virtuale", EntryType.FISCAL),
    ],
)
def test_fiscal_entries(name, expected):
    result = classify_entry_name(name)
    assert result.entry_type is expected
    assert result.pattern_version == ENTRY_TYPE_PATTERN_VERSION


@pytest.mark.parametrize(
    "name",
    [
        "Oneri perequazione UI2 depurazione",
        "Energia attiva fascia F2",
        "Quota fissa acquedotto dimostrativo",
        "Tariffa acqua base laboratorio",
        "Materia gas naturale",
        "Componente CMEM approvvigionamento gas",
        "Benzina verde dimostrativa",
        "Gasolio autotrazione dimostrativo",
    ],
)
def test_utility_entries(name):
    assert classify_entry_name(name).entry_type is EntryType.UTILITY


@pytest.mark.parametrize(
    "name",
    [
        "Consegna a domicilio pacchi dimostrativi",
        "Trasporto merci programmato",
        "Autobus gran turismo dimostrativo",
        "Servizio di pulizia locali dimostrativi",
        "Canone di noleggio attrezzatura dimostrativa",
        "Manutenzione programmata caldaia dimostrativa",
        "Pasti HB hotel dimostrativo",
    ],
)
def test_service_entries(name):
    assert classify_entry_name(name).entry_type is EntryType.SERVICE


@pytest.mark.parametrize(
    "name",
    [
        # Addebiti per la prestazione di trasporto/consegna/spedizione:
        # servizio, come già «costo di trasporto» (v2 dei pattern).
        "Spese di trasporto",
        "Spese trasporto merci dimostrativo",
        "Spese di consegna",
        "Spese consegna dimostrativa",
        "Spese di spedizione pacco dimostrativo",
        "Spese spedizione dimostrativa",
        "Costo consegna merci",
        "Costo spedizione dimostrativo",
        "Contributo spese di trasporto",
        "Contributo spese consegna dimostrativa",
        "Addebito per trasporto",
        "Addebito consegna dimostrativa",
    ],
)
def test_transport_and_delivery_charges_are_services(name):
    result = classify_entry_name(name)
    assert result.entry_type is EntryType.SERVICE
    assert result.rule_id == "service_delivery_and_transport"


@pytest.mark.parametrize(
    "name",
    [
        "Bollo su fattura",
        "Bollo in fattura elettronica dimostrativa",
    ],
)
def test_invoice_stamp_duty_is_fiscal(name):
    result = classify_entry_name(name)
    assert result.entry_type is EntryType.FISCAL
    assert result.rule_id == "fiscal_tax_charge"


@pytest.mark.parametrize(
    "name",
    [
        "Spese incasso addebitate",
        "Spese bancarie dimostrative",
        "Interessi di mora su fornitura dimostrativa",
        "Diritti amministrativi di procedura",
        "Pedaggio autostradale dimostrativo",
    ],
)
def test_ancillary_expense_entries(name):
    assert classify_entry_name(name).entry_type is EntryType.ANCILLARY_EXPENSE


@pytest.mark.parametrize(
    "name",
    [
        # Voci autonome di rettifica del prezzo (pattern v3): sono valori
        # che restano in scheda fornitore, non prodotti da catalogo.
        "Sconto 5%",
        "Sconto",
        "Sconti",
        "Sconto in fattura",
        "Sconto su fattura elettronica dimostrativa",
        "Sconto commerciale dimostrativo",
        "Sconto cassa dimostrativo",
        "Abbuono",
        "Abbuoni commerciali",
        "Abbuono in fattura",
        "Abbuono commerciale dimostrativo",
        "Storno fattura",
        "Storno addebito dimostrativo",
        "Storni su operazione dimostrativa",
        "Arrotondamento",
        "Arrotondamento attivo",
        "Arrotondamento passivo in fattura",
    ],
)
def test_price_adjustment_entries_are_ancillary_expenses(name):
    result = classify_entry_name(name)
    assert result.entry_type is EntryType.ANCILLARY_EXPENSE
    assert result.rule_id in {
        "ancillary_price_adjustment",
        "ancillary_price_adjustment_head",
    }
    assert result.pattern_version == "entry-type-patterns-v3"


@pytest.mark.parametrize(
    "name",
    [
        # La parola «sconto» come aggettivo («scontato») o nel mezzo di un
        # nome di bene non basta: serve la voce autonoma o la forma
        # qualificata, come per le guardie benzina/trasporto.
        "Pomodori pelati scontati 400 g",
        "Detersivo liquido scontato 1 L",
        "Prodotto scontato dimostrativo",
        "Carta igienica in promozione scontata",
        "Buono sconto regalo dimostrativo",
        "Confezione regalo con buono sconto dimostrativo",
    ],
)
def test_discount_words_inside_product_names_stay_products(name):
    result = classify_entry_name(name)
    assert result.entry_type is EntryType.PRODUCT
    assert result.is_catalog_product


@pytest.mark.parametrize(
    "name",
    [
        "Servizi a richiesta",
        "Prestazioni varie",
        "Addebiti vari",
        "Altri addebiti e accrediti",
        "",
        "123456",
    ],
)
def test_uncertain_entries(name):
    assert classify_entry_name(name).entry_type is EntryType.UNCERTAIN


@pytest.mark.parametrize(
    "name",
    [
        # L'acqua come bene non diventa bolletta: servono pattern idrici
        # specifici, non la sola parola «acqua» o «naturale».
        "Acqua minerale naturale bottiglia 1 L",
        "Acqua depurata per laboratorio 5 L",
        # «Acquedotto» non all'inizio è il contesto d'uso di un componente.
        "Valvola in ottone per acquedotto",
        # Spedizione/trasporto/consegna come destinazione d'uso, non voce:
        # senza una parola di addebito (spese/costo/contributo/addebito)
        # legata alla prestazione, il nome resta un prodotto fisico.
        "Buste rinforzate per spedizione",
        "Sacchetti per trasporto alimenti",
        "Contenitore isotermico per trasporto alimenti 20 L",
        "Cinghia di trasporto per valigie dimostrativa",
        "Carrello per trasporto pacchi dimostrativo",
        "Scatole di cartone per spedizione 40x30 cm",
        "Nastro adesivo per imballo e spedizione",
        # «Bollo» da solo non è la voce fiscale «bollo su fattura»: qui è
        # parte di un timbro fisico (caso ambiguo lasciato a prodotto).
        "Timbro con bollo in gomma per ufficio",
        # Carburante come contenuto o contenitore, non fornitura autonoma.
        "Additivo per benzina confezione 250 ml",
        "Tanica benzina vuota 5 L",
        # Un «servizio» da tavola è un set fisico di oggetti.
        "Servizio di piatti in ceramica 18 pezzi",
        # La fascia energetica è un attributo del prodotto; F1/F2/F3 senza
        # contesto energetico non bastano.
        "Lampadina LED fascia energetica A plus",
        # Le parole servizio compaiono dopo il prodotto fisico principale.
        "Detergente liquido per pulizia pavimenti",
        "Kit manutenzione piscina dimostrativo",
        "Pomodori pelati interi 400 g",
        "Carta igienica due veli 10 rotoli",
        "Bruciatore a gas naturale dimostrativo",
    ],
)
def test_product_false_positives_stay_products(name):
    result = classify_entry_name(name)
    assert result.entry_type is EntryType.PRODUCT
    assert result.is_catalog_product


def test_specific_non_product_wins_over_generic_service_word():
    result = classify_entry_name("Documento integrativo servizi dimostrativi")
    assert result.entry_type is EntryType.FISCAL
    assert result.rule_id == "fiscal_tax_document"


def test_ui_and_energy_band_codes_are_classified_without_merging_names():
    names = [
        "Oneri perequazione UI1 acquedotto",
        "Oneri perequazione UI2 acquedotto",
        "Oneri perequazione UI3 acquedotto",
        "Energia dimostrativa fascia F1",
        "Energia dimostrativa fascia F2",
        "Energia dimostrativa fascia F3",
    ]
    results = [classify_entry_name(name) for name in names]

    assert all(result.entry_type is EntryType.UTILITY for result in results)
    assert len({result.normalized_name for result in results}) == len(names)
    assert [result.matched_pattern for result in results[:3]] == ["ui1", "ui2", "ui3"]
    assert [result.matched_pattern for result in results[3:]] == ["f1", "f2", "f3"]


def test_counts_include_every_class():
    counts = count_entry_types(
        [
            "Pomodori pelati interi 400 g",
            "Quota fissa acquedotto dimostrativo",
            "Servizi a richiesta",
        ]
    )
    assert set(counts) == set(EntryType)
    assert counts[EntryType.PRODUCT] == 1
    assert counts[EntryType.UTILITY] == 1
    assert counts[EntryType.UNCERTAIN] == 1
    assert counts[EntryType.FISCAL] == 0


def _load_report_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "product_entry_type_report.py"
    spec = importlib.util.spec_from_file_location("product_entry_type_report", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_report_script_reads_catalog_names_and_counts(tmp_path, capsys):
    report = _load_report_script()
    db_path = tmp_path / "catalogo-inventato.db"
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "CREATE TABLE products (id INTEGER PRIMARY KEY, nome_canonico TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO products (nome_canonico) VALUES (?)",
            [
                ("Pomodori pelati interi 400 g",),
                ("Quota fissa acquedotto dimostrativo",),
                ("Documento integrativo servizi dimostrativi",),
                ("Servizi a richiesta",),
            ],
        )

    assert report.read_catalog_names(db_path) == [
        "Documento integrativo servizi dimostrativi",
        "Pomodori pelati interi 400 g",
        "Quota fissa acquedotto dimostrativo",
        "Servizi a richiesta",
    ]
    assert report.main(["--db", str(db_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 4
    assert payload["counts"] == {
        "prodotto": 1,
        "utenza": 1,
        "servizio": 0,
        "fiscale": 1,
        "spesa_accessoria": 0,
        "dubbio": 1,
    }


def test_report_script_missing_database_is_a_clean_error(tmp_path, capsys):
    report = _load_report_script()
    missing = tmp_path / "assente.db"

    assert report.main(["--db", str(missing)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Database locale non trovato" in captured.err
    assert not missing.exists()
