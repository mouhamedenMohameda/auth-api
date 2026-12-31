"""Admin : abonnement vidéos BacUp (activé après un paiement reçu sur WhatsApp)."""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import sessions
import video_subs
from credits_wallet import as_utc_aware, utc_now
from database import get_db
from deps import require_admin_user
from models import User, VideoSubscriptionEvent

router = APIRouter(tags=["admin"])


class ActivateBody(BaseModel):
    months: int = Field(default=1, ge=1, le=12)
    amount_mru: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    payment_ref: Optional[str] = Field(default=None, max_length=64)
    admin_note: Optional[str] = Field(default=None, max_length=256)


class StopBody(BaseModel):
    admin_note: Optional[str] = Field(default=None, max_length=256)


def _user_or_404(db: Session, user_id: int) -> User:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="Utilisateur introuvable.")
    return u


def _detail(db: Session, u: User) -> dict:
    events = (
        db.execute(
            select(VideoSubscriptionEvent)
            .where(VideoSubscriptionEvent.user_id == u.id)
            .order_by(VideoSubscriptionEvent.created_at.desc(), VideoSubscriptionEvent.id.desc())
            .limit(50)
        )
        .scalars()
        .all()
    )
    return {
        "user_id": u.id,
        **video_subs.state(u),
        "price_per_month_mru": video_subs.price_per_month_mru(),
        "days_per_month": video_subs.days_per_month(),
        "events": [video_subs.event_payload(e) for e in events],
    }


@router.get("/admin/users/{user_id}/video-subscription")
def admin_video_sub_get(
    user_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    return _detail(db, _user_or_404(db, user_id))


@router.post("/admin/users/{user_id}/video-subscription")
def admin_video_sub_activate(
    user_id: int,
    body: ActivateBody,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin_user),
):
    """Active ou prolonge l'abonnement (s'ajoute à la date de fin en cours)."""
    u = _user_or_404(db, user_id)
    try:
        video_subs.extend(
            db,
            u,
            months=body.months,
            amount_mru=body.amount_mru,
            payment_ref=body.payment_ref,
            note=body.admin_note,
            admin_user_id=admin.id,
        )
    except video_subs.RefAlreadyUsed as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    # Le téléphone avec lequel l'élève est connecté devient son appareil.
    sessions.bind_current_device(db, u)
    return _detail(db, u)


@router.post("/admin/users/{user_id}/video-subscription/stop")
def admin_video_sub_stop(
    user_id: int,
    body: StopBody,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin_user),
):
    """Arrête l'abonnement tout de suite (erreur d'activation). Gardé dans le journal."""
    u = _user_or_404(db, user_id)
    video_subs.stop(db, u, note=body.admin_note, admin_user_id=admin.id)
    return _detail(db, u)


@router.get("/admin/video-subscribers")
def admin_video_subscribers(
    scope: str = Query(default="active", pattern="^(active|expiring)$"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    """Abonnés actifs (ou qui finissent dans les 7 jours), et le montant noté ce mois-ci."""
    now = utc_now()
    stmt = select(User).where(User.video_sub_until.is_not(None), User.video_sub_until > now)
    if scope == "expiring":
        stmt = stmt.where(User.video_sub_until <= now + timedelta(days=7))
    rows = db.execute(stmt.order_by(User.video_sub_until.asc()).limit(500)).scalars().all()

    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_q = select(
        func.count(VideoSubscriptionEvent.id), func.coalesce(func.sum(VideoSubscriptionEvent.amount_mru), 0)
    ).where(VideoSubscriptionEvent.kind == "activate", VideoSubscriptionEvent.created_at >= month_start)
    month_count, month_mru = db.execute(month_q).one()
    active_total = int(
        db.scalar(select(func.count(User.id)).where(User.video_sub_until.is_not(None), User.video_sub_until > now)) or 0
    )

    def row(u: User) -> dict:
        until = as_utc_aware(u.video_sub_until)
        return {
            "id": u.id,
            "email": u.email,
            "whatsapp_phone": u.whatsapp_phone,
            "bac_filiere": u.bac_filiere,
            "video_sub_until": until.isoformat() if until else None,
        }

    return {
        "scope": scope,
        "subscribers": [row(u) for u in rows],
        "active_total": active_total,
        "month": {
            "since": month_start.isoformat(),
            "activations": int(month_count or 0),
            "amount_mru": int(month_mru or 0),
        },
    }
