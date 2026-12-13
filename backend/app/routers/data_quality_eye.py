"""Endpoint locale e in sola lettura per la diagnostica qualità dati."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from ..data_quality import build_data_quality_report, data_quality_csv
from ..database import get_db
from .eye import current_role

router = APIRouter(prefix="/api/eye", tags=["Eye Supremo"])


def _require_role(role: str) -> None:
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")


@router.get("/data-quality")
def data_quality(role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Fotografia qualità dati dell'archivio locale; non modifica nulla."""
    _require_role(role)
    return build_data_quality_report(db)


@router.get("/data-quality/export")
def data_quality_export(
    format: str = Query("json", pattern="^(json|csv)$"),
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    """Scarica localmente lo stesso report in JSON o CSV."""
    _require_role(role)
    report = build_data_quality_report(db)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "csv":
        return Response(
            content=data_quality_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="eye-supremo-qualita-dati-{stamp}.csv"'
            },
        )
    return Response(
        content=json.dumps(report, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="eye-supremo-qualita-dati-{stamp}.json"'
        },
    )
