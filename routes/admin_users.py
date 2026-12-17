"""Comptes créés par l'admin (Débloque-moi) : pas d'inscription libre.

L'élève demande un compte sur WhatsApp ; l'admin le crée ici avec son numéro.
L'API renvoie un mot de passe temporaire que l'admin transmet par WhatsApp ;
l'élève doit le remplacer à sa première connexion (``must_change_password``).
"""

from __future__ import annotations

import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import dm_credits
from database import get_db
from deps import require_admin_user
from models import User
from phone_norm import normalize_nni, normalize_whatsapp, whatsapp_lookup_candidates
from referrals import generate_unique_code
from security import hash_password

router = APIRouter(tags=["admin"])

# Sans caractères ambigus (0/O, 1/l/I) : facile à recopier depuis WhatsApp.
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def temp_password(length: int = 10) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


class CreateUserBody(BaseModel):
    whatsapp: str
    email: Optional[EmailStr] = None
    nni: Optional[str] = None
    bac_filiere: Optional[str] = None
    credits: Optional[int] = Field(default=None, ge=0, le=100_000)

    @field_validator("whatsapp", mode="before")
    @classmethod
    def wa_check(cls, v: str) -> str:
        # On garde la saisie : la route en tire la forme canonique (enregistrée)
        # et les anciennes formes possibles (contrôle des doublons).
        raw = str(v or "").strip()
        normalize_whatsapp(raw)
        return raw

    @field_validator("nni", mode="before")
    @classmethod
    def nni_norm(cls, v):
        v = str(v or "").strip()
        return normalize_nni(v) if v else None

    @field_validator("bac_filiere", mode="before")
    @classmethod
    def filiere_norm(cls, v):
        f = str(v or "").strip().upper()
        if not f:
            return None
        if f not in ("C", "D"):
            raise ValueError("bac_filiere doit être C ou D.")
        return f


@router.post("/admin/users")
def admin_create_user(
    body: CreateUserBody,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    """Crée un compte élève. Identifiant de connexion : le numéro WhatsApp."""
    whatsapp = normalize_whatsapp(body.whatsapp)
    digits = whatsapp.lstrip("+")
    # E-mail et NNI sont uniques et obligatoires en base : valeurs techniques si absents.
    email = (body.email or f"{digits}@wa.radar-mr.com").strip().lower()
    nni = body.nni or f"WA{digits}"

    clash = db.execute(
        select(User).where(
            or_(
                User.whatsapp_phone.in_(whatsapp_lookup_candidates(body.whatsapp)),
                User.email == email,
                User.nni == nni,
            )
        )
    ).scalars().first()
    if clash is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Un compte existe déjà avec ce numéro, cet e-mail ou ce NNI (#{clash.id}).",
        )

    password = temp_password()
    user = User(
        email=email,
        password_hash=hash_password(password),
        nni=nni,
        whatsapp_phone=whatsapp,
        credit_balance=0,
        free_hints_remaining=0,
        free_hints_expires_at=None,
        dm_credits=0,
        must_change_password=True,
        bac_filiere=body.bac_filiere,
        referral_code=generate_unique_code(db),
    )
    db.add(user)
    try:
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Ce numéro, cet e-mail ou ce NNI est déjà utilisé.") from None

    credits = dm_credits.signup_credits() if body.credits is None else body.credits
    if credits > 0:
        dm_credits.grant(db, user.id, credits, "signup", note="Crédits de bienvenue (compte créé par l'admin)")
    db.refresh(user)
    return {
        "ok": True,
        "user_id": user.id,
        "login": user.whatsapp_phone,
        "temp_password": password,
        "dm_credits": int(user.dm_credits),
    }


@router.post("/admin/users/{user_id}/reset-password")
def admin_reset_password(
    user_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin_user),
):
    """Nouveau mot de passe temporaire, à changer à la connexion suivante."""
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="Utilisateur introuvable.")
    password = temp_password()
    u.password_hash = hash_password(password)
    u.must_change_password = True
    db.commit()
    return {"ok": True, "user_id": u.id, "login": u.whatsapp_phone, "temp_password": password}
