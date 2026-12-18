"""Slice «Nomi e valori» — formato/confezione, nome canonico proposto, EAN.

Soli dati inventati. Le tre garanzie dello slice:

- il formato è estratto in modo deterministico con evidenza testuale e ciò
  che non è nel nome resta «mancante» (mai inventato);
- il nome canonico è solo una PROPOSTA nelle evidenze del sistema identità
  di Fase 1: mai applicato in automatico, mai una fusione;
- un GTIN è evidenza forte solo con checksum valido.
"""
import json
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.models import Invoice, InvoiceRow, Product, ProductReviewItem, Supplier
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_matching import extract_attributes, rebuild_product_candidates
from app.product_name_proposals import (
    build_canonical_name_proposal,
    extract_pack_format,
    gtin_evidence,
    valid_gtin,
)

VALID_GTIN = "4006381333931"  # esempio didattico con checksum valido
INVALID_GTIN = "4006381333932"  # stessa base, cifra di controllo errata


# ---------------------------------------------------------------- formato


def test_pack_format_content_and_pack_with_evidence():
    fmt = extract_pack_format("SUCCO INVENTATO ARANCIA 33 CL X24")
    assert fmt.status == "estratto"
    assert fmt.content_quantity == Decimal("330")
    assert fmt.content_unit == "ml"
    assert fmt.content_evidence == "33 CL"
    assert fmt.pack_count == 24
    assert fmt.pack_evidence == "X24"


def test_pack_format_x24_is_pack_not_content_trap():
    # «24x33 cl»: 24 sono i pezzi, 33 cl il contenuto di ciascuno.
    fmt = extract_pack_format("BIBITA INVENTATA 24X33 CL")
    assert fmt.pack_count == 24
    assert fmt.pack_evidence == "24X"
    assert fmt.content_quantity == Decimal("330")
    assert fmt.content_unit == "ml"
    assert fmt.content_evidence == "33 CL"


def test_pack_format_glued_content_and_count():
    fmt = extract_pack_format("SAPONETTA INVENTATA 18GR X320P")
    assert fmt.content_quantity == Decimal("18")
    assert fmt.content_unit == "g"
    assert fmt.pack_count == 320


def test_pack_format_content_only_pack_missing_not_invented():
    fmt = extract_pack_format("DETERSIVO INVENTATO PAVIMENTI 5 KG")
    assert fmt.status == "parziale"
    assert fmt.content_quantity == Decimal("5000")
    assert fmt.content_status == "estratto"
    assert fmt.pack_count is None
    assert fmt.pack_status == "mancante"
    assert fmt.pack_evidence is None


def test_pack_format_numbers_that_are_not_format():
    # Numeri senza unità di peso/volume né marcatori di confezione: nulla.
    fmt = extract_pack_format("CARTA INVENTATA 10 ROTOLI 200 STRAPPI")
    assert fmt.status == "mancante"
    assert fmt.content_quantity is None
    assert fmt.pack_count is None


def test_pack_format_dimensions_are_not_a_pack():
    # «10x20» sono dimensioni, non pezzi×contenuto.
    fmt = extract_pack_format("PELLICOLA INVENTATA 10X20 CM")
    assert fmt.status == "mancante"
    assert fmt.pack_count is None


def test_pack_format_number_in_a_code_is_not_format():
    fmt = extract_pack_format("ART 12345 SAPONE INVENTATO MANI")
    assert fmt.status == "mancante"


def test_pack_format_pack_declared_in_words():
    fmt = extract_pack_format("CONFEZIONE DA 12 BOMBONIERE INVENTATE")
    assert fmt.pack_count == 12
    assert fmt.pack_evidence == "CONFEZIONE DA 12"
    assert fmt.content_quantity is None


def test_pack_format_pack_word_with_weight_is_content_not_count():
    # «scatola 500 g»: 500 è un peso, non il numero di pezzi.
    fmt = extract_pack_format("SCATOLA 500 G PASTA INVENTATA")
    assert fmt.content_quantity == Decimal("500")
    assert fmt.pack_count is None


def test_pack_format_standalone_x_without_content():
    fmt = extract_pack_format("ACQUA INVENTATA MINERALE X24")
    assert fmt.pack_count == 24
    assert fmt.pack_evidence == "X24"


def test_pack_format_weight_in_supplier_like_prefix_not_misread():
    # Il «2000» è un numero libero (modello/anno): non è contenuto né pezzi.
    fmt = extract_pack_format("SERIE 2000 BEVANDA INVENTATA 50 CL")
    assert fmt.content_quantity == Decimal("500")
    assert fmt.pack_count is None


# ------------------------------------------------------- nome canonico


def test_canonical_proposal_cleans_codes_listino_and_format():
    proposal = build_canonical_name_proposal(
        "A513-77199580 CREMA INVENTATA SPALMABILE PLA BUC G3000X2"
    )
    assert proposal.status == "proposta"
    assert proposal.name == "crema inventata spalmabile 3 kg ×2"
    assert proposal.removed_codes == ("a513", "77199580")
    assert set(proposal.removed_listino) == {"pla", "buc"}
    assert proposal.automatic_application is False


def test_canonical_proposal_expands_known_abbreviations():
    proposal = build_canonical_name_proposal("MOZZ INVENTATA 125 G")
    assert proposal.name == "mozzarella inventata 125 g"


def test_canonical_proposal_keeps_discriminants_distinct():
    fondente = build_canonical_name_proposal("CIOCCOLATO INVENTATO FONDENTE 100 G")
    latte = build_canonical_name_proposal("CIOCCOLATO INVENTATO LATTE 100 G")
    assert fondente.name != latte.name
    # Codici tariffa e modelli corti non sono codici da listino: restano.
    ui = build_canonical_name_proposal("ACQUA INVENTATA UI1 75 CL")
    assert "ui1" in ui.name.split()
    chic = build_canonical_name_proposal("MERENDINA 3CHIC CREMA PZ 80")
    assert "3chic" in chic.name.split()


def test_canonical_proposal_format_variants_stay_distinct():
    one = build_canonical_name_proposal("PANNA INVENTATA FRESCA 1 L")
    two = build_canonical_name_proposal("PANNA INVENTATA FRESCA 2 L")
    assert one.name != two.name
    assert one.name.endswith("1 l")
    assert two.name.endswith("2 l")


def test_canonical_proposal_brand_prepended_only_if_absent():
    with_brand = build_canonical_name_proposal(
        "LATTE INVENTATO UHT 1 L", brand="Grifo Inventato"
    )
    assert with_brand.name.startswith("grifo inventato ")
    already = build_canonical_name_proposal(
        "GRIFO INVENTATO LATTE UHT 1 L", brand="Grifo Inventato"
    )
    assert already.name == with_brand.name


def test_canonical_proposal_is_stable_and_idempotent():
    samples = [
        "SUCCO INVENTATO ARANCIA 33 CL X24",
        "BIBITA INVENTATA 24X33 CL",
        "DETERSIVO INVENTATO PAVIMENTI 5 KG",
        "CONFEZIONE DA 12 BOMBONIERE INVENTATE",
        "ACQUA INVENTATA MINERALE X24",
        "SAPONETTA INVENTATA 18GR X320P",
        "MOZZ INVENTATA 125 G",
        "LATTE INVENTATO UHT INTERO 1LT EDGE",
        "CREMA INVENTATA A513-77199580 PLA BUC G3000X2",
    ]
    for sample in samples:
        first = build_canonical_name_proposal(sample)
        assert first.status == "proposta"
        second = build_canonical_name_proposal(first.name)
        assert second.name == first.name, sample
        assert build_canonical_name_proposal(sample).name == first.name


def test_canonical_proposal_not_proposable_without_core():
    proposal = build_canonical_name_proposal("12345678 500 G")
    assert proposal.status == "non_proponibile"
    assert proposal.name is None


# ------------------------------------------------------------------ GTIN


def test_gtin_valid_checksum_is_strong_evidence():
    assert valid_gtin(VALID_GTIN) == VALID_GTIN
    evidence = gtin_evidence(f"CREMA INVENTATA {VALID_GTIN} FINE")
    assert evidence == (
        {
            "value": VALID_GTIN,
            "source": "descrizione",
            "text": VALID_GTIN,
            "checksum_valid": True,
            "strength": "forte",
        },
    )


def test_gtin_invalid_checksum_is_not_evidence():
    assert valid_gtin(INVALID_GTIN) is None
    assert gtin_evidence(f"CREMA INVENTATA {INVALID_GTIN} FINE") == ()
    # Nemmeno da codice prodotto/fornitore: resta un codice ordinario.
    assert gtin_evidence("CREMA", product_code=INVALID_GTIN) == ()
    assert gtin_evidence("CREMA", supplier_code=INVALID_GTIN) == ()


def test_gtin_evidence_sources_are_declared():
    evidence = gtin_evidence("CREMA INVENTATA", product_code=VALID_GTIN)
    assert evidence[0]["source"] == "codice_prodotto"
    evidence = gtin_evidence("CREMA INVENTATA", supplier_code=VALID_GTIN)
    assert evidence[0]["source"] == "codice_fornitore"


# ------------------------------------------------- integrazione Fase 1


def test_attributes_evidence_carries_format_gtin_and_proposal():
    attrs = extract_attributes(
        "Succo inventato fragola 20 cl x 12",
        brand="Marca Test",
        product_code=VALID_GTIN,
    )
    evidence = attrs.evidence()
    assert evidence["pack_format"]["content_evidence"] == "20 cl"
    assert evidence["pack_format"]["pack_count"] == 12
    assert evidence["ean_evidence"][0]["value"] == VALID_GTIN
    proposal = evidence["canonical_name_proposal"]
    assert proposal["status"] == "proposta"
    assert proposal["automatic_application"] is False
    assert proposal["name"] == "marca test succo inventato fragola 200 ml ×12"


def test_attributes_invalid_gtin_like_supplier_code_has_no_ean_evidence():
    attrs = extract_attributes(
        "Succo inventato fragola 20 cl", supplier_code=INVALID_GTIN
    )
    assert attrs.ean is None
    assert attrs.evidence()["ean_evidence"] == []


def test_proposal_flows_into_review_queue_evidence_without_applying(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato")
    db.add(supplier)
    db.flush()
    product = Product(
        nome_canonico="Succo Marca Inventata fragola 200 ml x 1",
        nome_normalizzato=normalize_text("Succo Marca Inventata fragola 200 ml x 1"),
        status="active",
        identity_state="confirmed",
        source="manual",
        marca="Marca Inventata",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=1,
    )
    db.add(product)
    db.flush()
    invoice = Invoice(
        supplier_id=supplier.id,
        numero="TEST-PROP-1",
        data=date(2026, 1, 10),
        imponibile=Decimal("20.00"),
        iva=Decimal("0"),
        totale=Decimal("20.00"),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        descrizione_originale="Succo Marca Inventata fragola 20 cl x 12",
        descrizione_normalizzata=normalize_text(
            "Succo Marca Inventata fragola 20 cl x 12"
        ),
        quantita=Decimal("1"),
        unita_originale="PZ",
        unita_normalizzata="pz",
        prezzo_unitario=Decimal("20.00"),
        totale_riga=Decimal("20.00"),
        confidence=Decimal("1"),
    )
    db.add(row)
    db.commit()

    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(row)

    # La proposta vive nelle evidenze del caso «Da verificare»; in shadow
    # non applica nulla e non fonde: la riga resta senza prodotto.
    assert row.product_id is None
    item = db.scalar(select(ProductReviewItem))
    assert item is not None
    evidence = json.loads(item.reasons_json or "{}")
    source_attributes = evidence["source_attributes"]
    assert source_attributes["pack_format"]["pack_count"] == 12
    assert source_attributes["pack_format"]["content_evidence"] == "20 cl"
    proposal = source_attributes["canonical_name_proposal"]
    assert proposal["status"] == "proposta"
    assert proposal["automatic_application"] is False
    assert proposal["name"].endswith("200 ml ×12")
