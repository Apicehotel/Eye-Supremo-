import sys
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from .auth_service import auth_configured, session_user
from .database import Base, SessionLocal, engine
from .config import settings
from .db_migrations import run_safe_migrations
from .eye_services import seed_eye_supremo
from .local_cache_bootstrap import maybe_schedule_on_startup
from .search_index import ensure_fts5
from .routers.auth_eye import router as auth_router
from .routers.search_eye import router as search_router
from .routers.api import router as legacy_router
from .routers.eye import router as eye_router
from .routers.invoices_eye import router as eye_invoice_router
from .routers.reports_eye import router as reports_router
from .routers.agents_eye import router as agents_router
from .routers.sync_eye import router as sync_router
from .routers.updates_eye import router as updates_router
from .routers.data_quality_eye import router as data_quality_router
from .routers.product_identity_eye import router as product_identity_router
from . import central_identity
from .api_versioning import legacy_path


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(engine)
    run_safe_migrations(engine)
    db = SessionLocal()
    try:
        seed_eye_supremo(db)
        from .models import AppSetting
        from .product_recognition import set_user_groups
        import json as _json
        row = db.get(AppSetting, "product_groups")
        if not row or not row.value or not str(row.value).strip():
            set_user_groups([])
        else:
            try:
                parsed_groups = _json.loads(row.value)
            except (TypeError, ValueError):
                parsed_groups = None
            if isinstance(parsed_groups, list) and all(
                isinstance(group, (list, tuple))
                and all(isinstance(name, str) for name in group)
                for group in parsed_groups
            ):
                set_user_groups([list(group) for group in parsed_groups])
            else:
                # Gruppi malformati/null: non bloccare import legacy,
                # configurazioni/monitoraggio e rollback identità.
                set_user_groups([])
                import logging
                logging.getLogger(__name__).warning(
                    "product_groups legacy malformato: sezione gruppi saltata all'avvio"
                )
        # Fondazioni Fase 1: import legacy idempotente, flag default off e
        # nessun cambio visibile a ricerca/report finché non viene attivato.
        from .product_identity_import import import_legacy_product_identity
        import_legacy_product_identity(db)
        # PR 2: in shadow genera solo candidati spiegabili; con off non
        # scrive nulla. Il rebuild completo gira in background per non
        # bloccare l'avvio su archivi grandi ed è saltato se invariato.
        from .product_matching import schedule_rebuild_product_candidates_if_stale
        schedule_rebuild_product_candidates_if_stale()
    except Exception:  # noqa: BLE001
        db.rollback()
        import logging
        logging.getLogger(__name__).exception("Avvio Eye Supremo: inizializzazione locale non completata")
    finally:
        db.close()
    ensure_fts5(engine)
    # Primo avvio / installazione: scarica fatture e recensioni in cache PC.
    maybe_schedule_on_startup()
    yield


app = FastAPI(title="Eye Supremo API", version="2.1.0", docs_url="/api/docs", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DEVELOPER_ONLY_PREFIXES = ("/api/settings", "/api/backups", "/api/logs")
REVIEW_ONLY_PREFIXES = (
    "/api/eye/reviews", "/api/eye/rankings", "/api/eye/emerging-themes",
)
# Rotte legacy pubbliche per design: `/api/health` è la sola lettura di
# prontezza usata dal launcher desktop (nessun dato), docs/openapi sono la
# documentazione locale dell'API. Tutto il resto sotto `/api/*` fuori da
# `/api/eye/*` è protetto come le rotte eye.
LEGACY_PUBLIC_PATHS = {"/api/health", "/api/docs", "/api/openapi.json"}


@app.middleware("http")
async def local_auth_guard(request: Request, call_next):
    path = request.url.path
    public_auth = path in {"/api/eye/auth/status", "/api/eye/auth/login-options", "/api/eye/auth/login",
                           "/api/eye/auth/bootstrap", "/api/eye/auth/me", "/api/eye/auth/logout"}
    eye_protected = path.startswith("/api/eye/") and not public_auth
    legacy_admin = path.startswith(DEVELOPER_ONLY_PREFIXES) or (
        path in {"/api/product-config", "/api/product-tracking"}
        and request.method in {"GET", "PUT"}
    )
    # Tutte le rotte legacy (scritture E letture: fornitori, prodotti,
    # fatture, import, Ask, export CSV, dashboard, ricerca…): sessione
    # richiesta solo se l'auth locale è configurata (o centrale attivo);
    # il locale senza auth resta legacy, come già valeva per le rotte eye.
    # Copre anche `/api/v1/*`, tradotto in `/api/*` dal middleware di
    # compatibilità. Il blocco PC «solo amministrazione importa» (C5) resta
    # nei gestori import/fatture e si somma a questa guardia.
    legacy_protected = (
        path.startswith("/api/")
        and not path.startswith("/api/eye/")
        and path not in LEGACY_PUBLIC_PATHS
        and not public_auth
    )
    central_protected = central_identity.enabled() and path.startswith("/api/") and not public_auth and path not in LEGACY_PUBLIC_PATHS
    identity_context = None
    if eye_protected or legacy_admin or legacy_protected or central_protected:
        db = SessionLocal()
        try:
            if central_identity.enabled() or auth_configured(db):
                token = request.headers.get("X-Eye-Session")
                user = session_user(db, token)
                if not user or not user.active:
                    return JSONResponse({"detail": "Sessione Eye Supremo richiesta"}, status_code=401)
                if legacy_admin and user.role_name not in {"developer", "supremo"}:
                    return JSONResponse({"detail": "Profilo non autorizzato"}, status_code=403)
                if path.startswith(REVIEW_ONLY_PREFIXES) and not user.can_view_reviews:
                    return JSONResponse({"detail": "Accesso alle recensioni non autorizzato"}, status_code=403)
                if central_identity.enabled():
                    try:
                        identity = await central_identity.identity_for_request(db, token, user)
                    except HTTPException as exc:
                        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                    identity_context = central_identity.current_identity.set(identity)
                headers = list(request.scope.get("headers", []))
                headers = [(k, v) for k, v in headers if k.lower() not in {b"x-eye-role", b"x-eye-user"}]
                headers.append((b"x-eye-role", user.role_name.encode("utf-8")))
                headers.append((b"x-eye-user", user.username.encode("utf-8")))
                request.scope["headers"] = headers
        finally:
            db.close()
    try:
        return await call_next(request)
    finally:
        if identity_context is not None:
            central_identity.current_identity.reset(identity_context)


@app.middleware("http")
async def api_v1_compatibility(request: Request, call_next):
    translated = legacy_path(request.scope.get("path", ""))
    if translated:
        request.scope["path"] = translated
        request.scope["raw_path"] = translated.encode("utf-8")
    return await call_next(request)


app.include_router(auth_router)
app.include_router(search_router)
app.include_router(reports_router)
app.include_router(agents_router)
app.include_router(legacy_router)
app.include_router(eye_router)
app.include_router(eye_invoice_router)
app.include_router(sync_router)
app.include_router(updates_router)
app.include_router(data_quality_router)
app.include_router(product_identity_router)


def frontend_dist() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "frontend_dist"
    return Path(__file__).resolve().parents[2] / "frontend" / "dist"


_dist = frontend_dist()
if _dist.exists():
    app.mount("/", StaticFiles(directory=str(_dist), html=True), name="frontend")

