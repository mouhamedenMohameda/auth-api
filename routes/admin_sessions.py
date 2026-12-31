"""Admin : téléphone lié et sessions BacUp d'un compte (voir sessions.py)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

import sessions
from database import get_db
from deps import require_admin_user
from models import User

router = APIRouter(tags=["admin"])


def _user_or_404(db: Session, user_id: int) -> User:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="Utilisateur introuvable.")
    return u


@router.get("/admin/users/{user_id}/device")
def admin_device_get(
    user_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    u = _user_or_404(db, user_id)
    return {"user_id": u.id, **sessions.device_state(db, u)}


@router.post("/admin/users/{user_id}/device/allow-new")
def admin_device_allow_new(
    user_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    """Autorise un nouveau téléphone : l'ancien est déconnecté, la prochaine connexion lie le nouveau."""
    u = _user_or_404(db, user_id)
    sessions.allow_new_device(db, u)
    db.refresh(u)
    return {"user_id": u.id, **sessions.device_state(db, u)}


@router.post("/admin/users/{user_id}/sessions/revoke-all")
def admin_sessions_revoke_all(
    user_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    """Déconnecte le compte partout (téléphone et site), sans délier le téléphone."""
    u = _user_or_404(db, user_id)
    n = sessions.revoke_all(db, u.id, reason="admin")
    return {"user_id": u.id, "revoked": n, **sessions.device_state(db, u)}
