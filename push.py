"""Notifications sur le téléphone de l'admin, par le service gratuit d'Expo."""

from __future__ import annotations

import logging
import os

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from admin_sync import email_matches_designated_admin
from models import AdminPushToken, User

logger = logging.getLogger(__name__)

ANDROID_CHANNEL = "alertes"


def _url() -> str:
    return os.getenv("EXPO_PUSH_URL", "https://exp.host/--/api/v2/push/send")


def notify_admin(db: Session, title: str, body: str) -> bool:
    """True si Expo a accepté le message pour au moins un téléphone, ou si aucun
    téléphone n'est inscrit (rien à réessayer). Les téléphones qui ont supprimé
    l'appli sont oubliés."""
    rows = db.execute(select(AdminPushToken, User.email).join(User, User.id == AdminPushToken.user_id)).all()
    # Un ancien admin ne doit plus rien recevoir.
    tokens = [t for t, email in rows if email_matches_designated_admin(email)]
    if not tokens:
        return True
    messages = [
        {
            "to": t.token,
            "title": title,
            "body": body,
            "sound": "default",
            "priority": "high",
            "channelId": ANDROID_CHANNEL,
            "data": {"url": "/admin"},
        }
        for t in tokens
    ]
    try:
        r = httpx.post(_url(), json=messages, timeout=10.0)
        r.raise_for_status()
        tickets = r.json()["data"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        logger.warning("notification admin non envoyée : %s", e)
        return False
    sent = gone = 0
    for token, ticket in zip(tokens, tickets):
        if ticket.get("status") == "ok":
            sent += 1
        elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
            db.delete(token)
            gone += 1
        else:
            logger.warning("notification admin refusée : %s", ticket.get("message"))
    db.commit()
    return sent > 0 or gone == len(tokens)
