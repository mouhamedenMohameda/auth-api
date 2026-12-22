"""État des services et téléphones qui reçoivent les alertes (compte admin)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from deps import require_admin_user
from models import AdminPushToken, ServiceCheck, ServiceIncident, User
from push import notify_admin
from surveillance import LABELS

router = APIRouter(tags=["admin"])


def _iso(d: Optional[datetime]) -> Optional[str]:
    if d is None:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).isoformat()


@router.get("/admin/services")
def services(_: User = Depends(require_admin_user), db: Session = Depends(get_db)):
    checks = {c.name: c for c in db.execute(select(ServiceCheck)).scalars()}
    incidents = db.execute(select(ServiceIncident).order_by(ServiceIncident.id.desc()).limit(20)).scalars().all()
    down = {i.name for i in incidents if i.ended_at is None}
    return {
        "services": [
            {"name": n, "label": label, "ok": n not in down, "checked_at": _iso(checks[n].checked_at)}
            for n, label in LABELS.items()
            if n in checks
        ],
        "incidents": [
            {
                "id": i.id,
                "label": LABELS.get(i.name, i.name),
                "detail": i.detail,
                "started_at": _iso(i.started_at),
                "ended_at": _iso(i.ended_at),
            }
            for i in incidents
        ],
    }


class PushTokenBody(BaseModel):
    token: str = Field(max_length=200, pattern=r"^Expo(nent)?PushToken\[[^\[\]\s]+\]$")


@router.post("/admin/push-token")
def add_push_token(body: PushTokenBody, admin: User = Depends(require_admin_user), db: Session = Depends(get_db)):
    row = db.get(AdminPushToken, body.token)
    if row is None:
        db.add(AdminPushToken(token=body.token, user_id=admin.id))
    else:
        row.user_id = admin.id
    db.commit()
    return {"ok": True}


@router.post("/admin/push-token/remove")
def remove_push_token(body: PushTokenBody, _: User = Depends(require_admin_user), db: Session = Depends(get_db)):
    row = db.get(AdminPushToken, body.token)
    if row is not None:
        db.delete(row)
        db.commit()
    return {"ok": True}


@router.post("/admin/push-test")
def push_test(_: User = Depends(require_admin_user), db: Session = Depends(get_db)):
    if db.execute(select(AdminPushToken.token).limit(1)).first() is None:
        raise HTTPException(status_code=409, detail="Aucun téléphone n'est inscrit aux alertes.")
    if not notify_admin(db, "🔔 Essai BacUp", "Les alertes arrivent bien sur ce téléphone."):
        raise HTTPException(status_code=502, detail="La notification n'a pas pu être envoyée. Réessaie.")
    return {"ok": True}
