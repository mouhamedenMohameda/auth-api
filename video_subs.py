"""Abonnement vidéos BacUp : payé sur WhatsApp, activé par l'admin.

Une seule formule pour l'instant : un mois (30 jours) pour 100 MRU, sans
remboursement. Variables d'environnement :
  - ``VIDEO_SUB_DAYS``      : durée d'un mois d'abonnement (défaut 30).
  - ``VIDEO_SUB_PRICE_MRU`` : prix d'un mois, affiché à l'admin (défaut 100).

Une prolongation s'ajoute à la date de fin en cours : un élève qui renouvelle
en avance ne perd aucun jour. Chaque activation garde la référence de la
transaction ; une référence déjà utilisée est refusée (même preuve envoyée
deux fois, ou par deux élèves).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from credits_wallet import as_utc_aware, utc_now
from models import User, VideoSubscriptionEvent


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        v = int(raw) if raw else default
    except ValueError:
        return default
    return v if v > 0 else default


def days_per_month() -> int:
    return _env_int("VIDEO_SUB_DAYS", 30)


def price_per_month_mru() -> int:
    return _env_int("VIDEO_SUB_PRICE_MRU", 100)


def normalize_ref(ref: Optional[str]) -> Optional[str]:
    """Référence de transaction comparable : sans espaces, en majuscules."""
    if ref is None:
        return None
    r = "".join(ch for ch in ref if not ch.isspace()).upper()
    return r or None


def sub_until(user: User) -> Optional[datetime]:
    return as_utc_aware(user.video_sub_until)


def is_active(user: User, now: Optional[datetime] = None) -> bool:
    until = sub_until(user)
    return until is not None and until > (now or utc_now())


def state(user: User, now: Optional[datetime] = None) -> dict:
    until = sub_until(user)
    return {
        "video_sub_until": until.isoformat() if until else None,
        "video_sub_active": is_active(user, now),
    }


class RefAlreadyUsed(ValueError):
    pass


def extend(
    db: Session,
    user: User,
    *,
    months: int = 1,
    amount_mru: Optional[int] = None,
    payment_ref: Optional[str] = None,
    note: Optional[str] = None,
    admin_user_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> VideoSubscriptionEvent:
    """Active ou prolonge de ``months`` mois. Lève RefAlreadyUsed si la référence a déjà servi."""
    if months < 1:
        raise ValueError("Au moins un mois.")
    now = now or utc_now()
    ref = normalize_ref(payment_ref)
    if ref and db.scalar(select(VideoSubscriptionEvent.id).where(VideoSubscriptionEvent.payment_ref == ref)):
        raise RefAlreadyUsed("Cette référence de transaction a déjà servi pour une activation.")
    days = months * days_per_month()
    start = max(now, sub_until(user) or now)
    user.video_sub_until = start + timedelta(days=days)
    ev = VideoSubscriptionEvent(
        user_id=user.id,
        kind="activate",
        days=days,
        amount_mru=amount_mru if amount_mru is not None else months * price_per_month_mru(),
        payment_ref=ref,
        until_after=user.video_sub_until,
        admin_user_id=admin_user_id,
        note=(note or None),
        created_at=now,
    )
    db.add(user)
    db.add(ev)
    db.commit()
    db.refresh(user)
    return ev


def stop(
    db: Session,
    user: User,
    *,
    note: Optional[str] = None,
    admin_user_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> VideoSubscriptionEvent:
    """Arrête l'abonnement tout de suite (erreur d'activation, mauvais compte…)."""
    now = now or utc_now()
    user.video_sub_until = now
    ev = VideoSubscriptionEvent(
        user_id=user.id,
        kind="stop",
        days=0,
        amount_mru=None,
        payment_ref=None,
        until_after=now,
        admin_user_id=admin_user_id,
        note=(note or None),
        created_at=now,
    )
    db.add(user)
    db.add(ev)
    db.commit()
    db.refresh(user)
    return ev


def event_payload(ev: VideoSubscriptionEvent) -> dict:
    created = as_utc_aware(ev.created_at)
    until = as_utc_aware(ev.until_after)
    return {
        "id": ev.id,
        "kind": ev.kind,
        "days": ev.days,
        "amount_mru": ev.amount_mru,
        "payment_ref": ev.payment_ref,
        "until_after": until.isoformat() if until else None,
        "note": ev.note,
        "created_at": created.isoformat() if created else None,
    }
