"""Parità statica tra classificatore locale e contratto centrale tipo voce.

La parità comportamentale SQL↔Python è provata dal test Deno/PostgreSQL
`supabase/tests/central_entry_type_test.ts` (campione di nomi inventati
con esiti generati da questo classificatore). Qui si prova in CI Python
che la migrazione centrale dichiara la stessa versione dei pattern e
trascrive TUTTE le frasi/heads/insiemi del classificatore locale: se una
regola v3 cambia in Python senza aggiornare la migrazione, questo test
fallisce.
"""

from __future__ import annotations

import re
from pathlib import Path

from app import product_entry_classifier as classifier

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261219120000_central_entry_type.sql"
)


def _migration_text() -> str:
    return _MIGRATION.read_text(encoding="utf-8")


def test_migration_declares_same_pattern_version_and_basis():
    text = _migration_text()
    assert classifier.ENTRY_TYPE_PATTERN_VERSION in text
    assert "central_calculated" in text
    assert "eye_central_entry_type" in text


def test_migration_transcribes_every_phrase_and_head():
    text = _migration_text()
    missing: list[str] = []
    rule_sets = (
        classifier._FISCAL_RULES
        + classifier._ANCILLARY_RULES
        + classifier._UTILITY_PHRASE_RULES
        + classifier._SERVICE_PHRASE_RULES
    )
    for rule in rule_sets:
        if f"'{rule.rule_id}'" not in text:
            missing.append(f"rule:{rule.rule_id}")
        for phrase in rule.phrases:
            if f"'{phrase}'" not in text:
                missing.append(f"phrase:{phrase}")
    for phrase in classifier._PHYSICAL_SERVICE_SET_PHRASES:
        if f"'{phrase}'" not in text:
            missing.append(f"physical:{phrase}")
    for name in classifier._EXACT_UNCERTAIN_NAMES:
        if name and f"'{name}'" not in text:
            missing.append(f"exact:{name}")
    for token in classifier._GENERIC_ONLY_TOKENS:
        if f"'{token}'" not in text:
            missing.append(f"generic:{token}")
    for head in (
        classifier._PRICE_ADJUSTMENT_HEADS
        | classifier._UTILITY_NETWORK_HEADS
        | classifier._UTILITY_CONTEXT_TOKENS
        | classifier._ENERGY_BAND_TOKENS
        | classifier._FUEL_HEADS
        | classifier._SERVICE_HEADS
    ):
        if f"'{head}'" not in text:
            missing.append(f"head:{head}")
    assert not missing, f"Regole non trascritte nella migrazione centrale: {missing}"


def test_migration_covers_every_rule_id_of_the_classifier():
    text = _migration_text()
    rule_ids = set(re.findall(r"rule_id=\"([a-z0-9_]+)\"", Path(classifier.__file__).read_text(encoding="utf-8")))
    rule_ids |= {rule.rule_id for rule in (
        classifier._FISCAL_RULES
        + classifier._ANCILLARY_RULES
        + classifier._UTILITY_PHRASE_RULES
        + classifier._SERVICE_PHRASE_RULES
    )}
    missing = sorted(r for r in rule_ids if f"'{r}'" not in text)
    assert not missing, f"rule_id non presenti nella migrazione: {missing}"
