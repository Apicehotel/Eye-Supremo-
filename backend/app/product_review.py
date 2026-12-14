"""Coda decisionale identità prodotti (Fase 1, PR 3).

Le decisioni umane sono transazionali, idempotenti e reversibili. Il
servizio non fonde prodotti canonici: assegna un cluster a un prodotto
esistente/nuovo, registra varianti/diversi oppure rimanda il caso.

Semantica feature flag:
- ``off``: nessuna decisione/undo/creazione è consentita;
- ``shadow``: alias, match confermati, relazioni e cronologia vengono
  registrati, ma ``invoice_rows.product_id`` e i gruppi JSON legacy non
  vengono riempiti/aggiornati, così ricerca/report restano invariati;
- ``on``: le decisioni confermate riempiono anche ``product_id`` (solo
  dove non esiste un collegamento protetto) e aggiornano il dual-write
  ``settings.product_groups``. L'integrazione completa in ricerca/report/
  catalogo/ordini resta la PR 4.
"""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    ProductTracking,
    Supplier,
)
from .normalization import normalize_text
from .product_identity import (
    ensure_alias_identity_fields,
    ensure_product_identity_fields,
    get_product_identity_mode,
    identity_write_lock,
    record_decision,
    set_product_identity_mode,
)
from .product_matching import _cluster_key, _matcher_filled, _matcher_owned, _row_attributes
from .product_recognition import set_user_groups

REVIEW_ALGORITHM_VERSION = "review-v1"
ACTIONS = {"same", "assign", "create", "variants", "different", "snooze"}
DECISION_ACTIONS = {
    "same": "confirm_same",
    "assign": "assign_cluster",
    "create": "create_product_assign",
    "variants": "mark_variants",
    "different": "mark_different",
    "snooze": "snooze",
}
UNDOABLE_ACTIONS = set(DECISION_ACTIONS.values()) | {"create_product"}


def _identity_write_lock(db: Session):
    """Lock identità condiviso anche col matcher; stato ricaricato da DB."""

    return identity_write_lock(db, expire=True)


class ReviewError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **details: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value == value.to_integral() else str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_json(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _money(value: Any) -> float:
    return round(float(value or 0), 2)


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _strict_int(value: Any, *, code: str, message: str) -> int:
    # bool è sottoclasse di int in Python e float come 1.9 non devono mai
    # diventare silenziosamente un id/versione reale.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReviewError(422, code, message)
    return value


def _strict_optional_int(value: Any, *, code: str, message: str) -> int | None:
    if value is None:
        return None
    return _strict_int(value, code=code, message=message)


def _strict_text(value: Any, *, code: str, message: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReviewError(422, code, message)
    stripped = value.strip()
    if len(stripped) > max_length:
        raise ReviewError(422, code, message)
    return stripped or None


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _request_fingerprint(kind: str, actor: str, payload: Any) -> str:
    return _fingerprint({"kind": kind, "actor": actor, "payload": payload})


def _stored_request_fingerprint(decision: ProductMatchDecision) -> str | None:
    evidence = _parse_json(decision.evidence_json)
    value = evidence.get("request_fingerprint")
    return value if isinstance(value, str) and value else None


def _reasons(item: ProductReviewItem) -> dict[str, Any]:
    return _parse_json(item.reasons_json)


def _require_decisions_enabled(db: Session) -> str:
    mode = get_product_identity_mode(db)
    if mode == "off":
        raise ReviewError(
            409,
            "identity_mode_off",
            "Identità prodotti disattivata: attiva shadow oppure on prima di decidere.",
            mode=mode,
        )
    return mode



def _product_payload(product: Product | None) -> dict[str, Any] | None:
    if product is None:
        return None
    return {
        "id": product.id,
        "uuid": product.uuid,
        "name": product.nome_canonico,
        "normalized_name": product.nome_normalizzato,
        "brand": product.marca,
        "category": product.categoria,
        "subcategory": product.sottocategoria,
        "flavor": product.gusto,
        "content_quantity": _jsonable(product.contenuto_quantita),
        "content_unit": product.contenuto_unita,
        "pack_count": product.pezzi_confezione,
        "sale_unit": product.unita_vendita or product.unita_base,
        "identity_state": product.identity_state,
        "source": product.source,
        "status": product.status,
        "version": product.version,
    }


def _match_evidence(match: InvoiceRowMatch | None) -> dict[str, Any]:
    if match is None:
        return {}
    return _parse_json(match.evidence_json)


def _human_filled(match: InvoiceRowMatch | None, row: InvoiceRow) -> bool:
    if match is None or row.product_id is None or match.method != "human_review":
        return False
    evidence = _match_evidence(match)
    return bool(
        evidence.get("filled_product_id")
        and evidence.get("filled_by") == "human_review"
    )


def _tracked_filled(match: InvoiceRowMatch | None, row: InvoiceRow) -> bool:
    return _matcher_filled(match, row) or _human_filled(match, row)


class ClusterContext:
    """Cluster sorgente ricostruito in modo mirato e action-aware.

    La scansione preliminare legge solo colonne leggere del fornitore e
    normalizza con cache per descrizione; gli attributi completi e le
    entità ORM vengono caricati solo per le righe dello stesso cluster.
    Un match umano ``rejected`` non è un blocco permanente: una successiva
    assegnazione esplicita può sostituirlo, mentre conferme umane verso
    altri prodotti e ``product_id`` preesistenti restano protetti.
    """

    def __init__(
        self,
        db: Session,
        item: ProductReviewItem,
        *,
        action: str | None = None,
        target_id: int | None = None,
    ):
        self.db = db
        self.item = item
        self.action = action
        self.target_id = target_id
        self.reasons = _reasons(item)
        self.rows: list[InvoiceRow] = []
        self.all_rows: list[InvoiceRow] = []
        self.excluded: list[dict[str, Any]] = []
        self.matches: dict[int, InvoiceRowMatch] = {}
        self.dates: dict[int, date] = {}
        self.hotel_ids: set[int] = set()
        self.supplier = db.get(Supplier, item.supplier_id) if item.supplier_id else None
        self._load()

    def _seed_row_ids(self) -> list[int]:
        row_ids: list[int] = []
        for value in self.reasons.get("row_ids") or []:
            if isinstance(value, bool):
                continue
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                continue
            if parsed > 0 and parsed not in row_ids:
                row_ids.append(parsed)
        return row_ids

    def _candidate_row_ids(self) -> list[int]:
        db, item = self.db, self.item
        seed_ids = self._seed_row_ids()
        if not item.supplier_id:
            return seed_ids
        source_attributes = self.reasons.get("source_attributes") or {}
        expected_normalized = (
            source_attributes.get("normalized")
            if isinstance(source_attributes, dict)
            else None
        )
        if not isinstance(expected_normalized, str) or not expected_normalized:
            expected_normalized = None
        # Colonne leggere: niente ORM completo né estrazione attributi per
        # le migliaia di righe dello stesso fornitore fuori cluster.
        stmt = (
            select(
                InvoiceRow.id,
                InvoiceRow.descrizione_originale,
                InvoiceRow.descrizione_normalizzata,
            )
            .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
            .where(Invoice.supplier_id == item.supplier_id)
            .order_by(InvoiceRow.id)
        )
        normalized_cache: dict[str, str] = {}
        candidate_ids: list[int] = []
        seed_set = set(seed_ids)
        for row_id, raw, stored in db.execute(stmt).yield_per(1000):
            row_id = int(row_id)
            if row_id in seed_set:
                candidate_ids.append(row_id)
                continue
            if expected_normalized is None:
                # Senza normalizzazione dichiarata non possiamo prefiltrare
                # in sicurezza: il controllo completo sotto decide.
                candidate_ids.append(row_id)
                continue
            if stored == expected_normalized:
                candidate_ids.append(row_id)
                continue
            raw_text = raw or ""
            normalized = normalized_cache.get(raw_text)
            if normalized is None:
                normalized = normalize_text(raw_text) or (stored or "")
                normalized_cache[raw_text] = normalized
            if normalized == expected_normalized:
                candidate_ids.append(row_id)
        return candidate_ids

    def _is_eligible(
        self, row: InvoiceRow, match: InvoiceRowMatch | None
    ) -> tuple[bool, str | None]:
        action = self.action
        if match is not None and not _matcher_owned(match):
            if match.status == "rejected" and action in {
                "same",
                "assign",
                "create",
                "variants",
            }:
                # "Diversi dal candidato" non impedisce l'assegnazione
                # successiva al prodotto corretto: è una nuova decisione
                # umana esplicita sullo stesso cluster.
                pass
            elif (
                match.status == "confirmed"
                and action in {"same", "assign"}
                and self.target_id is not None
                and match.product_id == self.target_id
            ):
                pass
            elif (
                match.status == "rejected"
                and action == "different"
                and _match_evidence(match).get("rejected_product_id")
                == self.target_id
            ):
                pass
            else:
                return False, "decisione_o_collegamento_precedente"
        if row.product_id is not None and not _tracked_filled(match, row):
            # Un collegamento preesistente senza provenienza matcher/umana
            # non viene mai adottato o cancellato dalla coda.
            if not (
                match is not None
                and match.status == "confirmed"
                and match.product_id == row.product_id
                and action in {"same", "assign"}
                and self.target_id == row.product_id
            ):
                return False, "decisione_o_collegamento_precedente"
        return True, None

    def _load(self) -> None:
        db, item = self.db, self.item
        candidate_ids = self._candidate_row_ids()
        if not candidate_ids:
            raise ReviewError(
                409,
                "case_stale",
                "Il cluster del caso non è più presente: rigenera i candidati.",
                case_id=item.id,
            )
        records = db.execute(
            select(InvoiceRow, Invoice, InvoiceRowPolicy)
            .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
            .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
            .where(InvoiceRow.id.in_(candidate_ids))
            .order_by(InvoiceRow.id)
        ).all()
        matched: list[tuple[InvoiceRow, Invoice, InvoiceRowPolicy | None, str, Any]] = []
        attributes_cache: dict[tuple[Any, ...], tuple[str, Any]] = {}
        for row, invoice, policy in records:
            cache_key = (
                row.descrizione_originale,
                row.descrizione_normalizzata,
                row.unita_originale,
                row.unita_normalizzata,
                row.codice_articolo_fornitore,
            )
            cached = attributes_cache.get(cache_key)
            if cached is None:
                cached = _row_attributes(row)
                attributes_cache[cache_key] = cached
            normalized, attributes = cached
            if _cluster_key(invoice.supplier_id, normalized, attributes) != item.source_key:
                continue
            matched.append((row, invoice, policy, normalized, attributes))
        if not matched:
            raise ReviewError(
                409,
                "case_stale",
                "Il cluster del caso non è più presente: rigenera i candidati.",
                case_id=item.id,
            )
        row_ids = [row.id for row, *_ in matched]
        self.matches = {
            match.invoice_row_id: match
            for match in db.scalars(
                select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id.in_(row_ids))
            ).all()
        }
        from .models import InvoiceMeta

        invoice_ids = {invoice.id for _, invoice, *_ in matched}
        self.hotel_ids = {
            int(value)
            for value in db.scalars(
                select(InvoiceMeta.hotel_id).where(
                    InvoiceMeta.invoice_id.in_(invoice_ids),
                    InvoiceMeta.hotel_id.is_not(None),
                )
            ).all()
            if value
        }
        self.normalized = matched[0][3]
        self.attributes = matched[0][4]
        descriptions: Counter[str] = Counter()
        for row, invoice, policy, _normalized, _attributes in matched:
            self.all_rows.append(row)
            self.dates[row.id] = invoice.data
            match = self.matches.get(row.id)
            if policy is not None and policy.analysis_status != "product":
                self.excluded.append({"row_id": row.id, "reason": "riga_non_prodotto"})
                continue
            eligible, reason = self._is_eligible(row, match)
            if not eligible:
                self.excluded.append(
                    {
                        "row_id": row.id,
                        "reason": reason,
                        "product_id": row.product_id or (match.product_id if match else None),
                    }
                )
                continue
            self.rows.append(row)
            descriptions[row.descrizione_originale] += 1
        if not descriptions:
            descriptions.update(row.descrizione_originale for row in self.all_rows)
        self.representative = (
            descriptions.most_common(1)[0][0]
            if descriptions
            else str(self.reasons.get("representative_description") or self.normalized)
        )
        self.supplier_code_normalized = self.attributes.supplier_code
        self.supplier_code = next(
            (
                row.codice_articolo_fornitore
                for row in self.all_rows
                if row.codice_articolo_fornitore
            ),
            None,
        )

    @property
    def row_ids(self) -> list[int]:
        return [row.id for row in self.rows]

    @property
    def spend(self) -> Decimal:
        return sum(
            (abs(_decimal(row.totale_riga) or Decimal("0")) for row in self.rows),
            Decimal("0"),
        )

    def changed_rows(
        self, action: str, target_id: int | None, mode: str
    ) -> list[InvoiceRow]:
        if action == "snooze":
            return []
        changed = []
        for row in self.rows:
            match = self.matches.get(row.id)
            if action == "different":
                evidence = _match_evidence(match)
                if (
                    match is None
                    or match.status != "rejected"
                    or match.product_id is not None
                    or evidence.get("rejected_product_id") != target_id
                    or row.product_id is not None
                ):
                    changed.append(row)
            elif action in {"same", "assign", "create", "variants"}:
                if target_id is None:
                    changed.append(row)
                elif (
                    match is None
                    or match.status != "confirmed"
                    or match.product_id != target_id
                    or (mode == "on" and row.product_id != target_id)
                    or (
                        row.product_id is not None
                        and not _human_filled(match, row)
                    )
                ):
                    changed.append(row)
        return changed


def _load_groups(db: Session) -> tuple[list[list[str]], bool]:
    setting = db.get(AppSetting, "product_groups")
    if setting is None or not str(setting.value or "").strip():
        return [], True
    try:
        parsed = json.loads(setting.value)
    except (TypeError, ValueError):
        return [], False
    if not isinstance(parsed, list) or not all(
        isinstance(group, list) and all(isinstance(name, str) for name in group)
        for group in parsed
    ):
        return [], False
    return [list(group) for group in parsed], True


def _groups_after(
    groups: list[list[str]], action: str, source_name: str, target_name: str | None
) -> list[list[str]]:
    source = normalize_text(source_name)
    target = normalize_text(target_name or "")
    if action in {"same", "assign", "create"} and source and target and source != target:
        joined = {source, target}
        rest = []
        for group in groups:
            if joined & set(group):
                joined |= set(group)
            else:
                rest.append(group)
        return [*rest, sorted(joined)]
    if action in {"variants", "different"} and source and target:
        result = []
        for group in groups:
            if source in group and target in group:
                group = [name for name in group if name != source]
            if len(group) >= 2:
                result.append(group)
        return result
    return groups


GROUP_PROVENANCE_KEY = "product_identity_legacy_group_effects"


def _load_group_provenance(db: Session) -> tuple[dict[str, Any], bool]:
    setting = db.get(AppSetting, GROUP_PROVENANCE_KEY)
    if setting is None or not str(setting.value or "").strip():
        return {}, True
    try:
        parsed = json.loads(setting.value)
    except (TypeError, ValueError):
        return {}, False
    if not isinstance(parsed, dict):
        return {}, False
    return parsed, True


def _save_group_provenance(db: Session, provenance: dict[str, Any]) -> None:
    setting = db.get(AppSetting, GROUP_PROVENANCE_KEY)
    value = json.dumps(provenance, ensure_ascii=False, sort_keys=True)
    if setting is None:
        db.add(AppSetting(key=GROUP_PROVENANCE_KEY, value=value))
    else:
        setting.value = value


def _legacy_group_effect(
    action: str, source_name: str, target_name: str | None
) -> dict[str, Any] | None:
    source = normalize_text(source_name)
    target = normalize_text(target_name or "")
    if action == "snooze" or not source or not target or source == target:
        return None
    return {"action": action, "source": source, "target": target}


def _groups_inverse(
    groups: list[list[str]],
    entry: dict[str, Any],
    *,
    known_names: set[str] | None = None,
) -> list[list[str]] | None:
    """Inverte solo l'effetto gruppi di una decisione.

    Gruppi indipendenti aggiunti dopo restano intatti quando la loro
    provenienza è nota (``known_names``). Se nomi estranei sono stati
    uniti manualmente al gruppo sorgente/destinazione, lo stato è
    divergente e restituiamo ``None`` invece di cancellare lavoro altrui.
    """

    effect = entry.get("effect") or {}
    source = str(effect.get("source") or "")
    target = str(effect.get("target") or "")
    before = entry.get("before") or []
    after = entry.get("after") or []
    if not source or not target:
        return groups
    known = set(known_names or set())
    after_names = {
        name
        for group in after
        if source in group or target in group
        for name in group
    }
    touching = [group for group in groups if source in group or target in group]
    untouched = [list(group) for group in groups if source not in group and target not in group]
    current_names = {name for group in touching for name in group}
    if current_names - after_names - known:
        return None
    action = str(effect.get("action") or "")
    joined_now = any(source in group and target in group for group in groups)
    joined_after = any(source in group and target in group for group in after)
    if action in {"same", "assign", "create"} and joined_after and not joined_now:
        return groups
    if action in {"variants", "different"} and not joined_after and joined_now:
        return groups
    if after_names - current_names - known:
        # Un nome presente dopo la decisione è sparito dal gruppo toccato:
        # non sappiamo se sia una rimozione manuale da preservare.
        return None

    if action in {"same", "assign", "create"}:
        source_before = next(
            (set(group) for group in before if source in group), {source}
        )
        source_side = set(source_before)
        target_side = current_names - source_side
        result = list(untouched)
        if len(source_side) >= 2:
            result.append(sorted(source_side))
        if len(target_side) >= 2:
            result.append(sorted(target_side))
        return result
    if action in {"variants", "different"}:
        before_joined = next(
            (
                set(group)
                for group in before
                if source in group and target in group
            ),
            {source, target},
        )
        joined = current_names | before_joined
        result = list(untouched)
        if len(joined) >= 2:
            result.append(sorted(joined))
        return result
    return groups


def _known_group_names(
    provenance: dict[str, Any], *, exclude_decision_id: int | None = None
) -> set[str]:
    names: set[str] = set()
    for decision_id, entry in provenance.items():
        if exclude_decision_id is not None and str(decision_id) == str(
            exclude_decision_id
        ):
            continue
        if not isinstance(entry, dict):
            continue
        effect = entry.get("effect") or {}
        for key in ("source", "target"):
            if effect.get(key):
                names.add(str(effect[key]))
        for group in entry.get("after") or []:
            if isinstance(group, list):
                names.update(str(name) for name in group)
    return names


def _refresh_groups_cache(db: Session) -> None:
    # Anche il refresh dopo errore/rollback è serializzato: una lettura
    # precedente a un salvataggio gruppi concorrente non deve rimettere in
    # cache lo stato vecchio. Dentro una scrittura già lockata è annidato.
    with identity_write_lock(db, expire=True):
        groups, valid = _load_groups(db)
        set_user_groups(groups if valid else [])


refresh_groups_cache = _refresh_groups_cache


def _validate_product_fields(
    fields: Any, *, code: str = "invalid_product"
) -> dict[str, Any]:
    if fields is None:
        return {}
    if not isinstance(fields, dict):
        raise ReviewError(422, code, "Dati prodotto non validi.")
    allowed = {
        "name",
        "category",
        "subcategory",
        "brand",
        "flavor",
        "content_quantity",
        "content_unit",
        "pack_count",
        "sale_unit",
        "note",
    }
    if set(fields) - allowed:
        raise ReviewError(422, code, "Campi prodotto non riconosciuti.")
    result: dict[str, Any] = {}
    for field, max_length in {
        "name": 240,
        "category": 100,
        "subcategory": 100,
        "brand": 100,
        "flavor": 120,
        "content_unit": 20,
        "sale_unit": 30,
        "note": 1000,
    }.items():
        if field in fields:
            value = _strict_text(
                fields.get(field),
                code=code,
                message=f"Campo prodotto {field} non valido.",
                max_length=max_length,
            )
            if value is not None:
                result[field] = value
    if "content_quantity" in fields and fields.get("content_quantity") is not None:
        quantity = fields.get("content_quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
            raise ReviewError(422, code, "Contenuto prodotto non valido.")
        if (
            not math.isfinite(float(quantity))
            or float(quantity) <= 0
            or float(quantity) > 1_000_000
        ):
            raise ReviewError(422, code, "Contenuto prodotto non valido.")
        result["content_quantity"] = format(
            Decimal(str(quantity)).normalize(), "f"
        )
    if "pack_count" in fields and fields.get("pack_count") is not None:
        pack_count = _strict_int(
            fields.get("pack_count"),
            code=code,
            message="Pezzi confezione non validi.",
        )
        if pack_count <= 0 or pack_count > 1_000_000:
            raise ReviewError(422, code, "Pezzi confezione non validi.")
        result["pack_count"] = pack_count
    return result


def _validate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ReviewError(422, "invalid_payload", "Payload decisione non valido.")
    allowed = {
        "action",
        "target_product_id",
        "snooze_days",
        "reason",
        "product",
        "expected_version",
        "preview_token",
        "idempotency_key",
    }
    if set(payload) - allowed:
        raise ReviewError(422, "invalid_payload", "Campi decisione non riconosciuti.")
    action_value = payload.get("action")
    if not isinstance(action_value, str):
        raise ReviewError(422, "invalid_action", "Azione non valida.")
    action = action_value.strip().lower()
    if action not in ACTIONS:
        raise ReviewError(422, "invalid_action", "Azione non valida.")
    target_id = _strict_optional_int(
        payload.get("target_product_id"),
        code="invalid_target",
        message="Prodotto destinazione non valido.",
    )
    if target_id is not None and target_id <= 0:
        raise ReviewError(422, "invalid_target", "Prodotto destinazione non valido.")
    if action == "assign" and target_id is None:
        raise ReviewError(
            422,
            "target_required",
            "Seleziona esplicitamente il prodotto da assegnare.",
        )
    if action != "assign" and target_id is not None:
        # Il target manuale non deve mai trapelare in stesso/varianti/diversi.
        raise ReviewError(
            422,
            "target_not_allowed",
            "Il prodotto manuale è ammesso solo per l'assegnazione esplicita.",
        )
    if action == "snooze":
        snooze_days = _strict_int(
            payload.get("snooze_days", 30),
            code="invalid_snooze",
            message="Giorni di rimando non validi.",
        )
        if not 1 <= snooze_days <= 365:
            raise ReviewError(
                422, "invalid_snooze", "Il rimando deve essere tra 1 e 365 giorni."
            )
    else:
        if payload.get("snooze_days") is not None:
            raise ReviewError(
                422, "invalid_snooze", "I giorni di rimando valgono solo per il rimando."
            )
        snooze_days = None
    if action in {"create", "variants"}:
        product = _validate_product_fields(payload.get("product") or {})
    else:
        if payload.get("product") not in (None, {}):
            raise ReviewError(
                422,
                "invalid_product",
                "I dati nuovo prodotto valgono solo per creazione/varianti.",
            )
        product = {}
    expected_version = _strict_optional_int(
        payload.get("expected_version"),
        code="expected_version_required",
        message="Versione attesa del caso non valida.",
    )
    if expected_version is not None and expected_version <= 0:
        raise ReviewError(
            422, "expected_version_required", "Versione attesa del caso non valida."
        )
    preview_token = _strict_text(
        payload.get("preview_token"),
        code="preview_token_required",
        message="Token anteprima non valido.",
        max_length=128,
    )
    return {
        "action": action,
        "target_product_id": target_id,
        "snooze_days": snooze_days,
        "reason": _strict_text(
            payload.get("reason"),
            code="invalid_reason",
            message="Nota decisione non valida.",
            max_length=1000,
        ),
        "product": product,
        "expected_version": expected_version,
        "preview_token": preview_token,
    }


def _target_for(
    db: Session, item: ProductReviewItem, data: dict[str, Any], *, mode: str
) -> Product | None:
    action = data["action"]
    if action in {"create", "snooze"}:
        return None
    manual = action == "assign"
    target_id = data["target_product_id"] if manual else item.candidate_product_id
    if target_id is None:
        raise ReviewError(
            422,
            "target_required",
            "Questo caso non ha un candidato: assegna manualmente o crea un prodotto.",
        )
    target = db.get(Product, int(target_id))
    if target is None or target.status != "active" or target.merged_into_id is not None:
        raise ReviewError(
            422,
            "target_not_active",
            "Il prodotto destinazione non è attivo: ricarica la coda e selezionalo di nuovo.",
        )
    if manual and mode != "on" and target.source in {"legacy_group", "review_queue"}:
        raise ReviewError(
            409,
            "target_not_visible",
            "Questo prodotto è nascosto finché l'identità non è in modalità on.",
        )
    return target


def _alias_validity(cluster: ClusterContext, alias: ProductAlias) -> str:
    dates = [cluster.dates[row.id] for row in cluster.all_rows if cluster.dates.get(row.id)]
    if not dates:
        dates = [date.today()]
    valid = []
    for day in dates:
        valid.append(
            not (alias.valid_from and alias.valid_from > day)
            and not (alias.valid_to and alias.valid_to < day)
        )
    if all(valid):
        return "all"
    if any(valid):
        return "partial"
    return "none"


def _relevant_aliases(
    db: Session, cluster: ClusterContext
) -> list[ProductAlias]:
    clauses = [ProductAlias.normalized == cluster.normalized]
    if cluster.supplier_code_normalized:
        clauses.append(
            ProductAlias.supplier_code_normalized
            == cluster.supplier_code_normalized
        )
    aliases = db.scalars(
        select(ProductAlias)
        .where(or_(*clauses))
        .order_by(ProductAlias.id)
    ).all()
    relevant: list[ProductAlias] = []
    for alias in aliases:
        if alias.scope == "supplier" and alias.supplier_id != cluster.item.supplier_id:
            continue
        if alias.scope == "global" and alias.supplier_id is not None:
            continue
        if alias.scope not in {"supplier", "global"}:
            continue
        exact_name = alias.normalized == cluster.normalized
        exact_code = bool(
            cluster.supplier_code_normalized
            and alias.scope == "supplier"
            and alias.supplier_code_normalized == cluster.supplier_code_normalized
        )
        if not exact_name and not exact_code:
            continue
        # Codice cambiato: solo un alias supplier-scoped esatto col vecchio
        # codice non blocca l'assegnazione del nuovo codice. Un alias
        # globale esatto resta applicabile a ogni fornitore/codice: il suo
        # eventuale vecchio codice non lo rende aggirabile.
        if (
            exact_name
            and alias.scope == "supplier"
            and cluster.supplier_code_normalized
            and alias.supplier_code_normalized
            and alias.supplier_code_normalized != cluster.supplier_code_normalized
        ):
            continue
        relevant.append(alias)
    return relevant


def _alias_conflicts(
    db: Session,
    cluster: ClusterContext,
    target: Product,
    *,
    aliases: list[ProductAlias] | None = None,
) -> list[ProductAlias]:
    conflicts = []
    for alias in aliases if aliases is not None else _relevant_aliases(db, cluster):
        if alias.product_id == target.id or alias.status != "confirmed":
            continue
        if _alias_validity(cluster, alias) == "none":
            continue
        conflicts.append(alias)
    return conflicts


def _validate_alias_decision(
    db: Session,
    cluster: ClusterContext,
    target: Product | None,
    action: str,
    *,
    aliases: list[ProductAlias] | None = None,
) -> list[ProductAlias]:
    if action not in {"same", "assign", "create", "variants"}:
        return []
    if target is None:
        # Creazione/variante introduce un prodotto distinto: un alias umano
        # confermato esistente è già un conflitto da segnalare in preview.
        conflicts = [
            alias
            for alias in (aliases if aliases is not None else _relevant_aliases(db, cluster))
            if alias.status == "confirmed"
            and _alias_validity(cluster, alias) != "none"
        ]
    else:
        conflicts = _alias_conflicts(db, cluster, target, aliases=aliases)
    human_conflicts = [alias for alias in conflicts if alias.method != "matcher"]
    if human_conflicts:
        raise ReviewError(
            409,
            "alias_conflict",
            "Esiste già un alias umano confermato e valido verso un altro prodotto: annulla o correggi quella decisione.",
            alias_ids=[alias.id for alias in human_conflicts],
        )
    return conflicts


def _preview_context(
    db: Session, item: ProductReviewItem, payload: dict[str, Any]
) -> dict[str, Any]:
    mode = _require_decisions_enabled(db)
    data = _validate_payload(payload)
    action = data["action"]
    if item.status not in {"open", "applied", "snoozed"}:
        raise ReviewError(409, "case_not_open", "Il caso non è più aperto.")
    if (
        data["expected_version"] is not None
        and data["expected_version"] != int(item.version or 1)
    ):
        raise ReviewError(
            409,
            "version_conflict",
            "Il caso è cambiato: ricarica la coda prima di decidere.",
            expected_version=data["expected_version"],
            current_version=item.version,
        )
    target = _target_for(db, item, data, mode=mode)
    cluster = ClusterContext(
        db,
        item,
        action=action,
        target_id=target.id if target else None,
    )
    if not cluster.rows:
        raise ReviewError(
            409,
            "no_eligible_rows",
            "Nessuna riga del cluster è eleggibile: il caso non viene chiuso e nessuna identità viene modificata.",
            excluded_rows=len(cluster.excluded),
            excluded=cluster.excluded[:50],
        )
    aliases = _relevant_aliases(db, cluster)
    _validate_alias_decision(db, cluster, target, action, aliases=aliases)
    changed = cluster.changed_rows(action, target.id if target else None, mode)
    groups, groups_valid = _load_groups(db)
    provenance, provenance_valid = _load_group_provenance(db)
    target_name = (
        target.nome_canonico
        if target
        else str(data["product"].get("name") or cluster.representative)
    )
    legacy_effect = _legacy_group_effect(action, cluster.normalized, target_name)
    groups_after = _groups_after(groups, action, cluster.normalized, target_name)
    warnings: list[str] = []
    if cluster.excluded:
        warnings.append(
            f"{len(cluster.excluded)} righe escluse perché già decise/collegate o non prodotto."
        )
    hard = cluster.reasons.get("hard_conflicts") or []
    if action in {"same", "assign"} and hard:
        warnings.append("Il matcher segnala conflitti duri: la conferma umana li supera esplicitamente.")
    if action == "variants":
        warnings.append("Verrà creato un prodotto sorgente distinto e collegato come variante.")
    if action == "different":
        warnings.append(
            "Il candidato verrà rifiutato per questo cluster; potrai poi assegnarlo esplicitamente a un altro prodotto."
        )
    if mode == "shadow" and action in {"same", "assign", "create", "variants", "different"}:
        warnings.append(
            "In shadow la decisione viene registrata ma product_id e gruppi legacy non cambiano finché non passi a on."
        )
    if not groups_valid:
        warnings.append("Gruppi legacy non leggibili: il dual-write JSON verrà saltato senza cancellarli.")
    if not provenance_valid:
        warnings.append("Provenienza gruppi legacy non leggibile: il dual-write JSON verrà saltato.")
    dates = [cluster.dates[row.id] for row in cluster.rows if cluster.dates.get(row.id)]
    related_items = db.scalars(
        select(ProductReviewItem)
        .where(ProductReviewItem.source_key == item.source_key)
        .order_by(ProductReviewItem.id)
    ).all()
    preview = {
        "case_id": item.id,
        "case_version": item.version,
        "case_status": item.status,
        "snoozed_until": item.snoozed_until.isoformat() if item.snoozed_until else None,
        "mode": mode,
        "action": action,
        "source_name": cluster.representative,
        "representative_description": cluster.representative,
        "normalized": cluster.normalized,
        "supplier_id": item.supplier_id,
        "supplier_name": cluster.supplier.ragione_sociale
        if cluster.supplier
        else cluster.reasons.get("supplier_name"),
        "supplier_code": cluster.supplier_code,
        "target_product": _product_payload(target),
        "target_name": target_name,
        "creates_product": action in {"create", "variants"},
        "new_product_name": data["product"].get("name") if action in {"create", "variants"} else None,
        "affected_rows": len(cluster.rows),
        "affected_spend_eur": _money(cluster.spend),
        "changed_rows": len(changed),
        "changed_spend_eur": _money(
            sum(
                (abs(_decimal(row.totale_riga) or Decimal("0")) for row in changed),
                Decimal("0"),
            )
        ),
        "excluded_rows": len(cluster.excluded),
        "excluded": cluster.excluded[:50],
        "suppliers": 1 if item.supplier_id else 0,
        "hotels": len(cluster.hotel_ids),
        "first_seen_at": min(dates).isoformat() if dates else None,
        "last_seen_at": max(dates).isoformat() if dates else None,
        "snooze_days": data["snooze_days"] if action == "snooze" else None,
        "reason": data["reason"],
        "legacy_groups_will_update": bool(
            mode == "on" and groups_valid and provenance_valid and groups_after != groups
        ),
        "warnings": warnings,
        "row_ids": cluster.row_ids,
    }
    token_state = {
        "case": {
            "id": item.id,
            "source_key": item.source_key,
            "supplier_id": item.supplier_id,
            "candidate_product_id": item.candidate_product_id,
            "related_product_id": item.related_product_id,
            "status": item.status,
            "version": item.version,
            "snoozed_until": preview["snoozed_until"],
            "decision_id": item.decision_id,
        },
        "mode": mode,
        "data": {
            "action": action,
            "target_product_id": data["target_product_id"],
            "snooze_days": data["snooze_days"],
            "reason": data["reason"],
            "product": data["product"],
            "expected_version": data["expected_version"],
        },
        "cluster": {
            "normalized": cluster.normalized,
            "supplier_code": cluster.supplier_code_normalized,
            "rows": [
                {
                    "id": row.id,
                    "product_id": row.product_id,
                    "total": _jsonable(row.totale_riga),
                    "date": cluster.dates.get(row.id).isoformat()
                    if cluster.dates.get(row.id)
                    else None,
                }
                for row in cluster.rows
            ],
            "excluded": cluster.excluded,
            "matches": [
                {
                    "id": match.id,
                    "row_id": match.invoice_row_id,
                    "product_id": match.product_id,
                    "alias_id": match.alias_id,
                    "status": match.status,
                    "method": match.method,
                    "version": match.version,
                    "evidence": _fingerprint(_parse_json(match.evidence_json)),
                }
                for match in sorted(
                    cluster.matches.values(), key=lambda value: value.invoice_row_id
                )
            ],
        },
        "target": _product_payload(target),
        "aliases": [
            {
                "id": alias.id,
                "product_id": alias.product_id,
                "status": alias.status,
                "method": alias.method,
                "code": alias.supplier_code_normalized,
                "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
                "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
                "version": alias.version,
            }
            for alias in aliases
        ],
        "related_items": [
            {
                "id": related.id,
                "status": related.status,
                "version": related.version,
                "candidate_product_id": related.candidate_product_id,
                "decision_id": related.decision_id,
                "snoozed_until": related.snoozed_until.isoformat()
                if related.snoozed_until
                else None,
            }
            for related in related_items
        ],
        "groups": {
            "valid": groups_valid,
            "hash": _fingerprint(groups if groups_valid else None),
            "provenance_valid": provenance_valid,
            "provenance_hash": _fingerprint(provenance if provenance_valid else None),
        },
        "preview_effect": {
            key: preview[key]
            for key in (
                "affected_rows",
                "affected_spend_eur",
                "changed_rows",
                "changed_spend_eur",
                "excluded_rows",
                "legacy_groups_will_update",
            )
        },
    }
    preview["preview_token"] = _fingerprint(token_state)
    return {
        "mode": mode,
        "data": data,
        "cluster": cluster,
        "target": target,
        "aliases": aliases,
        "groups": groups,
        "groups_valid": groups_valid,
        "provenance": provenance,
        "provenance_valid": provenance_valid,
        "groups_after": groups_after,
        "legacy_effect": legacy_effect,
        "related_items": related_items,
        "preview": preview,
    }


def preview_decision(
    db: Session, item: ProductReviewItem, payload: dict[str, Any]
) -> dict[str, Any]:
    return _preview_context(db, item, payload)["preview"]


# --- Snapshot / undo -------------------------------------------------------

_ENTITY_FIELDS: dict[str, tuple[type, tuple[str, ...]]] = {
    "products": (
        Product,
        (
            "nome_canonico", "nome_normalizzato", "categoria", "sottocategoria", "marca",
            "gusto", "contenuto_quantita", "contenuto_unita", "pezzi_confezione",
            "unita_vendita", "codice", "unita_base", "status", "merged_into_id",
            "identity_state", "source", "note", "version",
        ),
    ),
    "aliases": (
        ProductAlias,
        (
            "product_id", "supplier_id", "descrizione", "normalized", "supplier_code",
            "supplier_code_normalized", "scope", "status", "confirmed", "method", "score",
            "algorithm_version", "evidence_json", "decided_by", "decided_at", "valid_from",
            "valid_to", "version",
        ),
    ),
    "relationships": (
        ProductRelationship,
        (
            "source_product_id", "target_product_id", "relation_type", "status", "method",
            "score", "evidence_json", "decided_by", "decided_at", "version",
        ),
    ),
    "matches": (
        InvoiceRowMatch,
        (
            "invoice_row_id", "product_id", "alias_id", "status", "method", "score",
            "algorithm_version", "evidence_json", "decided_by", "decided_at", "version",
        ),
    ),
    "review_items": (
        ProductReviewItem,
        (
            "status", "snoozed_until", "decision_id", "version", "impact_spend_eur",
            "impact_rows", "impact_suppliers", "impact_hotels", "last_seen_at",
            "priority_score", "score", "confidence_band", "case_type", "reasons_json",
            "algorithm_version",
        ),
    ),
}


def _entity_snapshot(entity: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {"id": entity.id, **{field: _jsonable(getattr(entity, field)) for field in fields}}


def _snapshot(
    db: Session,
    *,
    product_ids: set[int],
    alias_ids: set[int],
    relationship_ids: set[int],
    match_ids: set[int],
    review_ids: set[int],
    row_ids: list[int],
) -> dict[str, Any]:
    ids_by_key = {
        "products": product_ids,
        "aliases": alias_ids,
        "relationships": relationship_ids,
        "matches": match_ids,
        "review_items": review_ids,
    }
    snapshot: dict[str, Any] = {}
    for key, (model, fields) in _ENTITY_FIELDS.items():
        ids = sorted(ids_by_key[key])
        entities = (
            db.scalars(select(model).where(model.id.in_(ids)).order_by(model.id)).all()
            if ids
            else []
        )
        snapshot[key] = [_entity_snapshot(entity, fields) for entity in entities]
    rows = (
        db.execute(
            select(InvoiceRow.id, InvoiceRow.product_id)
            .where(InvoiceRow.id.in_(row_ids))
            .order_by(InvoiceRow.id)
        ).all()
        if row_ids
        else []
    )
    snapshot["invoice_rows"] = [
        {"id": row_id, "product_id": product_id} for row_id, product_id in rows
    ]
    setting = db.get(AppSetting, "product_groups")
    provenance_setting = db.get(AppSetting, GROUP_PROVENANCE_KEY)
    snapshot["settings"] = {
        "product_groups": setting.value if setting else None,
        "product_groups_present": setting is not None,
        "legacy_group_effects": provenance_setting.value
        if provenance_setting
        else None,
        "legacy_group_effects_present": provenance_setting is not None,
    }
    return snapshot


def _coerce_field(model: type, field: str, value: Any) -> Any:
    if value is None:
        return None
    column = model.__table__.columns[field]
    type_name = column.type.__class__.__name__.lower()
    if "datetime" in type_name and isinstance(value, str):
        return datetime.fromisoformat(value)
    if type_name == "date" and isinstance(value, str):
        return date.fromisoformat(value)
    if "numeric" in type_name:
        return _decimal(value)
    if "boolean" in type_name:
        return bool(value)
    if "integer" in type_name:
        return int(value)
    return value


def _snapshot_maps(snapshot: dict[str, Any], key: str) -> dict[int, dict[str, Any]]:
    return {
        int(item["id"]): item
        for item in snapshot.get(key) or []
        if isinstance(item, dict) and item.get("id") is not None
    }


def _decision_summary(decision: ProductMatchDecision) -> dict[str, Any]:
    after = _parse_json(decision.after_json)
    summary = after.get("summary")
    return summary if isinstance(summary, dict) else {}


def _decision_legacy_effect(
    decision: ProductMatchDecision, summary: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    summary = summary if summary is not None else _decision_summary(decision)
    effect = summary.get("legacy_effect")
    if isinstance(effect, dict) and effect.get("source") and effect.get("target"):
        return effect
    action = {
        "confirm_same": "same",
        "assign_cluster": "assign",
        "create_product_assign": "create",
        "mark_variants": "variants",
        "mark_different": "different",
    }.get(decision.action)
    if not action:
        return None
    source = summary.get("legacy_source_name") or summary.get("representative_description")
    target = (
        summary.get("related_product_name")
        if action == "variants"
        else summary.get("product_name")
    )
    return _legacy_group_effect(action, str(source or ""), str(target or ""))


def _restore_snapshot(
    db: Session,
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    decision: ProductMatchDecision,
) -> None:
    """Ripristina solo il delta della decisione, non l'intero snapshot.

    Modifiche successive a campi non toccati dalla decisione restano;
    modifiche ai campi toccati vengono bloccate prima da
    ``_undo_divergences``. I gruppi legacy vengono invertiti a delta con
    provenienza, preservando gruppi indipendenti successivi.
    """

    for key, (model, fields) in _ENTITY_FIELDS.items():
        before_by_id = _snapshot_maps(before, key)
        after_by_id = _snapshot_maps(after, key)
        for entity_id in sorted(set(after_by_id) - set(before_by_id)):
            entity = db.get(model, entity_id)
            if entity is None:
                continue
            if key == "products":
                entity.status = "archived"
                entity.merged_into_id = None
                entity.identity_state = "provisional"
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
            elif key == "aliases":
                entity.status = "superseded"
                entity.confirmed = False
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
            elif key == "relationships":
                entity.status = "superseded"
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
            elif key == "matches":
                db.delete(entity)
            elif key == "review_items":
                entity.status = "stale"
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
        for entity_id, before_values in before_by_id.items():
            entity = db.get(model, entity_id)
            if entity is None:
                continue
            after_values = after_by_id.get(entity_id) or {}
            changed = False
            for field in fields:
                if field == "version":
                    continue
                if key == "review_items" and field in {
                    "impact_spend_eur",
                    "impact_rows",
                    "impact_suppliers",
                    "impact_hotels",
                    "last_seen_at",
                    "priority_score",
                    "score",
                    "confidence_band",
                    "case_type",
                    "reasons_json",
                    "algorithm_version",
                }:
                    # Metriche/reasons possono essere aggiornate dal matcher
                    # dopo la decisione: non sono parte del delta umano.
                    continue
                if before_values.get(field) != after_values.get(field):
                    setattr(
                        entity,
                        field,
                        _coerce_field(model, field, before_values.get(field)),
                    )
                    changed = True
            if changed:
                if hasattr(entity, "version"):
                    entity.version = int(entity.version or 1) + 1
                if hasattr(entity, "updated_at"):
                    entity.updated_at = datetime.now()
    db.flush()
    for values in before.get("invoice_rows") or []:
        row = db.get(InvoiceRow, int(values["id"]))
        if row is not None:
            row.product_id = values.get("product_id")

    groups, groups_valid = _load_groups(db)
    provenance, provenance_valid = _load_group_provenance(db)
    entry = provenance.get(str(decision.id)) if provenance_valid else None
    if isinstance(entry, dict):
        inverse = (
            _groups_inverse(
                groups,
                entry,
                known_names=_known_group_names(
                    provenance, exclude_decision_id=decision.id
                ),
            )
            if groups_valid
            else None
        )
        if inverse is None:
            raise ReviewError(
                409,
                "undo_state_changed",
                "I gruppi legacy sono cambiati dopo la decisione: undo bloccato per non cancellare modifiche successive.",
            )
        if inverse != groups:
            setting = db.get(AppSetting, "product_groups")
            before_settings = before.get("settings") or {}
            if not inverse and not before_settings.get("product_groups_present"):
                if setting is not None:
                    db.delete(setting)
            elif setting is None:
                db.add(
                    AppSetting(
                        key="product_groups",
                        value=json.dumps(inverse, ensure_ascii=False),
                    )
                )
            else:
                setting.value = json.dumps(inverse, ensure_ascii=False)
        provenance.pop(str(decision.id), None)
        _save_group_provenance(db, provenance)
    elif (before.get("settings") or {}) != (after.get("settings") or {}):
        # Decisioni create prima della provenienza gruppi: inverti solo
        # l'effetto sorgente/destinazione, mai l'intero JSON.
        effect = _decision_legacy_effect(decision)
        before_groups_raw = (before.get("settings") or {}).get("product_groups")
        after_groups_raw = (after.get("settings") or {}).get("product_groups")
        try:
            before_groups = json.loads(before_groups_raw or "[]")
            after_groups = json.loads(after_groups_raw or "[]")
        except (TypeError, ValueError):
            before_groups, after_groups = [], []
        if effect and groups_valid:
            inverse = _groups_inverse(
                groups,
                {"effect": effect, "before": before_groups, "after": after_groups},
            )
            if inverse is None:
                raise ReviewError(
                    409,
                    "undo_state_changed",
                    "I gruppi legacy sono cambiati dopo la decisione: undo bloccato.",
                )
            if inverse != groups:
                setting = db.get(AppSetting, "product_groups")
                if setting is None:
                    db.add(
                        AppSetting(
                            key="product_groups",
                            value=json.dumps(inverse, ensure_ascii=False),
                        )
                    )
                else:
                    setting.value = json.dumps(inverse, ensure_ascii=False)
    db.flush()


def _decision_touched(decision: ProductMatchDecision) -> dict[str, set[Any]]:
    evidence = _parse_json(decision.evidence_json)
    touched_raw = evidence.get("touched")
    summary: dict[str, Any] | None = None
    if not isinstance(touched_raw, dict):
        summary = _decision_summary(decision)
        touched_raw = summary.get("touched")
    touched: dict[str, set[Any]] = {
        key: set()
        for key in (
            "products",
            "aliases",
            "relationships",
            "matches",
            "review_items",
            "invoice_rows",
            "legacy_names",
        )
    }
    if isinstance(touched_raw, dict):
        for key in touched:
            values = touched_raw.get(key) or []
            if isinstance(values, list):
                touched[key] = set(values)
    else:
        after = _parse_json(decision.after_json)
        snapshot = after.get("snapshot") if isinstance(after.get("snapshot"), dict) else {}
        for key in (
            "products",
            "aliases",
            "relationships",
            "matches",
            "review_items",
            "invoice_rows",
        ):
            touched[key] = {
                int(item["id"])
                for item in snapshot.get(key) or []
                if isinstance(item, dict) and item.get("id") is not None
            }
    if not isinstance(touched_raw, dict):
        if decision.product_id:
            touched["products"].add(decision.product_id)
        if decision.related_product_id:
            touched["products"].add(decision.related_product_id)
        if decision.alias_id:
            touched["aliases"].add(decision.alias_id)
        effect = _decision_legacy_effect(decision, summary)
        if effect:
            # Solo la sorgente: decisioni indipendenti che uniscono un
            # altro nome allo stesso target non devono bloccare l'undo.
            touched["legacy_names"].add(effect.get("source"))
    touched["legacy_names"].discard(None)
    touched["legacy_names"].discard("")
    return touched


def _active_decision_ids(
    db: Session, decisions: list[ProductMatchDecision] | None = None
) -> set[int]:
    if decisions is None:
        decisions = db.scalars(select(ProductMatchDecision)).all()
    undone = {
        int(decision.undo_of_id)
        for decision in decisions
        if decision.action == "undo" and decision.undo_of_id
    }
    return {int(decision.id) for decision in decisions if int(decision.id) not in undone}


def _dependency_state(
    db: Session, decisions: list[ProductMatchDecision]
) -> tuple[dict[int, list[int]], set[int]]:
    """Dipendenze batch via indici touched, senza parse snapshot quadratico."""

    if not decisions:
        return {}, set()
    all_decisions = db.scalars(
        select(ProductMatchDecision).order_by(ProductMatchDecision.id)
    ).all()
    active = _active_decision_ids(db, all_decisions)
    touched_by_id = {
        decision.id: _decision_touched(decision) for decision in all_decisions
    }
    index: dict[tuple[str, Any], list[int]] = {}
    for decision in all_decisions:
        if decision.id not in active or decision.action in {
            "undo",
            "set_identity_mode",
        }:
            continue
        if decision.source_key:
            index.setdefault(("source_key", decision.source_key), []).append(decision.id)
        for kind, values in touched_by_id[decision.id].items():
            for value in values:
                index.setdefault((kind, value), []).append(decision.id)
        for product_id in (decision.product_id, decision.related_product_id):
            if product_id:
                index.setdefault(("product_ref", product_id), []).append(decision.id)
    result: dict[int, list[int]] = {}
    for decision in decisions:
        blockers: set[int] = set()
        keys: list[tuple[str, Any]] = []
        if decision.source_key:
            keys.append(("source_key", decision.source_key))
        for kind, values in touched_by_id.get(decision.id, {}).items():
            keys.extend((kind, value) for value in values)
        if decision.action in {
            "create_product",
            "create_product_assign",
            "mark_variants",
        } and decision.product_id:
            # Chi usa dopo un prodotto creato da questa decisione la rende
            # non annullabile, anche se il prodotto non cambia campi.
            keys.append(("product_ref", decision.product_id))
        for key in keys:
            for other_id in index.get(key, []):
                if other_id > decision.id:
                    blockers.add(other_id)
        result[decision.id] = sorted(blockers)
    return result, active


def _dependency_blockers_map(
    db: Session, decisions: list[ProductMatchDecision]
) -> dict[int, list[int]]:
    return _dependency_state(db, decisions)[0]


def _dependency_blockers(
    db: Session, decision: ProductMatchDecision
) -> list[ProductMatchDecision]:
    blocker_ids = _dependency_blockers_map(db, [decision]).get(decision.id, [])
    if not blocker_ids:
        return []
    return db.scalars(
        select(ProductMatchDecision)
        .where(ProductMatchDecision.id.in_(blocker_ids))
        .order_by(ProductMatchDecision.id)
    ).all()


def serialize_decisions(
    db: Session,
    decisions: list[ProductMatchDecision],
    *,
    include_undoable: bool = False,
) -> list[dict[str, Any]]:
    product_ids = {
        value
        for decision in decisions
        for value in (decision.product_id, decision.related_product_id)
        if value
    }
    products = {
        product.id: product
        for product in db.scalars(
            select(Product).where(Product.id.in_(product_ids))
        ).all()
    } if product_ids else {}
    blockers_map, active = (
        _dependency_state(db, decisions) if include_undoable else ({}, set())
    )
    payloads: list[dict[str, Any]] = []
    for decision in decisions:
        summary = dict(_decision_summary(decision))
        summary.pop("touched", None)
        product = products.get(decision.product_id)
        related = products.get(decision.related_product_id)
        payload = {
            "id": decision.id,
            "uuid": decision.uuid,
            "action": decision.action,
            "actor": decision.actor,
            "reason": decision.reason,
            "source_key": decision.source_key,
            "product_id": decision.product_id,
            "product_name": product.nome_canonico
            if product
            else summary.get("product_name"),
            "related_product_id": decision.related_product_id,
            "related_product_name": related.nome_canonico
            if related
            else summary.get("related_product_name"),
            "alias_id": decision.alias_id,
            "undo_of_id": decision.undo_of_id,
            "created_at": decision.created_at.isoformat()
            if decision.created_at
            else None,
            "summary": summary,
        }
        if include_undoable:
            blockers = blockers_map.get(decision.id, [])
            payload["undoable"] = bool(
                decision.id in active
                and decision.action in UNDOABLE_ACTIONS
                and not blockers
            )
            payload["undo_blocked_by"] = blockers
        payloads.append(payload)
    return payloads


def serialize_decision(
    db: Session, decision: ProductMatchDecision, *, include_undoable: bool = False
) -> dict[str, Any]:
    return serialize_decisions(
        db, [decision], include_undoable=include_undoable
    )[0]


def _undo_divergences(
    db: Session,
    decision: ProductMatchDecision,
    before: dict[str, Any],
    after: dict[str, Any],
    current: dict[str, Any],
    *,
    mode: str,
) -> list[str]:
    divergences: list[str] = []
    for key, (_model, fields) in _ENTITY_FIELDS.items():
        before_by_id = _snapshot_maps(before, key)
        after_by_id = _snapshot_maps(after, key)
        current_by_id = _snapshot_maps(current, key)
        for entity_id, after_values in after_by_id.items():
            current_values = current_by_id.get(entity_id)
            if current_values is None:
                divergences.append(f"{key}:{entity_id}:missing")
                continue
            before_values = before_by_id.get(entity_id)
            for field in fields:
                if field == "version":
                    continue
                if key == "review_items" and field in {
                    "impact_spend_eur",
                    "impact_rows",
                    "impact_suppliers",
                    "impact_hotels",
                    "last_seen_at",
                    "priority_score",
                    "score",
                    "confidence_band",
                    "case_type",
                    "reasons_json",
                    "algorithm_version",
                }:
                    continue
                if key == "matches" and field == "evidence_json":
                    after_evidence = _parse_json(after_values.get(field))
                    current_evidence = _parse_json(current_values.get(field))
                    for provenance_field in (
                        "filled_product_id",
                        "filled_by",
                        "mode_at_decision",
                        "previous_product_id",
                        "previous_filled_by",
                        "cleared_product_id",
                    ):
                        after_evidence.pop(provenance_field, None)
                        current_evidence.pop(provenance_field, None)
                    if after_evidence != current_evidence:
                        divergences.append(f"{key}:{entity_id}:{field}")
                    continue
                decision_changed = (
                    before_values is None
                    or before_values.get(field) != after_values.get(field)
                )
                if decision_changed and current_values.get(field) != after_values.get(field):
                    divergences.append(f"{key}:{entity_id}:{field}")
    before_rows = _snapshot_maps(before, "invoice_rows")
    after_rows = _snapshot_maps(after, "invoice_rows")
    current_rows = _snapshot_maps(current, "invoice_rows")
    after_matches = {
        int(item["invoice_row_id"]): item
        for item in after.get("matches") or []
        if isinstance(item, dict) and item.get("invoice_row_id") is not None
    }
    for row_id, after_values in after_rows.items():
        current_values = current_rows.get(row_id)
        if current_values is None:
            divergences.append(f"invoice_rows:{row_id}:missing")
            continue
        before_product = (before_rows.get(row_id) or {}).get("product_id")
        after_product = after_values.get("product_id")
        current_product = current_values.get("product_id")
        match = after_matches.get(row_id) or {}
        if before_product == after_product and match.get("status") not in {
            "confirmed",
            "rejected",
        }:
            if current_product != after_product:
                divergences.append(f"invoice_rows:{row_id}:product_id")
            continue
        if match.get("status") == "confirmed":
            expected = match.get("product_id") if mode == "on" else None
            allowed = {after_product, before_product, match.get("product_id"), None}
            if mode == "on" and current_product != expected:
                divergences.append(f"invoice_rows:{row_id}:product_id")
            elif mode != "on" and current_product not in allowed:
                divergences.append(f"invoice_rows:{row_id}:product_id")
        elif match.get("status") == "rejected":
            if current_product not in {None, before_product, after_product}:
                divergences.append(f"invoice_rows:{row_id}:product_id")
            elif mode == "on" and current_product is not None:
                divergences.append(f"invoice_rows:{row_id}:product_id")
        elif current_product not in {before_product, after_product}:
            divergences.append(f"invoice_rows:{row_id}:product_id")

    groups, groups_valid = _load_groups(db)
    provenance, provenance_valid = _load_group_provenance(db)
    entry = provenance.get(str(decision.id)) if provenance_valid else None
    if isinstance(entry, dict):
        if not groups_valid or _groups_inverse(
            groups,
            entry,
            known_names=_known_group_names(
                provenance, exclude_decision_id=decision.id
            ),
        ) is None:
            divergences.append("settings:product_groups")
    elif (before.get("settings") or {}) != (after.get("settings") or {}):
        effect = _decision_legacy_effect(decision)
        if effect:
            try:
                before_groups = json.loads(
                    (before.get("settings") or {}).get("product_groups") or "[]"
                )
                after_groups = json.loads(
                    (after.get("settings") or {}).get("product_groups") or "[]"
                )
            except (TypeError, ValueError):
                before_groups, after_groups = [], []
            if not groups_valid or _groups_inverse(
                groups,
                {"effect": effect, "before": before_groups, "after": after_groups},
            ) is None:
                divergences.append("settings:product_groups")
    return divergences


def _upsert_alias(
    db: Session,
    cluster: ClusterContext,
    product: Product,
    *,
    status: str,
    actor: str,
    decision_id: int,
    aliases: list[ProductAlias] | None = None,
) -> ProductAlias:
    relevant = aliases if aliases is not None else _relevant_aliases(db, cluster)
    if status == "confirmed":
        conflicts = _validate_alias_decision(
            db, cluster, product, "same", aliases=relevant
        )
        # Solo una conferma umana può sostituire un alias matcher
        # confermato verso un altro prodotto. "Diversi" non deve mai
        # danneggiare l'alias (matcher o umano) verso il prodotto giusto.
        for alias in conflicts:
            if alias.method == "matcher":
                alias.status = "superseded"
                alias.confirmed = False
                alias.version = int(alias.version or 1) + 1
                alias.updated_at = datetime.now()
    code_normalized = cluster.supplier_code_normalized
    alias = next(
        (
            item
            for item in relevant
            if item.product_id == product.id
            and item.normalized == cluster.normalized
            and item.scope == "supplier"
            and item.supplier_id == cluster.item.supplier_id
            and (item.supplier_code_normalized or "") == (code_normalized or "")
        ),
        None,
    )
    if alias is None:
        alias = ProductAlias(
            uuid=str(uuid.uuid4()),
            product_id=product.id,
            supplier_id=cluster.item.supplier_id,
            descrizione=cluster.representative,
            normalized=cluster.normalized,
            supplier_code=cluster.supplier_code,
            supplier_code_normalized=code_normalized,
            scope="supplier",
            status=status,
            confirmed=status == "confirmed",
            method="human_review",
            score=Decimal("1"),
            algorithm_version=REVIEW_ALGORITHM_VERSION,
            decided_by=actor,
            decided_at=datetime.now(),
        )
        ensure_alias_identity_fields(alias)
        db.add(alias)
        db.flush()
    else:
        alias.descrizione = cluster.representative
        alias.supplier_code = cluster.supplier_code or alias.supplier_code
        alias.supplier_code_normalized = (
            code_normalized or alias.supplier_code_normalized
        )
        alias.status = status
        alias.confirmed = status == "confirmed"
        alias.method = "human_review"
        alias.score = Decimal("1")
        alias.algorithm_version = REVIEW_ALGORITHM_VERSION
        alias.decided_by = actor
        alias.decided_at = datetime.now()
        alias.valid_from = None
        alias.valid_to = None
        alias.version = int(alias.version or 1) + 1
        alias.updated_at = datetime.now()
    alias.evidence_json = _canonical(
        {
            "source": "human_review",
            "decision_id": decision_id,
            "source_key": cluster.item.source_key,
            "representative_description": cluster.representative,
        }
    )
    return alias


def _create_product_from_cluster(
    db: Session, cluster: ClusterContext, fields: dict[str, Any]
) -> Product:
    attrs = cluster.attributes
    fields = _validate_product_fields(fields)
    name = str(fields.get("name") or cluster.representative).strip()[:240]
    if not name:
        raise ReviewError(
            422, "invalid_product", "Il nome del nuovo prodotto è obbligatorio."
        )
    product = Product(
        uuid=str(uuid.uuid4()),
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        categoria=fields.get("category") or attrs.category,
        sottocategoria=fields.get("subcategory") or attrs.subcategory,
        marca=fields.get("brand") or attrs.brand,
        gusto=fields.get("flavor") or " + ".join(attrs.flavors) or None,
        contenuto_quantita=_decimal(fields.get("content_quantity"))
        or attrs.content_quantity,
        contenuto_unita=fields.get("content_unit") or attrs.content_unit,
        pezzi_confezione=fields.get("pack_count") or attrs.pack_count,
        unita_vendita=fields.get("sale_unit") or attrs.sale_unit,
        unita_base=(fields.get("sale_unit") or attrs.sale_unit or "")[:20] or None,
        status="active",
        identity_state="confirmed",
        source="review_queue",
        note=fields.get("note"),
    )
    ensure_product_identity_fields(product)
    db.add(product)
    db.flush()
    return product


def _upsert_relationship(
    db: Session,
    source: Product,
    target: Product,
    *,
    relation_type: str,
    actor: str,
    decision_id: int,
    source_key: str,
) -> ProductRelationship:
    if relation_type in {"not_same", "same_family", "substitute"} and source.id > target.id:
        source, target = target, source
    relationship = db.scalar(
        select(ProductRelationship).where(
            ProductRelationship.source_product_id == source.id,
            ProductRelationship.target_product_id == target.id,
            ProductRelationship.relation_type == relation_type,
        )
    )
    if relationship is None:
        relationship = ProductRelationship(
            uuid=str(uuid.uuid4()),
            source_product_id=source.id,
            target_product_id=target.id,
            relation_type=relation_type,
            status="confirmed",
            method="human_review",
            score=Decimal("1"),
            decided_by=actor,
            decided_at=datetime.now(),
        )
        db.add(relationship)
        db.flush()
    else:
        relationship.status = "confirmed"
        relationship.method = "human_review"
        relationship.score = Decimal("1")
        relationship.decided_by = actor
        relationship.decided_at = datetime.now()
        relationship.version = int(relationship.version or 1) + 1
        relationship.updated_at = datetime.now()
    relationship.evidence_json = _canonical(
        {"source": "human_review", "decision_id": decision_id, "source_key": source_key}
    )
    return relationship


class _IdempotencyRace(Exception):
    pass


def _validate_idempotency_key(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
        raise ReviewError(
            422, "idempotency_required", "Chiave di idempotenza obbligatoria e valida."
        )
    return value.strip()


def _validate_actor(actor: Any) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise ReviewError(422, "invalid_actor", "Attore decisione non valido.")
    return actor.strip()[:80]


def _existing_decision(db: Session, idempotency_key: str) -> ProductMatchDecision | None:
    return db.scalar(
        select(ProductMatchDecision).where(
            ProductMatchDecision.idempotency_key == idempotency_key
        )
    )


def _check_idempotent_replay(
    db: Session,
    existing: ProductMatchDecision,
    fingerprint: str,
    *,
    reject_undone: bool = True,
) -> None:
    if _stored_request_fingerprint(existing) != fingerprint:
        raise ReviewError(
            409,
            "idempotency_conflict",
            "La chiave di idempotenza è già stata usata per una richiesta diversa.",
        )
    if reject_undone and existing.id not in _active_decision_ids(db):
        raise ReviewError(
            409,
            "idempotency_decision_undone",
            "La decisione con questa chiave è stata annullata: usa una nuova chiave per riapplicarla esplicitamente.",
        )


def _record_decision_or_race(db: Session, **kwargs: Any) -> ProductMatchDecision:
    try:
        decision, created = record_decision(db, **kwargs)
    except IntegrityError as error:
        db.rollback()
        raise _IdempotencyRace from error
    if not created:
        db.rollback()
        raise _IdempotencyRace
    return decision


def _commit_and_refresh_groups(db: Session) -> None:
    try:
        db.commit()
    except Exception:
        db.rollback()
        _refresh_groups_cache(db)
        raise
    _refresh_groups_cache(db)


def _touched_summary(
    *,
    product_ids: set[int],
    alias_ids: set[int],
    relationship_ids: set[int],
    match_ids: set[int],
    review_ids: set[int],
    row_ids: list[int],
    legacy_effect: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "products": sorted(product_ids),
        "aliases": sorted(alias_ids),
        "relationships": sorted(relationship_ids),
        "matches": sorted(match_ids),
        "review_items": sorted(review_ids),
        "invoice_rows": sorted(row_ids),
        "legacy_names": [str(legacy_effect.get("source"))] if legacy_effect else [],
    }


def _delta_touched(
    before: dict[str, Any],
    after: dict[str, Any],
    legacy_effect: dict[str, Any] | None,
) -> dict[str, Any]:
    """Entità realmente cambiate dalla decisione, per dipendenze undo."""

    touched: dict[str, set[Any]] = {
        key: set()
        for key in (
            "products",
            "aliases",
            "relationships",
            "matches",
            "review_items",
            "invoice_rows",
            "legacy_names",
        )
    }
    metric_fields = {
        "version",
        "impact_spend_eur",
        "impact_rows",
        "impact_suppliers",
        "impact_hotels",
        "last_seen_at",
        "priority_score",
        "score",
        "confidence_band",
        "case_type",
        "reasons_json",
        "algorithm_version",
    }
    for key in ("products", "aliases", "relationships", "matches", "review_items"):
        before_by_id = _snapshot_maps(before, key)
        after_by_id = _snapshot_maps(after, key)
        for entity_id, after_values in after_by_id.items():
            before_values = before_by_id.get(entity_id)
            if before_values is None or any(
                before_values.get(field) != after_values.get(field)
                for field in after_values
                if field not in metric_fields and field != "id"
            ):
                touched[key].add(entity_id)
    before_rows = _snapshot_maps(before, "invoice_rows")
    for row_id, after_values in _snapshot_maps(after, "invoice_rows").items():
        if (before_rows.get(row_id) or {}).get("product_id") != after_values.get(
            "product_id"
        ):
            touched["invoice_rows"].add(row_id)
    # Le righe il cui match è cambiato dipendono dalla decisione anche se
    # in shadow product_id non è ancora stato riempito.
    after_matches = _snapshot_maps(after, "matches")
    for match_id in touched["matches"]:
        row_id = (after_matches.get(match_id) or {}).get("invoice_row_id")
        if row_id is not None:
            touched["invoice_rows"].add(int(row_id))
    if legacy_effect:
        touched["legacy_names"].add(str(legacy_effect.get("source")))
    return {
        key: sorted(values, key=lambda value: str(value))
        for key, values in touched.items()
    }


def _apply_decision_locked(
    db: Session,
    item_id: int,
    payload: dict[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    actor = _validate_actor(actor)
    if not isinstance(payload, dict):
        raise ReviewError(422, "invalid_payload", "Payload decisione non valido.")
    idempotency_key = _validate_idempotency_key(payload.get("idempotency_key"))
    data = _validate_payload(payload)
    request_fingerprint = _request_fingerprint(
        "review_decision",
        actor,
        {
            "case_id": item_id,
            "action": data["action"],
            "target_product_id": data["target_product_id"],
            "snooze_days": data["snooze_days"],
            "reason": data["reason"],
            "product": data["product"],
            "expected_version": data["expected_version"],
            "preview_token": data["preview_token"],
        },
    )
    existing = _existing_decision(db, idempotency_key)
    if existing is not None:
        _check_idempotent_replay(db, existing, request_fingerprint)
        item = db.get(ProductReviewItem, item_id)
        return {
            "decision": serialize_decision(db, existing, include_undoable=True),
            "idempotent_replay": True,
            "case_id": item_id,
            "case_status": item.status if item else None,
            "case_version": item.version if item else None,
        }
    mode = _require_decisions_enabled(db)
    if data["expected_version"] is None:
        raise ReviewError(
            422,
            "expected_version_required",
            "Versione attesa del caso obbligatoria.",
        )
    if not data["preview_token"]:
        raise ReviewError(
            422,
            "preview_token_required",
            "Anteprima obbligatoria: genera l'anteprima e conferma quel payload.",
        )
    item = db.get(ProductReviewItem, item_id)
    if item is None:
        raise ReviewError(404, "case_not_found", "Caso identità prodotto non trovato.")
    context = _preview_context(db, item, payload)
    preview = context["preview"]
    if data["preview_token"] != preview["preview_token"]:
        raise ReviewError(
            409,
            "stale_preview",
            "L'anteprima non corrisponde più a caso, payload, modalità o righe: rigenerala prima di confermare.",
        )
    cluster: ClusterContext = context["cluster"]
    target: Product | None = context["target"]
    action = data["action"]
    related_items: list[ProductReviewItem] = context["related_items"]
    product_ids = {
        value
        for value in (item.candidate_product_id, target.id if target else None)
        if value
    }
    alias_ids = {alias.id for alias in context["aliases"]}
    relationship_ids = {
        rel.id
        for rel in db.scalars(
            select(ProductRelationship).where(
                or_(
                    ProductRelationship.source_product_id.in_(product_ids or {-1}),
                    ProductRelationship.target_product_id.in_(product_ids or {-1}),
                )
            )
        ).all()
    } if product_ids else set()
    before = _snapshot(
        db,
        product_ids={int(value) for value in product_ids},
        alias_ids=alias_ids,
        relationship_ids=relationship_ids,
        match_ids={match.id for match in cluster.matches.values()},
        review_ids={related.id for related in related_items},
        row_ids=cluster.row_ids,
    )
    claim = db.execute(
        update(ProductReviewItem)
        .where(
            ProductReviewItem.id == item.id,
            ProductReviewItem.version == data["expected_version"],
            ProductReviewItem.status.in_(("open", "applied", "snoozed")),
        )
        .values(
            version=data["expected_version"] + 1,
            updated_at=datetime.now(),
        )
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount != 1:
        db.rollback()
        raise ReviewError(
            409,
            "version_conflict",
            "Il caso è cambiato: ricarica la coda prima di decidere.",
            expected_version=data["expected_version"],
        )
    db.expire(item)
    item = db.get(ProductReviewItem, item_id)
    assert item is not None
    decision = _record_decision_or_race(
        db,
        action=DECISION_ACTIONS[action],
        actor=actor,
        reason=data["reason"],
        source_key=item.source_key,
        product_id=target.id if target and action != "variants" else None,
        related_product_id=target.id if target and action == "variants" else None,
        before_json=_canonical(before),
        evidence_json=_canonical(
            {
                "request_fingerprint": request_fingerprint,
                "preview": preview,
                "case_id": item.id,
            }
        ),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
    )

    source_product: Product | None = None
    alias: ProductAlias | None = None
    relationship: ProductRelationship | None = None
    now = datetime.now()
    if action == "snooze":
        for related in related_items:
            if related.id == item.id:
                related.status = "snoozed"
                related.snoozed_until = now + timedelta(days=data["snooze_days"])
                related.decision_id = decision.id
            elif related.status in {"open", "applied", "snoozed"}:
                # Un solo keeper snoozed per cluster: gli altri candidati
                # diventano stale e il matcher trasferisce il keeper se il
                # candidato cambia, senza aggirare il rimando.
                related.status = "stale"
                related.snoozed_until = None
                related.decision_id = decision.id
                related.version = int(related.version or 1) + 1
            else:
                continue
            related.updated_at = now
    elif action == "different":
        assert target is not None
        alias = _upsert_alias(
            db,
            cluster,
            target,
            status="rejected",
            actor=actor,
            decision_id=decision.id,
            aliases=context["aliases"],
        )
        decision.alias_id = alias.id
        for row in cluster.rows:
            previous_product_id = row.product_id
            previous_match = cluster.matches.get(row.id)
            previous_filled_by = (
                "human_review"
                if _human_filled(previous_match, row)
                else "product_identity_v1"
                if _matcher_filled(previous_match, row)
                else None
            )
            match = previous_match
            if match is None:
                match = InvoiceRowMatch(invoice_row_id=row.id)
                db.add(match)
                cluster.matches[row.id] = match
            cleared = bool(mode == "on" and previous_product_id is not None)
            # In shadow il collegamento tracciato resta visibile finché non
            # si passa a on: registra esplicitamente quale riempimento
            # originario andrà azzerato allora. Senza pending, una sync
            # successiva non deve cancellare un ricollegamento più recente.
            pending_clear_product_id = (
                previous_product_id
                if (
                    mode != "on"
                    and previous_product_id is not None
                    and previous_filled_by is not None
                )
                else None
            )
            if mode == "on":
                row.product_id = None
            match.product_id = None
            match.alias_id = alias.id
            match.status = "rejected"
            match.method = "human_review"
            match.score = Decimal("1")
            match.algorithm_version = REVIEW_ALGORITHM_VERSION
            match.decided_by = actor
            match.decided_at = now
            match.evidence_json = _canonical(
                {
                    "source": "human_review",
                    "decision_id": decision.id,
                    "source_key": item.source_key,
                    "rejected_product_id": target.id,
                    "filled_product_id": False,
                    "filled_by": None,
                    "cleared_product_id": cleared,
                    "pending_clear_product_id": pending_clear_product_id,
                    "previous_product_id": previous_product_id,
                    "previous_filled_by": previous_filled_by,
                    "mode_at_decision": mode,
                }
            )
            match.version = int(match.version or 1) + 1 if match.id else 1
            match.updated_at = now
        for related in related_items:
            if related.id == item.id or (
                related.candidate_product_id == target.id
                and related.status in {"open", "applied", "snoozed"}
            ):
                related.status = "resolved"
                related.snoozed_until = None
                related.decision_id = decision.id
                if related.id != item.id:
                    related.version = int(related.version or 1) + 1
                related.updated_at = now
    else:
        if action == "create":
            source_product = _create_product_from_cluster(db, cluster, data["product"])
            target = source_product
            decision.product_id = target.id
        elif action == "variants":
            assert target is not None
            source_product = _create_product_from_cluster(db, cluster, data["product"])
            decision.product_id = source_product.id
            decision.related_product_id = target.id
            relationship = _upsert_relationship(
                db,
                source_product,
                target,
                relation_type="variant_of",
                actor=actor,
                decision_id=decision.id,
                source_key=item.source_key,
            )
            target = source_product
        assert target is not None
        if target.identity_state != "confirmed":
            target.identity_state = "confirmed"
            target.version = int(target.version or 1) + 1
            target.updated_at = now
        alias = _upsert_alias(
            db,
            cluster,
            target,
            status="confirmed",
            actor=actor,
            decision_id=decision.id,
            aliases=context["aliases"],
        )
        decision.alias_id = alias.id
        for row in cluster.rows:
            previous_product_id = row.product_id
            previous_match = cluster.matches.get(row.id)
            previous_filled_by = (
                "human_review"
                if _human_filled(previous_match, row)
                else "product_identity_v1"
                if _matcher_filled(previous_match, row)
                else None
            )
            match = previous_match
            if match is None:
                match = InvoiceRowMatch(invoice_row_id=row.id)
                db.add(match)
                cluster.matches[row.id] = match
            if mode == "on":
                row.product_id = target.id
            filled = bool(
                mode == "on"
                or (
                    previous_product_id is not None
                    and previous_filled_by is not None
                )
            )
            match.product_id = target.id
            match.alias_id = alias.id
            match.status = "confirmed"
            match.method = "human_review"
            match.score = Decimal("1")
            match.algorithm_version = REVIEW_ALGORITHM_VERSION
            match.decided_by = actor
            match.decided_at = now
            match.evidence_json = _canonical(
                {
                    "source": "human_review",
                    "decision_id": decision.id,
                    "source_key": item.source_key,
                    "filled_product_id": filled,
                    "filled_by": "human_review" if filled else None,
                    "previous_product_id": previous_product_id,
                    "previous_filled_by": previous_filled_by,
                    "mode_at_decision": mode,
                }
            )
            match.version = int(match.version or 1) + 1 if match.id else 1
            match.updated_at = now
        for related in related_items:
            if related.status in {"open", "applied", "snoozed"}:
                related.status = "resolved"
                related.snoozed_until = None
                related.decision_id = decision.id
                if related.id != item.id:
                    related.version = int(related.version or 1) + 1
                related.updated_at = now

    legacy_effect = context["legacy_effect"]
    if (
        mode == "on"
        and action != "snooze"
        and context["groups_valid"]
        and context["provenance_valid"]
        and context["groups_after"] != context["groups"]
    ):
        setting = db.get(AppSetting, "product_groups")
        value = json.dumps(context["groups_after"], ensure_ascii=False)
        if setting is None:
            db.add(AppSetting(key="product_groups", value=value))
        else:
            setting.value = value
        provenance = dict(context["provenance"])
        provenance[str(decision.id)] = {
            "effect": legacy_effect,
            "before": context["groups"],
            "after": context["groups_after"],
        }
        _save_group_provenance(db, provenance)

    db.flush()
    after_product_ids = (
        {int(value) for value in product_ids}
        | ({source_product.id} if source_product else set())
        | ({target.id} if target else set())
    )
    after_alias_ids = alias_ids | ({alias.id} if alias else set())
    after_relationship_ids = relationship_ids | (
        {relationship.id} if relationship else set()
    )
    after_match_ids = {
        match.id for match in cluster.matches.values() if match.id
    }
    after_review_ids = {related.id for related in related_items}
    after_snapshot = _snapshot(
        db,
        product_ids=after_product_ids,
        alias_ids=after_alias_ids,
        relationship_ids=after_relationship_ids,
        match_ids=after_match_ids,
        review_ids=after_review_ids,
        row_ids=cluster.row_ids,
    )
    touched = _delta_touched(before, after_snapshot, legacy_effect)
    related_product = (
        db.get(Product, decision.related_product_id)
        if decision.related_product_id
        else None
    )
    summary = {
        "action": action,
        "mode": mode,
        "case_id": item.id,
        "representative_description": cluster.representative,
        "legacy_source_name": cluster.normalized,
        "legacy_effect": legacy_effect,
        "product_name": target.nome_canonico if target else None,
        "related_product_name": related_product.nome_canonico
        if related_product
        else None,
        "affected_rows": preview["affected_rows"],
        "affected_spend_eur": preview["affected_spend_eur"],
        "changed_rows": preview["changed_rows"],
        "changed_spend_eur": preview["changed_spend_eur"],
        "excluded_rows": preview["excluded_rows"],
        "snooze_days": data["snooze_days"] if action == "snooze" else None,
        "snoozed_until": item.snoozed_until.isoformat() if item.snoozed_until else None,
        "touched": touched,
    }
    decision.after_json = _canonical({"summary": summary, "snapshot": after_snapshot})
    decision.evidence_json = _canonical(
        {
            "request_fingerprint": request_fingerprint,
            "preview": preview,
            "case_id": item.id,
            "touched": touched,
        }
    )
    _commit_and_refresh_groups(db)
    db.refresh(item)
    db.refresh(decision)
    return {
        "decision": serialize_decision(db, decision, include_undoable=True),
        "idempotent_replay": False,
        "case_id": item.id,
        "case_status": item.status,
        "case_version": item.version,
        "preview": preview,
    }


def apply_decision(
    db: Session,
    item: ProductReviewItem,
    payload: dict[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    item_id = int(item.id)
    with _identity_write_lock(db):
        try:
            return _apply_decision_locked(db, item_id, payload, actor=actor)
        except _IdempotencyRace:
            db.rollback()
            return _apply_decision_locked(db, item_id, payload, actor=actor)
        except IntegrityError:
            db.rollback()
            key = payload.get("idempotency_key") if isinstance(payload, dict) else None
            if isinstance(key, str) and _existing_decision(db, key.strip()):
                return _apply_decision_locked(db, item_id, payload, actor=actor)
            raise
        except Exception:
            db.rollback()
            _refresh_groups_cache(db)
            raise


def _create_product_locked(
    db: Session,
    fields: dict[str, Any],
    *,
    actor: str,
    idempotency_key: str,
) -> dict[str, Any]:
    actor = _validate_actor(actor)
    idempotency_key = _validate_idempotency_key(idempotency_key)
    if not isinstance(fields, dict):
        raise ReviewError(422, "invalid_product", "Dati prodotto non validi.")
    clean_fields = _validate_product_fields(
        {key: value for key, value in fields.items() if key != "idempotency_key"}
    )
    if not clean_fields.get("name"):
        raise ReviewError(422, "invalid_product", "Il nome del prodotto è obbligatorio.")
    request_fingerprint = _request_fingerprint(
        "create_product", actor, clean_fields
    )
    existing = _existing_decision(db, idempotency_key)
    if existing is not None:
        _check_idempotent_replay(db, existing, request_fingerprint)
        product = db.get(Product, existing.product_id) if existing.product_id else None
        if product is None or product.status != "active":
            raise ReviewError(
                409,
                "idempotency_decision_undone",
                "Il prodotto creato con questa chiave non è più attivo.",
            )
        return {
            "product": _product_payload(product),
            "decision": serialize_decision(db, existing, include_undoable=True),
            "idempotent_replay": True,
        }
    mode = _require_decisions_enabled(db)
    before = _snapshot(
        db,
        product_ids=set(),
        alias_ids=set(),
        relationship_ids=set(),
        match_ids=set(),
        review_ids=set(),
        row_ids=[],
    )
    decision = _record_decision_or_race(
        db,
        action="create_product",
        actor=actor,
        before_json=_canonical(before),
        evidence_json=_canonical(
            {"mode": mode, "request_fingerprint": request_fingerprint}
        ),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
    )
    product = Product(
        uuid=str(uuid.uuid4()),
        nome_canonico=clean_fields["name"],
        nome_normalizzato=normalize_text(clean_fields["name"]),
        categoria=clean_fields.get("category"),
        sottocategoria=clean_fields.get("subcategory"),
        marca=clean_fields.get("brand"),
        gusto=clean_fields.get("flavor"),
        contenuto_quantita=_decimal(clean_fields.get("content_quantity")),
        contenuto_unita=clean_fields.get("content_unit"),
        pezzi_confezione=clean_fields.get("pack_count"),
        unita_vendita=clean_fields.get("sale_unit"),
        unita_base=(clean_fields.get("sale_unit") or "")[:20] or None,
        status="active",
        identity_state="confirmed",
        source="review_queue",
        note=clean_fields.get("note"),
    )
    ensure_product_identity_fields(product)
    db.add(product)
    db.flush()
    decision.product_id = product.id
    after = _snapshot(
        db,
        product_ids={product.id},
        alias_ids=set(),
        relationship_ids=set(),
        match_ids=set(),
        review_ids=set(),
        row_ids=[],
    )
    touched = _touched_summary(
        product_ids={product.id},
        alias_ids=set(),
        relationship_ids=set(),
        match_ids=set(),
        review_ids=set(),
        row_ids=[],
        legacy_effect=None,
    )
    decision.after_json = _canonical(
        {
            "summary": {
                "action": "create",
                "mode": mode,
                "product_name": product.nome_canonico,
                "touched": touched,
            },
            "snapshot": after,
        }
    )
    decision.evidence_json = _canonical(
        {
            "mode": mode,
            "request_fingerprint": request_fingerprint,
            "touched": touched,
        }
    )
    _commit_and_refresh_groups(db)
    return {
        "product": _product_payload(product),
        "decision": serialize_decision(db, decision, include_undoable=True),
        "idempotent_replay": False,
    }


def create_product(
    db: Session, fields: dict[str, Any], *, actor: str, idempotency_key: str
) -> dict[str, Any]:
    with _identity_write_lock(db):
        try:
            return _create_product_locked(
                db, fields, actor=actor, idempotency_key=idempotency_key
            )
        except _IdempotencyRace:
            db.rollback()
            return _create_product_locked(
                db, fields, actor=actor, idempotency_key=idempotency_key
            )
        except IntegrityError:
            db.rollback()
            if isinstance(idempotency_key, str) and _existing_decision(
                db, idempotency_key.strip()
            ):
                return _create_product_locked(
                    db, fields, actor=actor, idempotency_key=idempotency_key
                )
            raise
        except Exception:
            db.rollback()
            _refresh_groups_cache(db)
            raise


def _created_product_external_references(
    db: Session, product_id: int, after_snapshot: dict[str, Any]
) -> int:
    allowed_alias_ids = {
        int(item["id"]) for item in after_snapshot.get("aliases") or []
    }
    allowed_match_ids = {
        int(item["id"]) for item in after_snapshot.get("matches") or []
    }
    allowed_relationship_ids = {
        int(item["id"]) for item in after_snapshot.get("relationships") or []
    }
    allowed_review_ids = {
        int(item["id"]) for item in after_snapshot.get("review_items") or []
    }
    allowed_row_ids = {
        int(item["id"]) for item in after_snapshot.get("invoice_rows") or []
    }
    references = 0
    references += int(
        db.scalar(
            select(func.count())
            .select_from(ProductConfig)
            .where(ProductConfig.product_id == product_id)
        )
        or 0
    )
    references += int(
        db.scalar(
            select(func.count())
            .select_from(ProductTracking)
            .where(ProductTracking.product_id == product_id)
        )
        or 0
    )
    references += int(
        db.scalar(
            select(func.count())
            .select_from(InvoiceRow)
            .where(
                InvoiceRow.product_id == product_id,
                InvoiceRow.id.notin_(allowed_row_ids or {-1}),
            )
        )
        or 0
    )
    references += int(
        db.scalar(
            select(func.count())
            .select_from(InvoiceRowMatch)
            .where(
                InvoiceRowMatch.product_id == product_id,
                InvoiceRowMatch.id.notin_(allowed_match_ids or {-1}),
            )
        )
        or 0
    )
    references += int(
        db.scalar(
            select(func.count())
            .select_from(ProductAlias)
            .where(
                ProductAlias.product_id == product_id,
                ProductAlias.id.notin_(allowed_alias_ids or {-1}),
            )
        )
        or 0
    )
    references += int(
        db.scalar(
            select(func.count())
            .select_from(ProductRelationship)
            .where(
                or_(
                    ProductRelationship.source_product_id == product_id,
                    ProductRelationship.target_product_id == product_id,
                ),
                ProductRelationship.id.notin_(allowed_relationship_ids or {-1}),
            )
        )
        or 0
    )
    references += int(
        db.scalar(
            select(func.count())
            .select_from(ProductReviewItem)
            .where(
                or_(
                    ProductReviewItem.candidate_product_id == product_id,
                    ProductReviewItem.related_product_id == product_id,
                ),
                ProductReviewItem.id.notin_(allowed_review_ids or {-1}),
            )
        )
        or 0
    )
    return references


def _undo_decision_locked(
    db: Session,
    decision_id: int,
    *,
    actor: str,
    idempotency_key: str,
) -> dict[str, Any]:
    actor = _validate_actor(actor)
    idempotency_key = _validate_idempotency_key(idempotency_key)
    request_fingerprint = _request_fingerprint(
        "undo_decision", actor, {"decision_id": decision_id}
    )
    existing = _existing_decision(db, idempotency_key)
    if existing is not None:
        _check_idempotent_replay(
            db, existing, request_fingerprint, reject_undone=False
        )
        return {
            "decision": serialize_decision(db, existing),
            "undone_decision_id": decision_id,
            "idempotent_replay": True,
        }
    mode = _require_decisions_enabled(db)
    decision = db.get(ProductMatchDecision, decision_id)
    if decision is None:
        raise ReviewError(404, "decision_not_found", "Decisione non trovata.")
    if decision.action not in UNDOABLE_ACTIONS:
        raise ReviewError(
            409, "not_undoable", "Questa decisione non può essere annullata dalla coda."
        )
    if decision.id not in _active_decision_ids(db):
        raise ReviewError(409, "already_undone", "La decisione è già stata annullata.")
    blockers = _dependency_blockers(db, decision)
    if blockers:
        raise ReviewError(
            409,
            "undo_blocked_by_dependencies",
            "Annulla prima le decisioni dipendenti, in ordine inverso.",
            blocked_by=[item.id for item in blockers],
        )
    before = _parse_json(decision.before_json)
    after = _parse_json(decision.after_json)
    after_snapshot = (
        after.get("snapshot") if isinstance(after.get("snapshot"), dict) else {}
    )
    if not before or not after_snapshot:
        raise ReviewError(
            409, "undo_snapshot_missing", "Snapshot di annullamento non disponibile."
        )
    before_product_ids = {
        int(item["id"]) for item in before.get("products") or []
    }
    created_product_ids = {
        int(item["id"]) for item in after_snapshot.get("products") or []
    } - before_product_ids
    for product_id in created_product_ids:
        if _created_product_external_references(db, product_id, after_snapshot):
            raise ReviewError(
                409,
                "undo_blocked_by_references",
                "Il prodotto creato ha riferimenti successivi collegati: rimuovili prima dell'annullamento.",
                product_id=product_id,
            )
    current_snapshot = _snapshot(
        db,
        product_ids={
            int(item["id"]) for item in after_snapshot.get("products") or []
        },
        alias_ids={int(item["id"]) for item in after_snapshot.get("aliases") or []},
        relationship_ids={
            int(item["id"]) for item in after_snapshot.get("relationships") or []
        },
        match_ids={int(item["id"]) for item in after_snapshot.get("matches") or []},
        review_ids={
            int(item["id"]) for item in after_snapshot.get("review_items") or []
        },
        row_ids=[
            int(item["id"]) for item in after_snapshot.get("invoice_rows") or []
        ],
    )
    divergences = _undo_divergences(
        db, decision, before, after_snapshot, current_snapshot, mode=mode
    )
    if divergences:
        raise ReviewError(
            409,
            "undo_state_changed",
            "Lo stato è cambiato dopo la decisione: undo bloccato per non sovrascrivere modifiche successive.",
            divergences=divergences[:50],
        )
    touched = _decision_touched(decision)
    touched_summary = {
        key: sorted(values, key=lambda value: str(value))
        for key, values in touched.items()
    }
    undo = _record_decision_or_race(
        db,
        action="undo",
        actor=actor,
        source_key=decision.source_key,
        product_id=decision.product_id,
        related_product_id=decision.related_product_id,
        alias_id=decision.alias_id,
        before_json=_canonical(current_snapshot),
        evidence_json=_canonical(
            {
                "undo_of_id": decision.id,
                "request_fingerprint": request_fingerprint,
                "touched": touched_summary,
            }
        ),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
        undo_of_id=decision.id,
    )
    _restore_snapshot(db, before, after_snapshot, decision=decision)
    undo.after_json = _canonical(
        {
            "summary": {
                "action": "undo",
                "undone_decision_id": decision.id,
                "product_name": (after.get("summary") or {}).get("product_name"),
                "touched": touched_summary,
            },
            "snapshot": before,
        }
    )
    _commit_and_refresh_groups(db)
    return {
        "decision": serialize_decision(db, undo),
        "undone_decision_id": decision.id,
        "idempotent_replay": False,
    }


def undo_decision(
    db: Session, decision: ProductMatchDecision, *, actor: str, idempotency_key: str
) -> dict[str, Any]:
    decision_id = int(decision.id)
    with _identity_write_lock(db):
        try:
            return _undo_decision_locked(
                db, decision_id, actor=actor, idempotency_key=idempotency_key
            )
        except _IdempotencyRace:
            db.rollback()
            return _undo_decision_locked(
                db, decision_id, actor=actor, idempotency_key=idempotency_key
            )
        except IntegrityError:
            db.rollback()
            if isinstance(idempotency_key, str) and _existing_decision(
                db, idempotency_key.strip()
            ):
                return _undo_decision_locked(
                    db, decision_id, actor=actor, idempotency_key=idempotency_key
                )
            raise
        except Exception:
            db.rollback()
            _refresh_groups_cache(db)
            raise


def sync_human_identity_links(db: Session, mode: str) -> dict[str, int]:
    filled = cleared = adopted = 0
    matches = db.scalars(
        select(InvoiceRowMatch).where(
            InvoiceRowMatch.method == "human_review",
            InvoiceRowMatch.status.in_(("confirmed", "rejected")),
        )
    ).all()
    for match in matches:
        row = db.get(InvoiceRow, match.invoice_row_id)
        if row is None:
            continue
        evidence = _parse_json(match.evidence_json)
        previous_product_id = row.product_id
        tracked = _tracked_filled(match, row)
        if match.status == "rejected":
            # Solo il passaggio a on applica il rifiuto a product_id.
            # In shadow/off il riempimento tracciato preesistente resta, e
            # un ricollegamento successivo a un rifiuto già applicato non
            # viene mai cancellato per semplice uguaglianza col vecchio id.
            pending_clear_product_id = evidence.get("pending_clear_product_id")
            if pending_clear_product_id is None and (
                evidence.get("mode_at_decision") == "shadow"
                and not evidence.get("cleared_product_id")
                and evidence.get("previous_filled_by") is not None
            ):
                # Evidenza scritta prima del campo pending esplicito.
                pending_clear_product_id = evidence.get("previous_product_id")
            if (
                mode == "on"
                and pending_clear_product_id is not None
                and row.product_id == pending_clear_product_id
            ):
                row.product_id = None
                evidence.update(
                    {
                        "filled_product_id": False,
                        "filled_by": None,
                        "cleared_product_id": True,
                        "pending_clear_product_id": None,
                        "previous_product_id": previous_product_id,
                    }
                )
                match.evidence_json = _canonical(evidence)
                match.version = int(match.version or 1) + 1
                match.updated_at = datetime.now()
                cleared += 1
            continue
        if match.product_id is None:
            continue
        product = db.get(Product, match.product_id)
        if product is None or product.status != "active":
            continue
        if mode == "on":
            if row.product_id is None or (
                row.product_id != product.id and tracked
            ):
                row.product_id = product.id
                evidence.update(
                    {
                        "filled_product_id": True,
                        "filled_by": "human_review",
                        "previous_product_id": previous_product_id,
                    }
                )
                match.evidence_json = _canonical(evidence)
                match.version = int(match.version or 1) + 1
                match.updated_at = datetime.now()
                filled += 1
            elif row.product_id == product.id and tracked and not _human_filled(
                match, row
            ):
                evidence.update(
                    {
                        "filled_product_id": True,
                        "filled_by": "human_review",
                        "previous_product_id": previous_product_id,
                        "previous_filled_by": evidence.get("filled_by"),
                    }
                )
                match.evidence_json = _canonical(evidence)
                match.version = int(match.version or 1) + 1
                match.updated_at = datetime.now()
                adopted += 1
        elif (
            row.product_id == product.id
            and evidence.get("filled_product_id")
            and evidence.get("filled_by") == "human_review"
        ):
            row.product_id = None
            evidence.update(
                {
                    "filled_product_id": False,
                    "filled_by": None,
                    "previous_product_id": previous_product_id,
                }
            )
            match.evidence_json = _canonical(evidence)
            match.version = int(match.version or 1) + 1
            match.updated_at = datetime.now()
            cleared += 1
    return {"filled": filled, "cleared": cleared, "adopted": adopted}


def sync_legacy_groups(db: Session, mode: str) -> dict[str, int]:
    groups, groups_valid = _load_groups(db)
    provenance, provenance_valid = _load_group_provenance(db)
    result = {"groups_applied": 0, "groups_rolled_back": 0, "groups_conflicts": 0}
    if not groups_valid or not provenance_valid:
        result["groups_conflicts"] = 1
        return result
    if mode == "on":
        decisions = db.scalars(
            select(ProductMatchDecision).order_by(ProductMatchDecision.id)
        ).all()
        active = _active_decision_ids(db, decisions)
        changed = False
        for decision in decisions:
            if decision.id not in active or decision.action not in UNDOABLE_ACTIONS:
                continue
            effect = _decision_legacy_effect(decision)
            if not effect:
                continue
            groups_after = _groups_after(
                groups,
                str(effect.get("action")),
                str(effect.get("source")),
                str(effect.get("target")),
            )
            if groups_after != groups:
                provenance[str(decision.id)] = {
                    "effect": effect,
                    "before": groups,
                    "after": groups_after,
                }
                groups = groups_after
                changed = True
                result["groups_applied"] += 1
        if changed:
            setting = db.get(AppSetting, "product_groups")
            value = json.dumps(groups, ensure_ascii=False)
            if setting is None:
                db.add(AppSetting(key="product_groups", value=value))
            else:
                setting.value = value
            _save_group_provenance(db, provenance)
        return result

    changed = False
    for decision_id in sorted(provenance, key=lambda value: int(value), reverse=True):
        entry = provenance.get(decision_id)
        if not isinstance(entry, dict):
            result["groups_conflicts"] += 1
            continue
        inverse = _groups_inverse(
            groups,
            entry,
            known_names=_known_group_names(
                provenance, exclude_decision_id=int(decision_id)
            ),
        )
        if inverse is None:
            result["groups_conflicts"] += 1
            continue
        if inverse != groups:
            groups = inverse
            result["groups_rolled_back"] += 1
            changed = True
        provenance.pop(decision_id, None)
        changed = True
    if changed:
        setting = db.get(AppSetting, "product_groups")
        if not groups and setting is not None:
            db.delete(setting)
        elif setting is None:
            db.add(
                AppSetting(
                    key="product_groups",
                    value=json.dumps(groups, ensure_ascii=False),
                )
            )
        else:
            setting.value = json.dumps(groups, ensure_ascii=False)
        _save_group_provenance(db, provenance)
    return result


def sync_human_identity(db: Session, mode: str) -> dict[str, int]:
    return {
        **sync_human_identity_links(db, mode),
        **sync_legacy_groups(db, mode),
    }


def _set_identity_mode_locked(
    db: Session,
    mode: Any,
    *,
    actor: str,
    idempotency_key: str | None = None,
    before_commit=None,
) -> dict[str, Any]:
    actor = _validate_actor(actor)
    if not isinstance(mode, str):
        raise ReviewError(422, "invalid_mode", "Modalità identità prodotto non valida.")
    normalized = mode.strip().lower()
    if normalized not in {"off", "shadow", "on"}:
        raise ReviewError(422, "invalid_mode", "Modalità identità prodotto non valida.")
    key = (
        _validate_idempotency_key(idempotency_key)
        if idempotency_key is not None
        else None
    )
    request_fingerprint = _request_fingerprint(
        "set_identity_mode", actor, {"mode": normalized}
    )
    current = get_product_identity_mode(db)
    if key:
        existing = _existing_decision(db, key)
        if existing is not None:
            _check_idempotent_replay(
                db, existing, request_fingerprint, reject_undone=False
            )
            if current != normalized:
                raise ReviewError(
                    409,
                    "idempotency_conflict",
                    "La modalità è cambiata dopo questa richiesta: usa una nuova chiave per riapplicarla.",
                )
            summary = _decision_summary(existing)
            return {
                "mode": current,
                "previous_mode": summary.get("previous_mode", current),
                "sync": summary.get("sync") or {},
                "decision_id": existing.id,
                "idempotent_replay": True,
            }
    previous = current
    set_product_identity_mode(db, normalized)
    sync = sync_human_identity(db, normalized)
    import_report = before_commit(db) if before_commit is not None else None
    if before_commit is not None:
        second_sync = sync_human_identity(db, normalized)
        for name, value in second_sync.items():
            sync[name] = int(sync.get(name) or 0) + int(value or 0)
    decision = None
    if normalized != previous or key:
        decision = _record_decision_or_race(
            db,
            action="set_identity_mode",
            actor=actor,
            before_json=_canonical({"mode": previous}),
            after_json=_canonical(
                {
                    "summary": {
                        "mode": normalized,
                        "previous_mode": previous,
                        "sync": sync,
                        "import": import_report,
                    }
                }
            ),
            evidence_json=_canonical(
                {"mode": normalized, "request_fingerprint": request_fingerprint}
            ),
            algorithm_version=REVIEW_ALGORITHM_VERSION,
            idempotency_key=key,
        )
    _commit_and_refresh_groups(db)
    return {
        "mode": normalized,
        "previous_mode": previous,
        "sync": sync,
        "import": import_report,
        "decision_id": decision.id if decision else None,
        "idempotent_replay": False,
    }


def set_identity_mode(
    db: Session,
    mode: str,
    *,
    actor: str,
    idempotency_key: str | None = None,
    before_commit=None,
) -> dict[str, Any]:
    with _identity_write_lock(db):
        try:
            return _set_identity_mode_locked(
                db,
                mode,
                actor=actor,
                idempotency_key=idempotency_key,
                before_commit=before_commit,
            )
        except _IdempotencyRace:
            db.rollback()
            _refresh_groups_cache(db)
            return _set_identity_mode_locked(
                db,
                mode,
                actor=actor,
                idempotency_key=idempotency_key,
                before_commit=before_commit,
            )
        except IntegrityError:
            db.rollback()
            _refresh_groups_cache(db)
            if isinstance(idempotency_key, str) and _existing_decision(
                db, idempotency_key.strip()
            ):
                return _set_identity_mode_locked(
                    db,
                    mode,
                    actor=actor,
                    idempotency_key=idempotency_key,
                    before_commit=before_commit,
                )
            raise
        except Exception:
            db.rollback()
            _refresh_groups_cache(db)
            raise
