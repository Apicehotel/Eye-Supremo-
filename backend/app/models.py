import uuid
from datetime import date as date_type, datetime
from decimal import Decimal
from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy import event
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship
from .database import Base


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    ragione_sociale: Mapped[str] = mapped_column(String(180), index=True)
    partita_iva: Mapped[str | None] = mapped_column(String(20), unique=True)
    codice_fiscale: Mapped[str | None] = mapped_column(String(24))
    indirizzo: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(String(180))
    telefono: Mapped[str | None] = mapped_column(String(40))
    note: Mapped[str | None] = mapped_column(Text)
    invoices: Mapped[list["Invoice"]] = relationship(back_populates="supplier")


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    nome: Mapped[str] = mapped_column(String(100), unique=True)


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    nome_canonico: Mapped[str] = mapped_column(String(240), index=True)
    nome_normalizzato: Mapped[str | None] = mapped_column(String(300), index=True)
    categoria: Mapped[str | None] = mapped_column(String(100), index=True)
    sottocategoria: Mapped[str | None] = mapped_column(String(100))
    marca: Mapped[str | None] = mapped_column(String(100), index=True)
    gusto: Mapped[str | None] = mapped_column(String(120), index=True)
    contenuto_quantita: Mapped[Decimal | None] = mapped_column(Numeric(14, 4))
    contenuto_unita: Mapped[str | None] = mapped_column(String(20), index=True)
    pezzi_confezione: Mapped[int | None] = mapped_column(Integer)
    unita_vendita: Mapped[str | None] = mapped_column(String(30))
    codice: Mapped[str | None] = mapped_column(String(80), index=True)
    unita_base: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    merged_into_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    identity_state: Mapped[str] = mapped_column(String(20), default="provisional", index=True)
    source: Mapped[str | None] = mapped_column(String(40), index=True)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)
    __table_args__ = (
        Index("ix_products_status_normalized", "status", "nome_normalizzato"),
        Index("ix_products_identity_attrs", "marca", "gusto", "contenuto_unita", "contenuto_quantita"),
    )


class ProductAlias(Base):
    __tablename__ = "product_aliases"
    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), index=True)
    descrizione: Mapped[str] = mapped_column(Text, index=True)
    normalized: Mapped[str] = mapped_column(Text, index=True)
    supplier_code: Mapped[str | None] = mapped_column(String(500))
    supplier_code_normalized: Mapped[str | None] = mapped_column(String(500), index=True)
    scope: Mapped[str] = mapped_column(String(20), default="global", index=True)
    status: Mapped[str] = mapped_column(String(20), default="suggested", index=True)
    # Compatibilità Fase 0/versioni precedenti: sincronizzato con status.
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    method: Mapped[str | None] = mapped_column(String(60), index=True)
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    algorithm_version: Mapped[str | None] = mapped_column(String(40))
    evidence_json: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    valid_from: Mapped[date_type | None] = mapped_column(Date)
    valid_to: Mapped[date_type | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)
    __table_args__ = (
        # Stessa descrizione ammessa per fornitori diversi e globale+supplier;
        # duplicato reale solo a parità di ambito, fornitore e codice.
        Index(
            "uq_product_aliases_identity_scope",
            "product_id",
            "normalized",
            "scope",
            text("coalesce(supplier_id, -1)"),
            text("coalesce(supplier_code_normalized, '')"),
            unique=True,
        ),
        Index("ix_product_aliases_supplier_code_status", "supplier_id", "supplier_code_normalized", "status"),
        Index("ix_product_aliases_normalized_status", "normalized", "status"),
        Index("ix_product_aliases_product_status", "product_id", "status"),
    )


class Invoice(Base):
    __tablename__ = "invoices"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    numero: Mapped[str] = mapped_column(String(80), index=True)
    data: Mapped[date_type] = mapped_column(Date, index=True)
    imponibile: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    iva: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    totale: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0, index=True)
    valuta: Mapped[str] = mapped_column(String(3), default="EUR")
    file_originale: Mapped[str | None] = mapped_column(String(500))
    hash_file: Mapped[str | None] = mapped_column(String(64), index=True)
    stato_importazione: Mapped[str] = mapped_column(String(30), default="confermata", index=True)
    testo_estratto: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    supplier: Mapped[Supplier] = relationship(back_populates="invoices")
    rows: Mapped[list["InvoiceRow"]] = relationship(back_populates="invoice", cascade="all, delete-orphan")
    meta: Mapped["InvoiceMeta | None"] = relationship(back_populates="invoice", uselist=False, cascade="all, delete-orphan")
    __table_args__ = (Index("ix_invoice_supplier_date", "supplier_id", "data"),)


class InvoiceRow(Base):
    __tablename__ = "invoice_rows"
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    descrizione_originale: Mapped[str] = mapped_column(Text)
    descrizione_normalizzata: Mapped[str] = mapped_column(String(300), index=True)
    codice_articolo_fornitore: Mapped[str | None] = mapped_column(String(500))
    codice_articolo_normalizzato: Mapped[str | None] = mapped_column(String(500), index=True)
    quantita: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=1)
    unita_originale: Mapped[str | None] = mapped_column(String(30))
    unita_normalizzata: Mapped[str | None] = mapped_column(String(20), index=True)
    prezzo_unitario: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=0)
    totale_riga: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    aliquota_iva: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    prezzo_normalizzato: Mapped[Decimal | None] = mapped_column(Numeric(14, 4))
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), default=1)
    invoice: Mapped[Invoice] = relationship(back_populates="rows")
    product: Mapped[Product | None] = relationship()
    policy: Mapped["InvoiceRowPolicy | None"] = relationship(back_populates="row", uselist=False, cascade="all, delete-orphan")


class InvoiceRowMatch(Base):
    __tablename__ = "invoice_row_matches"
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_row_id: Mapped[int] = mapped_column(
        ForeignKey("invoice_rows.id", ondelete="CASCADE"), unique=True, index=True
    )
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    alias_id: Mapped[int | None] = mapped_column(ForeignKey("product_aliases.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="unmatched", index=True)
    method: Mapped[str] = mapped_column(String(60), default="legacy_unknown", index=True)
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    algorithm_version: Mapped[str | None] = mapped_column(String(40))
    evidence_json: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ProductMatchDecision(Base):
    __tablename__ = "product_match_decisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    action: Mapped[str] = mapped_column(String(40), index=True)
    actor: Mapped[str] = mapped_column(String(80), default="system")
    reason: Mapped[str | None] = mapped_column(Text)
    source_key: Mapped[str | None] = mapped_column(String(300), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    related_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    alias_id: Mapped[int | None] = mapped_column(ForeignKey("product_aliases.id"), index=True)
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    evidence_json: Mapped[str | None] = mapped_column(Text)
    algorithm_version: Mapped[str | None] = mapped_column(String(40))
    idempotency_key: Mapped[str | None] = mapped_column(String(120), unique=True, index=True)
    undo_of_id: Mapped[int | None] = mapped_column(ForeignKey("product_match_decisions.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class ProductRelationship(Base):
    __tablename__ = "product_relationships"
    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    source_product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    target_product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    relation_type: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(20), default="suggested", index=True)
    method: Mapped[str | None] = mapped_column(String(60))
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    evidence_json: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)
    __table_args__ = (
        UniqueConstraint("source_product_id", "target_product_id", "relation_type"),
    )


class ProductReviewItem(Base):
    __tablename__ = "product_review_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    case_type: Mapped[str] = mapped_column(String(40), index=True)
    source_key: Mapped[str] = mapped_column(String(300), index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), index=True)
    candidate_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    related_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    confidence_band: Mapped[str] = mapped_column(String(20), default="low", index=True)
    reasons_json: Mapped[str | None] = mapped_column(Text)
    impact_spend_eur: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    impact_rows: Mapped[int] = mapped_column(Integer, default=0)
    impact_suppliers: Mapped[int] = mapped_column(Integer, default=0)
    impact_hotels: Mapped[int] = mapped_column(Integer, default=0)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    priority_score: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=0, index=True)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime)
    decision_id: Mapped[int | None] = mapped_column(ForeignKey("product_match_decisions.id"), index=True)
    algorithm_version: Mapped[str] = mapped_column(String(40), default="foundation-v1")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ProductConfig(Base):
    __tablename__ = "product_configs"
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(300))
    manufacturer: Mapped[str | None] = mapped_column(String(180))
    category: Mapped[str | None] = mapped_column(String(100))
    subcategory: Mapped[str | None] = mapped_column(String(100))
    pieces_per_pack: Mapped[Decimal | None] = mapped_column(Numeric(14, 4))
    normalization_unit: Mapped[str | None] = mapped_column(String(30))
    source_name_legacy: Mapped[str | None] = mapped_column(String(300), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ProductTracking(Base):
    __tablename__ = "product_tracking"
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    source_name_legacy: Mapped[str | None] = mapped_column(String(300), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ProductEntryClassification(Base):
    """Tipo voce governato di un prodotto (slice 2 «Nomi e valori»).

    Vive in una tabella dedicata e NON dentro ``product_configs``: la
    configurazione prodotto (nome mostrato, categoria merceologica,
    normalizzazione) è un dato distinto dall'esito del classificatore, che
    ha un ciclo di vita proprio (ricalcolo automatico versionato + override
    umano attribuito). Qui stanno fianco a fianco la classe automatica —
    riproducibile da nome + versione pattern e aggiornabile dai ricalcoli —
    e l'eventuale decisione umana, che prevale sempre e non viene mai
    toccata dai ricalcoli.
    """

    __tablename__ = "product_entry_classifications"
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    auto_entry_type: Mapped[str] = mapped_column(String(30), index=True)
    auto_rule_id: Mapped[str] = mapped_column(String(80))
    auto_matched_pattern: Mapped[str | None] = mapped_column(String(300))
    pattern_version: Mapped[str] = mapped_column(String(40))
    source_name: Mapped[str] = mapped_column(String(300))
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    override_entry_type: Mapped[str | None] = mapped_column(String(30), index=True)
    override_by: Mapped[str | None] = mapped_column(String(80))
    override_reason: Mapped[str | None] = mapped_column(Text)
    override_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ProductEntryClassificationDecision(Base):
    """Registro append-only delle decisioni umane sul tipo voce.

    Ogni impostazione o rimozione di override lascia una riga con attore,
    motivo e valori prima/dopo: la decisione è attribuita e reversibile
    (rimuovere l'override ripristina la classe automatica corrente).
    """

    __tablename__ = "product_entry_classification_decisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(30), index=True)
    actor: Mapped[str] = mapped_column(String(80))
    reason: Mapped[str | None] = mapped_column(Text)
    before_override: Mapped[str | None] = mapped_column(String(30))
    after_override: Mapped[str | None] = mapped_column(String(30))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class IdentityOutbox(Base):
    """Evento identity-sync-v1 in attesa di ack centrale (C2).

    Scritto nella stessa transazione della mutazione locale quando la sync
    è ``on``; in ``off``/``shadow`` non accumula (snapshot all'attivazione,
    dry-run in shadow). Payload = stato completo, senza id locali.
    """
    __tablename__ = "identity_outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    device_counter: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    # Counter effettivamente spedito: assegnato al primo claim nell'ordine
    # di spedizione, stabile ai retry con esito ignoto. device_counter è
    # solo sequenza causale locale di enqueue.
    shipping_counter: Mapped[int | None] = mapped_column(Integer, unique=True, index=True)
    shipping_actor: Mapped[str | None] = mapped_column(String(120))
    entity_type: Mapped[str] = mapped_column(String(30), index=True)
    entity_uuid: Mapped[str] = mapped_column(String(36), index=True)
    change_type: Mapped[str] = mapped_column(String(30))
    base_revision: Mapped[int] = mapped_column(Integer, default=0)
    actor: Mapped[str | None] = mapped_column(String(120))
    payload_json: Mapped[str] = mapped_column(Text)
    payload_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120))
    central_seq: Mapped[int | None] = mapped_column(Integer)
    central_revision: Mapped[int | None] = mapped_column(Integer)
    conflict_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime)
    claim_token: Mapped[str | None] = mapped_column(String(36))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    device_id: Mapped[str | None] = mapped_column(String(36), index=True)
    # Watermark evidenza recoverable già consumata per bypass cap/backoff:
    # la stessa evidenza ackata sblocca una sola volta.
    recoverable_evidence_at: Mapped[datetime | None] = mapped_column(DateTime)
    recoverable_evidence_key: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (
        Index("ix_identity_outbox_status_counter", "status", "device_counter"),
        Index("ix_identity_outbox_entity", "entity_type", "entity_uuid", "device_counter"),
        Index("ix_identity_outbox_claim", "status", "claimed_at"),
    )


class IdentitySyncEntityState(Base):
    """Ultima revisione centrale nota per entità (base_revision/ack C2)."""
    __tablename__ = "identity_sync_entity_state"
    entity_type: Mapped[str] = mapped_column(String(30), primary_key=True)
    entity_uuid: Mapped[str] = mapped_column(String(36), primary_key=True)
    central_revision: Mapped[int] = mapped_column(Integer, default=0)
    last_seq: Mapped[int | None] = mapped_column(Integer)
    payload_hash: Mapped[str | None] = mapped_column(String(64))
    payload_json: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="unknown", index=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class IdentityInbox(Base):
    """Change centrale ricevuto via pull (C3): registro append-only locale.

    Ogni ``seq`` centrale viene registrato una sola volta; lo stato dice se
    è stato applicato, saltato perché proprio/duplicato, o fermato
    fail-closed come conflitto/dipendenza (risoluzione in C4).
    """
    __tablename__ = "identity_inbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    central_seq: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    entity_type: Mapped[str] = mapped_column(String(30), index=True)
    entity_uuid: Mapped[str] = mapped_column(String(36), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    change_type: Mapped[str] = mapped_column(String(30))
    payload_json: Mapped[str] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(String(120))
    device_id: Mapped[str | None] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(24), default="applied", index=True)
    error_code: Mapped[str | None] = mapped_column(String(120))
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime)


class IdentityUuidMap(Base):
    """Mappa UUID locale divergente -> UUID centrale sopravvissuto (C3/C5).

    Registrata solo da decisione umana/bootstrap approvato: mai creata da
    euristiche automatiche. Applicarla ripunta il prodotto locale senza
    fonderlo con un altro prodotto esistente (conflitto fail-closed).
    """
    __tablename__ = "identity_uuid_map"
    id: Mapped[int] = mapped_column(primary_key=True)
    local_uuid: Mapped[str] = mapped_column(String(36), index=True)
    central_uuid: Mapped[str] = mapped_column(String(36), index=True)
    device_id: Mapped[str | None] = mapped_column(String(36), index=True)
    reason: Mapped[str] = mapped_column(String(40), default="human_merge")
    decided_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    __table_args__ = (
        UniqueConstraint("local_uuid", "device_id", name="uq_identity_uuid_map_local_device"),
    )


class IdentityConflictItem(Base):
    """Coda conflitti identità centrale (C4): copia locale risolvibile.

    Materializzata da inbox (conflitti di pull), outbox (conflitti/sospesi
    di push) e dall'elenco centrale ``identity_conflicts``. La risoluzione
    è sempre una decisione umana append-only: questa riga è solo lo stato
    operativo della coda, mai la fonte di verità storica.
    """
    __tablename__ = "identity_conflicts_local"
    id: Mapped[int] = mapped_column(primary_key=True)
    conflict_key: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(20), index=True)
    central_conflict_id: Mapped[int | None] = mapped_column(Integer, index=True)
    conflict_type: Mapped[str] = mapped_column(String(60), index=True)
    entity_type: Mapped[str] = mapped_column(String(30), index=True)
    entity_key: Mapped[str] = mapped_column(String(200), index=True)
    entity_uuid: Mapped[str | None] = mapped_column(String(36), index=True)
    incumbent_json: Mapped[str | None] = mapped_column(Text)
    challenger_json: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="open", index=True)
    resolution: Mapped[str | None] = mapped_column(String(40))
    resolution_decision_uuid: Mapped[str | None] = mapped_column(String(36), index=True)
    proposal_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_by: Mapped[str | None] = mapped_column(String(120))


class IdentityBootstrapRun(Base):
    """Run di bootstrap guidato C5: checkpoint riprendibile del wizard.

    Una riga per run (inventario/shadow/caricamento primario): lo stato
    operativo e i checkpoint stanno qui; la conoscenza identità resta
    nelle tabelle C2–C4. Nessuna riga di questa tabella è fonte di verità
    per fusioni o decisioni: le mappe approvate vivono in
    ``identity_bootstrap_map_proposals`` + ``identity_uuid_map``.
    """
    __tablename__ = "identity_bootstrap_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_key: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=lambda: str(uuid.uuid4()))
    kind: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(24), default="started", index=True)
    actor: Mapped[str | None] = mapped_column(String(120))
    checkpoint_json: Mapped[str | None] = mapped_column(Text)
    summary_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class IdentityBootstrapMapProposal(Base):
    """Proposta di mappa UUID locale->centrale (C5, riconciliazione).

    Nasce solo da evidenze dichiarate (alias confermato/codice fornitore/
    nome+attributi), mai da una fusione automatica: diventa mappa solo
    con anteprima + approvazione umana esplicita (D1/D2). Una proposta
    rifiutata per la stessa coppia non viene riproposta.
    """
    __tablename__ = "identity_bootstrap_map_proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_key: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    local_uuid: Mapped[str] = mapped_column(String(36), index=True)
    central_uuid: Mapped[str] = mapped_column(String(36), index=True)
    evidence_json: Mapped[str | None] = mapped_column(Text)
    strength: Mapped[str] = mapped_column(String(20), default="candidate", index=True)
    status: Mapped[str] = mapped_column(String(24), default="proposed", index=True)
    decided_by: Mapped[str | None] = mapped_column(String(120))
    decision_uuid: Mapped[str | None] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


@event.listens_for(Session, "before_flush")
def _identity_sync_capture(session, _flush_context, _instances):
    # Import pigro: identity_sync importa i modelli; a flush avvenuto il
    # modulo è completamente caricato. La cattura è no-op in off/shadow.
    from .identity_sync import capture_before_flush

    capture_before_flush(session)

class ImportJob(Base):
    __tablename__ = "import_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(300))
    stored_path: Mapped[str] = mapped_column(String(500))
    file_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    payload_json: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(60), index=True)
    message: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(20), default="info", index=True)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class AppSetting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class Hotel(Base):
    __tablename__ = "hotels"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class UserProfile(Base):
    __tablename__ = "user_profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(160))
    role_name: Mapped[str] = mapped_column(String(30), index=True)
    home_hotel_id: Mapped[int | None] = mapped_column(ForeignKey("hotels.id"), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    can_manage_config: Mapped[bool] = mapped_column(Boolean, default=False)
    can_view_reviews: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    home_hotel: Mapped[Hotel | None] = relationship()


class RoleExclusion(Base):
    __tablename__ = "role_exclusions"
    id: Mapped[int] = mapped_column(primary_key=True)
    role_name: Mapped[str] = mapped_column(String(30), index=True)
    exclusion_type: Mapped[str] = mapped_column(String(30), index=True)
    value: Mapped[str] = mapped_column(String(240), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("role_name", "exclusion_type", "value"),)


class InvoiceMeta(Base):
    __tablename__ = "invoice_meta"
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"), primary_key=True)
    hotel_id: Mapped[int | None] = mapped_column(ForeignKey("hotels.id"), index=True)
    sync_uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    sync_status: Mapped[str] = mapped_column(String(20), default="local", index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)
    invoice: Mapped[Invoice] = relationship(back_populates="meta")
    hotel: Mapped[Hotel | None] = relationship()


class InvoiceRowPolicy(Base):
    __tablename__ = "invoice_row_policy"
    row_id: Mapped[int] = mapped_column(ForeignKey("invoice_rows.id", ondelete="CASCADE"), primary_key=True)
    analysis_status: Mapped[str] = mapped_column(String(30), default="product", index=True)
    exclusion_reason: Mapped[str | None] = mapped_column(String(160), index=True)
    manually_reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    row: Mapped[InvoiceRow] = relationship(back_populates="policy")


class Room(Base):
    __tablename__ = "rooms"
    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[int] = mapped_column(ForeignKey("hotels.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(40), index=True)
    label: Mapped[str | None] = mapped_column(String(120))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    hotel: Mapped[Hotel] = relationship()
    __table_args__ = (UniqueConstraint("hotel_id", "code"),)


class Review(Base):
    __tablename__ = "reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[int] = mapped_column(ForeignKey("hotels.id", ondelete="CASCADE"), index=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id"), index=True)
    source: Mapped[str | None] = mapped_column(String(80), index=True)
    author: Mapped[str | None] = mapped_column(String(160))
    rating: Mapped[Decimal | None] = mapped_column(Numeric(4, 2), index=True)
    date: Mapped[date_type] = mapped_column(Date, index=True)
    text: Mapped[str] = mapped_column(Text)
    sentiment_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), index=True)
    raw_file: Mapped[str | None] = mapped_column(String(500))
    sync_uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    hotel: Mapped[Hotel] = relationship()
    room: Mapped[Room | None] = relationship()
    tags: Mapped[list["ReviewTag"]] = relationship(back_populates="review", cascade="all, delete-orphan")


class ReviewCategory(Base):
    __tablename__ = "review_categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    parent_name: Mapped[str | None] = mapped_column(String(120))
    auto_learned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class ReviewTag(Base):
    __tablename__ = "review_tags"
    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("reviews.id", ondelete="CASCADE"), index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("review_categories.id", ondelete="CASCADE"), index=True)
    polarity: Mapped[str] = mapped_column(String(12), index=True)
    confidence: Mapped[Decimal] = mapped_column(Numeric(5, 4), default=1)
    excerpt: Mapped[str | None] = mapped_column(Text)
    review: Mapped[Review] = relationship(back_populates="tags")
    category: Mapped[ReviewCategory] = relationship()
    __table_args__ = (UniqueConstraint("review_id", "category_id", "polarity"),)


class EmergingTheme(Base):
    __tablename__ = "emerging_themes"
    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[int | None] = mapped_column(ForeignKey("hotels.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    normalized: Mapped[str] = mapped_column(String(120), index=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, index=True)
    status: Mapped[str] = mapped_column(String(20), default="candidate", index=True)
    merged_into_id: Mapped[int | None] = mapped_column(ForeignKey("review_categories.id"))
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    __table_args__ = (UniqueConstraint("hotel_id", "normalized"),)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[int | None] = mapped_column(ForeignKey("hotels.id"), index=True)
    kind: Mapped[str] = mapped_column(String(50), index=True)
    severity: Mapped[str] = mapped_column(String(20), default="info", index=True)
    title: Mapped[str] = mapped_column(String(180))
    description: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str | None] = mapped_column(String(40), index=True)
    entity_id: Mapped[int | None] = mapped_column(Integer, index=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class SyncState(Base):
    __tablename__ = "sync_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(40), index=True)
    entity_uuid: Mapped[str] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    remote_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)
    __table_args__ = (UniqueConstraint("entity_type", "entity_uuid"),)


class CentralInvoiceCache(Base):
    __tablename__ = "central_invoice_cache"
    source_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    invoice_number: Mapped[str] = mapped_column(String(80), index=True)
    invoice_date: Mapped[date_type] = mapped_column(Date, index=True)
    supplier_name: Mapped[str] = mapped_column(String(180), index=True)
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0, index=True)
    search_text: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class CentralReviewCache(Base):
    __tablename__ = "central_review_cache"
    sync_uuid: Mapped[str] = mapped_column(String(36), primary_key=True)
    hotel_code: Mapped[str] = mapped_column(String(40), index=True)
    review_date: Mapped[date_type] = mapped_column(Date, index=True)
    source: Mapped[str | None] = mapped_column(String(80))
    author: Mapped[str | None] = mapped_column(String(160))
    rating: Mapped[Decimal | None] = mapped_column(Numeric(4, 2), index=True)
    room_code: Mapped[str | None] = mapped_column(String(40), index=True)
    text: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)


class SupplierOrderSheet(Base):
    """Foglio ordini caricato per un fornitore (Dettaglio articoli, Prezzi da fatture, Fatture ricevute)."""
    __tablename__ = "supplier_order_sheets"
    supplier_key: Mapped[str] = mapped_column(String(180), primary_key=True)
    supplier_name: Mapped[str] = mapped_column(String(180))
    filename: Mapped[str | None] = mapped_column(String(300))
    payload_json: Mapped[str] = mapped_column(Text)
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
