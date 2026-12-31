"""Sessions BacUp : une seule session à la fois, et un téléphone lié pour les abonnés.

Choix du 31 décembre 2026 :
  - compte sans abonnement vidéos : une nouvelle connexion ferme l'ancienne
    (« la dernière connexion gagne ») ;
  - abonné : le compte est lié à un seul téléphone. Une connexion depuis un
    autre téléphone est refusée tant que l'admin n'a pas autorisé un nouvel
    appareil (ce qui ferme aussi l'ancien) ;
  - le site web garde sa propre session unique, à côté du téléphone : il ne
    reçoit jamais les vidéos.

Chaque connexion BacUp crée une ligne dans ``bacup_sessions`` et met son
identifiant (``sid``) dans le jeton. Les autres applis qui partagent auth-api
(LectureAI) ne sont pas touchées : elles ne demandent pas de session BacUp.

Interrupteur ``SESSION_UNIQUE`` (``on`` / défaut ``off``) : éteint, les
sessions sont enregistrées mais rien n'est fermé ni refusé, pour que les
applis puissent se mettre à jour avant. ``SESSION_LEGACY_TOKENS=reject`` fait
en plus refuser les jetons sans ``sid`` (émis avant ce changement) : à
n'allumer que si plus aucune autre appli n'utilise auth-api.
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

import video_subs
from credits_wallet import as_utc_aware, utc_now
from models import BacupSession, User

CLIENTS = ("app", "web")

MSG_REMPLACEE = "Ton compte a été ouvert sur un autre appareil. Reconnecte-toi."
MSG_APPAREIL = (
    "Ce compte est lié à un autre téléphone. Pour changer d'appareil, écris-nous sur WhatsApp."
)
MSG_ANCIEN_JETON = "Ta session a expiré. Reconnecte-toi."

# Dernière activité : écrite au plus une fois toutes les 5 minutes par session.
_SEEN_EVERY = timedelta(minutes=5)


def enforced() -> bool:
    return (os.getenv("SESSION_UNIQUE") or "").strip().lower() in ("1", "on", "true", "yes")


def reject_legacy_tokens() -> bool:
    return enforced() and (os.getenv("SESSION_LEGACY_TOKENS") or "").strip().lower() == "reject"


def new_id() -> str:
    return secrets.token_urlsafe(18)


def clean_device_id(raw: Optional[str]) -> Optional[str]:
    """Identifiant d'appareil donné par le serveur : lettres, chiffres, - et _ (16 à 64)."""
    if not raw:
        return None
    d = raw.strip()
    if 16 <= len(d) <= 64 and all(ch.isalnum() or ch in "-_" for ch in d):
        return d
    return None


class DeviceRefused(Exception):
    """Abonné qui se connecte depuis un téléphone qui n'est pas le sien."""


def open_session(
    db: Session,
    user: User,
    *,
    client: str,
    device_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[BacupSession, Optional[str]]:
    """Ouvre une session BacUp. Renvoie (session, identifiant d'appareil à garder).

    Lève DeviceRefused si le verrou est allumé et que l'abonné n'est pas sur son téléphone.
    """
    if client not in CLIENTS:
        client = "app"
    now = now or utc_now()
    device = clean_device_id(device_id) if client == "app" else None
    if client == "app" and device is None:
        device = new_id()

    if client == "app" and video_subs.is_active(user, now):
        bound = user.bacup_device_id
        if bound and bound != device:
            if enforced():
                raise DeviceRefused(MSG_APPAREIL)
        elif not bound:
            user.bacup_device_id = device
            user.bacup_device_bound_at = now
            db.add(user)

    if enforced():
        # Une seule session par type (téléphone, site) : la nouvelle remplace l'ancienne.
        db.execute(
            update(BacupSession)
            .where(
                BacupSession.user_id == user.id,
                BacupSession.client == client,
                BacupSession.revoked_at.is_(None),
            )
            .values(revoked_at=now, revoked_reason="remplacee")
            .execution_options(synchronize_session=False)
        )

    s = BacupSession(
        id=new_id(),
        user_id=user.id,
        client=client,
        device_id=device,
        created_at=now,
        last_seen_at=now,
    )
    db.add(s)
    db.commit()
    return s, device


def check(db: Session, user_id: int, sid: Optional[str], now: Optional[datetime] = None) -> tuple[bool, Optional[str]]:
    """(valide, message si refusée) pour un jeton.

    Verrou éteint : toujours valide. Jeton sans ``sid`` : valide, sauf si
    ``SESSION_LEGACY_TOKENS=reject``.
    """
    if not enforced():
        return True, None
    if not sid:
        return (False, MSG_ANCIEN_JETON) if reject_legacy_tokens() else (True, None)
    s = db.get(BacupSession, sid)
    if s is None or s.user_id != user_id:
        return False, MSG_ANCIEN_JETON
    if s.revoked_at is not None:
        return False, MSG_REMPLACEE
    now = now or utc_now()
    seen = as_utc_aware(s.last_seen_at)
    if seen is None or now - seen > _SEEN_EVERY:
        s.last_seen_at = now
        db.add(s)
        db.commit()
    return True, None


def bind_current_device(db: Session, user: User) -> None:
    """À l'activation de l'abonnement : le téléphone connecté devient l'appareil de l'élève."""
    if user.bacup_device_id:
        return
    s = db.execute(
        select(BacupSession)
        .where(
            BacupSession.user_id == user.id,
            BacupSession.client == "app",
            BacupSession.revoked_at.is_(None),
            BacupSession.device_id.is_not(None),
        )
        .order_by(BacupSession.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if s is not None:
        user.bacup_device_id = s.device_id
        user.bacup_device_bound_at = utc_now()
        db.add(user)
        db.commit()


def revoke_all(db: Session, user_id: int, *, client: Optional[str] = None, reason: str = "admin") -> int:
    now = utc_now()
    stmt = update(BacupSession).where(BacupSession.user_id == user_id, BacupSession.revoked_at.is_(None))
    if client:
        stmt = stmt.where(BacupSession.client == client)
    n = db.execute(stmt.values(revoked_at=now, revoked_reason=reason).execution_options(synchronize_session=False)).rowcount
    db.commit()
    return int(n or 0)


def allow_new_device(db: Session, user: User) -> None:
    """Admin : délie le téléphone et ferme sa session ; la prochaine connexion lie le nouveau."""
    user.bacup_device_id = None
    user.bacup_device_bound_at = None
    user.bacup_device_changes = int(user.bacup_device_changes or 0) + 1
    db.add(user)
    db.commit()
    revoke_all(db, user.id, client="app", reason="nouvel_appareil")


def device_state(db: Session, user: User) -> dict:
    last = db.execute(
        select(BacupSession)
        .where(BacupSession.user_id == user.id, BacupSession.client == "app")
        .order_by(BacupSession.last_seen_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    bound_at = as_utc_aware(user.bacup_device_bound_at)
    seen = as_utc_aware(last.last_seen_at) if last else None
    open_n = db.execute(
        select(BacupSession.client).where(BacupSession.user_id == user.id, BacupSession.revoked_at.is_(None))
    ).scalars().all()
    return {
        "device_bound": bool(user.bacup_device_id),
        # Seulement la fin de l'identifiant : de quoi reconnaître le téléphone, sans le donner.
        "device_hint": user.bacup_device_id[-6:] if user.bacup_device_id else None,
        "device_bound_at": bound_at.isoformat() if bound_at else None,
        "device_changes": int(user.bacup_device_changes or 0),
        "app_last_seen_at": seen.isoformat() if seen else None,
        "open_sessions": {c: open_n.count(c) for c in CLIENTS},
        "session_unique": enforced(),
    }
