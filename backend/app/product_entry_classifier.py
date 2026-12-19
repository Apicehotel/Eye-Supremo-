"""Classificazione deterministica del tipo di voce da un nome/descrittore.

Questo modulo risponde a una domanda diversa dall'identità prodotto: la riga
descrive un prodotto da catalogo oppure un valore che deve restare visibile
soltanto nelle viste fornitore/spesa (utenza, servizio autonomo, scrittura
fiscale o spesa accessoria)?

Principi:

- le descrizioni originali non vengono mai modificate;
- i pattern sono espliciti, ordinati e versionati;
- vince sempre la regola non-prodotto più specifica, nell'ordine dichiarato;
- se nessun pattern non-prodotto (o di ambiguità esplicita) corrisponde, la
  voce è ``prodotto``: il classificatore non deve inventare esclusioni;
- il risultato conserva il nome normalizzato per intero. In particolare,
  componenti tariffarie come UI1/UI2/UI3 e fasce F1/F2/F3 restano distinte:
  classificarle tutte come utenze non le fonde e non cancella differenze.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum

from .normalization import normalize_text


ENTRY_TYPE_PATTERN_VERSION = "entry-type-patterns-v3"


class EntryType(str, Enum):
    """Tipi di voce riconosciuti dal classificatore."""

    PRODUCT = "prodotto"
    UTILITY = "utenza"
    SERVICE = "servizio"
    FISCAL = "fiscale"
    ANCILLARY_EXPENSE = "spesa_accessoria"
    UNCERTAIN = "dubbio"


@dataclass(frozen=True)
class EntryClassification:
    """Esito spiegabile della classificazione di un singolo nome."""

    original_name: str
    normalized_name: str
    entry_type: EntryType
    rule_id: str
    matched_pattern: str | None
    pattern_version: str = ENTRY_TYPE_PATTERN_VERSION

    @property
    def is_catalog_product(self) -> bool:
        return self.entry_type is EntryType.PRODUCT

    def to_dict(self) -> dict[str, str | None]:
        return {
            "name": self.original_name,
            "normalized_name": self.normalized_name,
            "entry_type": self.entry_type.value,
            "rule_id": self.rule_id,
            "matched_pattern": self.matched_pattern,
            "pattern_version": self.pattern_version,
        }


@dataclass(frozen=True)
class _PhraseRule:
    rule_id: str
    entry_type: EntryType
    phrases: tuple[str, ...]


def _contains_phrase(text: str, phrase: str) -> bool:
    return f" {phrase} " in f" {text} "


def _first_match(text: str, phrases: tuple[str, ...]) -> str | None:
    for phrase in phrases:
        if _contains_phrase(text, phrase):
            return phrase
    return None


def _apply_phrase_rules(
    original: str,
    text: str,
    rules: tuple[_PhraseRule, ...],
) -> EntryClassification | None:
    for rule in rules:
        matched = _first_match(text, rule.phrases)
        if matched is not None:
            return EntryClassification(
                original_name=original,
                normalized_name=text,
                entry_type=rule.entry_type,
                rule_id=rule.rule_id,
                matched_pattern=matched,
            )
    return None


# Nomi che non identificano una prestazione o un bene specifico. Sono pattern
# espliciti di ambiguità: non vengono promossi a prodotto dal fail-safe.
_EXACT_UNCERTAIN_NAMES = {
    "",
    "addebiti",
    "addebiti vari",
    "altri addebiti",
    "altri addebiti e accrediti",
    "articoli vari",
    "articolo generico",
    "descrizione generica",
    "non specificato",
    "prestazioni varie",
    "prodotti vari",
    "servizi a richiesta",
    "servizi generici",
    "servizi vari",
    "servizio generico",
    "varie",
    "voce generica",
}
_GENERIC_ONLY_TOKENS = {
    "a",
    "accrediti",
    "accredito",
    "addebiti",
    "addebito",
    "altre",
    "altri",
    "altro",
    "generica",
    "generici",
    "generico",
    "prestazione",
    "prestazioni",
    "richiesta",
    "servizi",
    "servizio",
    "vari",
    "varia",
    "varie",
    "vario",
    "voce",
    "voci",
}

# Un «servizio di piatti/bicchieri/posate» è un set fisico da tavola, non una
# prestazione: questa guardia precede le regole sui servizi.
_PHYSICAL_SERVICE_SET_PHRASES = (
    "servizio da tavola",
    "servizio di bicchieri",
    "servizio di calici",
    "servizio di pentole",
    "servizio di piatti",
    "servizio di posate",
    "servizio di tazze",
)

_FISCAL_RULES = (
    _PhraseRule(
        "fiscal_tax_document",
        EntryType.FISCAL,
        (
            "documento integrativo",
            "documento di integrazione",
            "autofattura",
            "reverse charge",
            "split payment",
        ),
    ),
    _PhraseRule(
        "fiscal_tax_charge",
        EntryType.FISCAL,
        (
            "imposta di bollo",
            "imposta di registro",
            "imposta sostitutiva",
            "imposte di bollo",
            "imposte e tasse",
            "marca da bollo",
            "bollo su fattura",
            "bollo in fattura",
            "iva a debito",
            "iva a credito",
        ),
    ),
)

_ANCILLARY_RULES = (
    _PhraseRule(
        "ancillary_collection_and_bank_fees",
        EntryType.ANCILLARY_EXPENSE,
        (
            "spese incasso",
            "spese di incasso",
            "spesa incasso",
            "spese bancarie",
            "spese di tenuta conto",
            "spese tenuta conto",
            "commissioni bancarie",
            "commissioni pos",
            "commissioni di incasso",
            "spese amministrative",
            "diritti amministrativi",
            "diritti di segreteria",
            "diritti di istruttoria",
            "spese di istruttoria",
            "spese gestione pratica",
            "spese postali",
        ),
    ),
    _PhraseRule(
        "ancillary_late_payment",
        EntryType.ANCILLARY_EXPENSE,
        (
            "interessi di mora",
            "interessi moratori",
            "indennita di mora",
            "spese di sollecito",
        ),
    ),
    _PhraseRule(
        "ancillary_toll",
        EntryType.ANCILLARY_EXPENSE,
        (
            "pedaggio autostradale",
            "pedaggi autostradali",
            "pedaggio",
            "pedaggi",
        ),
    ),
    # Sconti, abbuoni, storni e arrotondamenti come VOCI autonome di fattura
    # sono rettifiche commerciali del prezzo: valori (spesso negativi) che
    # devono restare nella scheda fornitore, non prodotti da catalogo.
    # La classe è «spesa_accessoria» e non «fiscale»: non sono imposte,
    # bolli o documenti fiscali (autofatture/documenti integrativi restano
    # «fiscale»), ma aggiustamenti di valore della stessa famiglia degli
    # oneri accessori. Qui stanno solo le forme qualificate («sconto in
    # fattura», «storno addebito»…): la parola nuda è gestita dalla regola
    # ancorata all'inizio del nome (_PRICE_ADJUSTMENT_HEADS), così un bene
    # che contiene «sconto» nel mezzo («buono sconto», promozioni) o
    # l'aggettivo «scontato» non viene escluso per errore.
    _PhraseRule(
        "ancillary_price_adjustment",
        EntryType.ANCILLARY_EXPENSE,
        (
            "sconto in fattura",
            "sconto su fattura",
            "sconto incondizionato",
            "sconto commerciale",
            "sconto cassa",
            "sconto merce",
            "sconto cliente",
            "sconto fornitore",
            "sconto applicato",
            "sconti in fattura",
            "sconti su fattura",
            "sconti commerciali",
            "abbuono in fattura",
            "abbuono su fattura",
            "abbuono commerciale",
            "abbuono cliente",
            "abbuono fornitore",
            "storno fattura",
            "storno su fattura",
            "storno addebito",
            "storno spese",
            "storno operazione",
            "arrotondamento attivo",
            "arrotondamento passivo",
            "arrotondamento in fattura",
            "arrotondamento su fattura",
            "arrotondamento sconto",
        ),
    ),
)

_UTILITY_PHRASE_RULES = (
    _PhraseRule(
        "utility_equalization_and_system_charges",
        EntryType.UTILITY,
        (
            "oneri perequazione",
            "oneri di sistema",
            "oneri sistema",
            "oneri di gradualita e modulazione",
            "componente perequazione",
        ),
    ),
    _PhraseRule(
        "utility_energy_and_gas_supply",
        EntryType.UTILITY,
        (
            "spesa per la materia energia",
            "spesa per la materia gas",
            "spesa per l energia",
            "spesa per il gas",
            "materia energia",
            "materia gas",
            "energia attiva",
            "energia reattiva",
            "energia elettrica",
            "fornitura energia elettrica",
            "fornitura gas naturale",
            "fornitura di energia",
            "fornitura di gas",
            "componente approvvigionamento",
            "componente commercializzazione",
            "componente materia",
            "commercializzazione al dettaglio",
            "dispacciamento",
            "potenza impegnata",
            "potenza disponibile",
            "consumo energia",
            "consumo gas",
        ),
    ),
    _PhraseRule(
        "utility_water_network",
        EntryType.UTILITY,
        (
            "servizio idrico integrato",
            "servizio idrico",
            "tariffa acqua",
            "tariffa acquedotto",
            "tariffa fognatura",
            "tariffa depurazione",
            "quota acquedotto",
            "quota fognatura",
            "quota depurazione",
            "consumo acqua potabile",
            "canone acqua",
            "canone acquedotto",
        ),
    ),
    _PhraseRule(
        "utility_fixed_and_meter_charges",
        EntryType.UTILITY,
        (
            "quota fissa",
            "quota consumo",
            "quota energia",
            "quota potenza",
            "quota variabile",
            "canone di misura",
            "canone contatore",
        ),
    ),
)

_SERVICE_PHRASE_RULES = (
    _PhraseRule(
        "service_rental_and_subscription",
        EntryType.SERVICE,
        (
            "canone di noleggio",
            "canone di locazione",
            "canone di assistenza",
            "canone di manutenzione",
            "canone software",
            "canone annuale",
            "canone annuo",
            "canone mensile",
        ),
    ),
    # Gli addebiti per trasporto/consegna/spedizione sono il prezzo della
    # prestazione di trasporto, quindi «servizio» come già «costo di
    # trasporto»/«costi di consegna»: la famiglia «spesa_accessoria» resta
    # per gli oneri finanziari/amministrativi (incasso, banca, mora,
    # pedaggi). Servono però le parole di addebito («spese», «costo»,
    # «contributo», «addebito») legate alla prestazione: il solo
    # «trasporto»/«consegna»/«spedizione» in un nome di prodotto fisico
    # (contenitore per trasporto alimenti, scatole per spedizione) non basta.
    _PhraseRule(
        "service_delivery_and_transport",
        EntryType.SERVICE,
        (
            "servizio di consegna",
            "servizio consegna",
            "servizio di trasporto",
            "servizio trasporto",
            "contributo spese di trasporto",
            "contributo spese di consegna",
            "contributo spese di spedizione",
            "contributo spese trasporto",
            "contributo spese consegna",
            "contributo spese spedizione",
            "spese di trasporto",
            "spese trasporto",
            "spese di consegna",
            "spese consegna",
            "spese di spedizione",
            "spese spedizione",
            "costo di consegna",
            "costi di consegna",
            "costo consegna",
            "costo di trasporto",
            "costi di trasporto",
            "costo trasporto",
            "costo di spedizione",
            "costo spedizione",
            "addebito per trasporto",
            "addebito trasporto",
            "addebito per consegna",
            "addebito consegna",
            "addebito per spedizione",
            "addebito spedizione",
            "consegna a domicilio",
            "trasporto merci",
            "spedizione a domicilio",
        ),
    ),
    _PhraseRule(
        "service_named_work",
        EntryType.SERVICE,
        (
            "servizio di assistenza",
            "servizio di consulenza",
            "servizio di installazione",
            "servizio di lavanderia",
            "servizio di manutenzione",
            "servizio di pulizia",
            "servizio lavanderia",
            "servizio pulizia",
            "intervento di assistenza",
            "intervento di installazione",
            "intervento di manutenzione",
            "manutenzione ordinaria",
            "manutenzione programmata",
            "manutenzione straordinaria",
            "pulizia locali",
            "smaltimento rifiuti",
            "lavanderia industriale",
        ),
    ),
)

# Voci di rettifica del prezzo ancorate all'inizio del nome: una riga che
# INIZIA con «sconto»/«abbuono»/«storno»/«arrotondamento» è la rettifica
# stessa («Sconto 5%», «Abbuono», «Storno fattura»), non un bene. La forma
# aggettivale («prodotto scontato») e la parola nel mezzo del nome non
# bastano: restano prodotto, come per le guardie carburante/trasporto.
_PRICE_ADJUSTMENT_HEADS = {
    "abbuoni",
    "abbuono",
    "arrotondamenti",
    "arrotondamento",
    "sconti",
    "sconto",
    "storni",
    "storno",
}
_UTILITY_NETWORK_HEADS = {"acquedotto", "depurazione", "fognatura"}
_UTILITY_CONTEXT_TOKENS = {
    "acquedotto",
    "componente",
    "depurazione",
    "fognatura",
    "oneri",
    "perequazione",
    "quota",
    "tariffa",
}
_ENERGY_BAND_TOKENS = {"f1", "f2", "f3"}
_FUEL_HEADS = {"benzina", "carburante", "diesel", "gasolio", "gpl", "metano"}
_SERVICE_HEADS = {
    "abbonamento",
    "assistenza",
    "autobus",
    "canone",
    "consegna",
    "consegne",
    "consulenza",
    "corriere",
    "corrieri",
    "installazione",
    "intervento",
    "lavanderia",
    "manodopera",
    "manutenzione",
    "noleggio",
    "prestazione",
    "prestazioni",
    "pullman",
    "servizi",
    "servizio",
    "smaltimento",
    "spedizione",
    "spedizioni",
    "trasporto",
    "trasporti",
}


def _uncertain_result(original: str, text: str, rule_id: str, matched: str | None) -> EntryClassification:
    return EntryClassification(
        original_name=original,
        normalized_name=text,
        entry_type=EntryType.UNCERTAIN,
        rule_id=rule_id,
        matched_pattern=matched,
    )


def _utility_result(original: str, text: str, rule_id: str, matched: str) -> EntryClassification:
    return EntryClassification(
        original_name=original,
        normalized_name=text,
        entry_type=EntryType.UTILITY,
        rule_id=rule_id,
        matched_pattern=matched,
    )


def _service_result(original: str, text: str, rule_id: str, matched: str) -> EntryClassification:
    return EntryClassification(
        original_name=original,
        normalized_name=text,
        entry_type=EntryType.SERVICE,
        rule_id=rule_id,
        matched_pattern=matched,
    )


def classify_entry_name(name: str | None) -> EntryClassification:
    """Classifica un nome in modo deterministico e spiegabile.

    L'ordine è parte del contratto: ambiguità esplicita, fiscale, spese
    accessorie, utenze, servizi, infine prodotto come fail-safe.
    """

    original = "" if name is None else str(name)
    text = normalize_text(original)
    tokens = text.split()
    token_set = set(tokens)

    if not text or all(token.isdigit() for token in tokens):
        return _uncertain_result(original, text, "uncertain_empty_or_code_only", None)
    if text in _EXACT_UNCERTAIN_NAMES:
        return _uncertain_result(original, text, "uncertain_generic_exact", text)
    if token_set and token_set <= _GENERIC_ONLY_TOKENS:
        return _uncertain_result(original, text, "uncertain_generic_tokens", text)

    physical_set = _first_match(text, _PHYSICAL_SERVICE_SET_PHRASES)
    if physical_set is not None:
        return EntryClassification(
            original_name=original,
            normalized_name=text,
            entry_type=EntryType.PRODUCT,
            rule_id="product_physical_tableware_set",
            matched_pattern=physical_set,
        )

    result = _apply_phrase_rules(original, text, _FISCAL_RULES)
    if result is not None:
        return result
    if "imposte" in token_set or text == "imposta":
        return EntryClassification(
            original_name=original,
            normalized_name=text,
            entry_type=EntryType.FISCAL,
            rule_id="fiscal_tax_generic",
            matched_pattern="imposte" if "imposte" in token_set else "imposta",
        )

    result = _apply_phrase_rules(original, text, _ANCILLARY_RULES)
    if result is not None:
        return result

    # Rettifiche di prezzo come voce autonoma, ancorate all'inizio del nome
    # (stessa guardia dei carburanti): «Sconto 5%» è una rettifica, mentre
    # «Detersivo scontato 1 L» resta un prodotto fisico.
    if tokens and tokens[0] in _PRICE_ADJUSTMENT_HEADS:
        return EntryClassification(
            original_name=original,
            normalized_name=text,
            entry_type=EntryType.ANCILLARY_EXPENSE,
            rule_id="ancillary_price_adjustment_head",
            matched_pattern=tokens[0],
        )

    # I codici specifici precedono le frasi generiche di bolletta: spiegano
    # meglio la voce e restano visibili nel risultato.
    # Codici componente gas: da soli sono troppo brevi per essere una regola,
    # ma con il contesto approvvigionamento/componente/gas sono specifici.
    component_codes = token_set & {"ccr", "cmem"}
    if component_codes and token_set & {"approvvigionamento", "componente", "gas"}:
        return _utility_result(
            original,
            text,
            "utility_gas_component_code",
            sorted(component_codes)[0],
        )

    # UI1/UI2/UI3 sono componenti distinte della stessa bolletta. La regola le
    # classifica soltanto: non rimuove il codice né le equipara tra loro.
    ui_codes = token_set & {"ui1", "ui2", "ui3"}
    if ui_codes and token_set & _UTILITY_CONTEXT_TOKENS:
        return _utility_result(original, text, "utility_ui_component", sorted(ui_codes)[0])

    # Anche le fasce orarie F1/F2/F3 restano distinte; serve un contesto
    # energetico esplicito, perché «fascia energetica A» è un attributo di
    # prodotto e non una componente di bolletta.
    band_codes = token_set & _ENERGY_BAND_TOKENS
    if band_codes and token_set & {"energia", "elettrica", "elettrico"}:
        return _utility_result(original, text, "utility_energy_band", sorted(band_codes)[0])

    result = _apply_phrase_rules(original, text, _UTILITY_PHRASE_RULES)
    if result is not None:
        return result

    if tokens and tokens[0] in _UTILITY_NETWORK_HEADS:
        return _utility_result(original, text, "utility_network_head", tokens[0])
    if len(tokens) >= 2 and tokens[0] in {"ui", "ui1", "ui2", "ui3"} and tokens[1] in _UTILITY_NETWORK_HEADS:
        return _utility_result(original, text, "utility_network_head", " ".join(tokens[:2]))

    # Carburante come voce autonoma/fornitura. La regola è ancorata all'inizio:
    # «additivo per benzina» e «tanica benzina vuota» restano prodotti fisici.
    if tokens and tokens[0] in _FUEL_HEADS:
        return _utility_result(original, text, "utility_fuel_head", tokens[0])
    if text == "gas naturale" or text.startswith("gas naturale "):
        return _utility_result(original, text, "utility_natural_gas_supply", "gas naturale")

    result = _apply_phrase_rules(original, text, _SERVICE_PHRASE_RULES)
    if result is not None:
        return result

    if "pasti" in token_set and token_set & {"hb", "hotel"}:
        return _service_result(original, text, "service_hotel_meals", "pasti")

    if tokens and tokens[0] in _SERVICE_HEADS:
        return _service_result(original, text, "service_head", tokens[0])
    if text == "canone":
        return _service_result(original, text, "service_canone_bare", text)

    return EntryClassification(
        original_name=original,
        normalized_name=text,
        entry_type=EntryType.PRODUCT,
        rule_id="product_no_non_product_pattern",
        matched_pattern=None,
    )


# Alias con nome orientato al dominio esistente.
classify_product_entry = classify_entry_name


def classify_entry_names(names: list[str | None] | tuple[str | None, ...]) -> list[EntryClassification]:
    """Classifica una sequenza preservando ordine e duplicati."""

    return [classify_entry_name(name) for name in names]


def count_entry_types(names: list[str | None] | tuple[str | None, ...]) -> Counter[EntryType]:
    """Conteggi per tipo, con tutte le classi presenti anche a zero."""

    counts = Counter(classify_entry_name(name).entry_type for name in names)
    return Counter({entry_type: counts.get(entry_type, 0) for entry_type in EntryType})


__all__ = [
    "ENTRY_TYPE_PATTERN_VERSION",
    "EntryClassification",
    "EntryType",
    "classify_entry_name",
    "classify_entry_names",
    "classify_product_entry",
    "count_entry_types",
]
