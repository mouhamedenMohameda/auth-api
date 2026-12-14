from __future__ import annotations

import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

import dm_credits
from credits_wallet import wallet_block_reason
from database import get_db
from deps import auth_required, get_current_user_optional, require_user
from models import CreditTopUpRequest, User
from pricing import (
    MARGIN_MULTIPLIER,
    MRU_PER_USD,
    MRU_WALLET_MICRO,
    wallet_units_to_mru_display,
)

TOPUP_ROOT = Path(__file__).resolve().parent.parent / "data" / "topups"
ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_IMG_BYTES = 6 * 1024 * 1024

router = APIRouter(tags=["credits"])


@router.get("/credits/me")
def credits_me(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not auth_required():
        return {
            "feature_enabled": False,
            "message": "Le portefeuille MRU ne s’applique pas lorsque l’authentification est désactivée.",
        }
    if user is None:
        raise HTTPException(status_code=401, detail="Connecte-toi pour voir ton solde.")
    u = db.get(User, user.id)
    if not u:
        raise HTTPException(status_code=401, detail="Session invalide.")
    blocked = wallet_block_reason(u)
    bal_units = int(u.credit_balance)
    # Free hints (uploads gratuits) — l'expiration prime sur le solde.
    from credits_wallet import as_utc_aware, utc_now  # local import : éviter cycle hypothétique
    fh_exp = as_utc_aware(u.free_hints_expires_at)
    fh_expired = fh_exp is None or fh_exp < utc_now()
    fh_remaining = 0 if fh_expired else int(u.free_hints_remaining or 0)
    return {
        "feature_enabled": True,
        "credit_balance": bal_units,
        "balance_mru": wallet_units_to_mru_display(bal_units),
        "credits_expire_at": u.credits_expire_at.isoformat() if u.credits_expire_at else None,
        "can_use_features": (blocked is None) or (fh_remaining > 0),
        "block_reason": blocked,
        "email": u.email,
        "is_admin": bool(u.is_admin),
        # Free hints (ancien système, conservé pour compatibilité)
        "free_hints_remaining": fh_remaining,
        "free_hints_expires_at": fh_exp.isoformat() if fh_exp else None,
        # Crédits Débloque-moi
        "dm_credits": int(u.dm_credits or 0),
        "dm_packs": dm_credits.packs_payload(),
    }


@router.get("/credits/pricing-info")
def credits_pricing_info():
    """Paramètres publics pour afficher previews (sans clés ni tarifs détaillés)."""
    return {
        "mru_per_usd": MRU_PER_USD,
        "customer_margin_multiplier": MARGIN_MULTIPLIER,
        "wallet_micro_per_mru": MRU_WALLET_MICRO,
        "dm_packs": dm_credits.packs_payload(),
        "dm_signup_credits": dm_credits.signup_credits(),
    }


@router.post("/credits/topup-requests")
async def create_topup_request(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(require_user),
    file: UploadFile = File(...),
    pack_credits: Optional[int] = Form(default=None),
):
    if not auth_required():
        raise HTTPException(
            status_code=403, detail="La recharge est indisponible sans authentification."
        )
    if user is None:
        raise HTTPException(status_code=401, detail="Connexion requise.")
    if pack_credits is not None and dm_credits.find_pack(pack_credits) is None:
        raise HTTPException(status_code=400, detail="Pack de crédits inconnu.")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(
            status_code=400,
            detail="Format non accepté : envoie une capture PNG, JPG, WEBP ou GIF.",
        )
    raw = await file.read()
    if len(raw) > MAX_IMG_BYTES:
        raise HTTPException(status_code=400, detail="Fichier trop volumineux (max 6 Mo).")
    TOPUP_ROOT.mkdir(parents=True, exist_ok=True)
    user_dir = TOPUP_ROOT / str(user.id)
    user_dir.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    rel = f"{user.id}/{stored}"
    (user_dir / stored).write_bytes(raw)
    row = CreditTopUpRequest(
        user_id=user.id,
        stored_filename=rel,
        original_filename=(file.filename or "capture")[:240],
        status="pending",
        requested_pack_credits=pack_credits,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "status": row.status,
        "message": "Demande enregistrée. Un administrateur créditera ton compte après vérification du virement.",
    }


@router.get("/credits/topup-requests/mine")
def my_topup_requests(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(require_user),
):
    if user is None:
        raise HTTPException(status_code=401, detail="Connexion requise.")
    rows = (
        db.execute(
            select(CreditTopUpRequest)
            .where(CreditTopUpRequest.user_id == user.id)
            .order_by(CreditTopUpRequest.id.desc())
            .limit(50)
        )
        .scalars()
        .all()
    )
    return {
        "requests": [
            {
                "id": r.id,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
                "credits_granted": r.credits_granted,
                "granted_mru_approx": (
                    wallet_units_to_mru_display(r.credits_granted)
                    if r.credits_granted is not None
                    else None
                ),
                "admin_note": r.admin_note,
                "requested_pack_credits": r.requested_pack_credits,
                "dm_credits_granted": r.dm_credits_granted,
            }
            for r in rows
        ],
    }
