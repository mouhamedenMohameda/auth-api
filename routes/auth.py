import logging
import os
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from credits_logic import (
    registration_bonus_credits,
    registration_validity_days,
)
from credits_wallet import as_utc_aware, utc_now, wallet_block_reason
from admin_sync import apply_designated_admin, designated_admin_email_lower, email_matches_designated_admin
from database import get_db
from deps import auth_required, get_current_user_optional, require_user
from models import (
    BacupSession,
    CreditTopUpRequest,
    DmCreditTransaction,
    HistorySession,
    ReferralEvent,
    User,
    VideoSubscriptionEvent,
    WalletTransaction,
)
from pricing import wallet_units_to_mru_display
from phone_norm import normalize_nni, normalize_whatsapp, whatsapp_lookup_candidates
from referrals import (
    attach_referrer_and_apply_signup_bonus,
    generate_unique_code,
    normalize_code as normalize_referral_code,
)
from rate_limit import limiter
import sessions
import video_subs
from security import create_access_token, hash_password, verify_password

router = APIRouter(tags=["auth"])
log = logging.getLogger(__name__)

# Captures de paiement envoyées avec les demandes de recharge (cf. routes/credits.py).
TOPUP_ROOT = Path(__file__).resolve().parent.parent / "data" / "topups"

# Comptes perdus lors d’une perte de base : message de connexion explicite si l’e-mail n’existe plus en base.
# Configurable via env var LEGACY_REREGISTER_EMAILS (séparés par virgule).
def _load_legacy_reregister_emails() -> frozenset[str]:
    raw = os.getenv("LEGACY_REREGISTER_EMAILS", "")
    return frozenset(
        e.strip().lower() for e in raw.split(",") if e.strip()
    )


_LEGACY_REREGISTER_LOGIN_HINT_EMAILS = _load_legacy_reregister_emails()

_LEGACY_REREGISTER_LOGIN_HINT_DETAIL = (
    "Aucun compte avec cette adresse. Passe d’abord par l’onglet « Créer un compte » (même e-mail), puis « Connexion »."
)


def _mask_nni(nni: str) -> str:
    if len(nni) <= 4:
        return "****"
    return "*" * (len(nni) - 4) + nni[-4:]


def _mask_phone(phone: str) -> str:
    d = "".join(c for c in phone if c.isdigit())
    if len(d) <= 4:
        return "****"
    return "***" + d[-4:]


def _user_payload(u: User) -> dict:
    return {
        "email": u.email,
        "nni_masked": _mask_nni(u.nni),
        "whatsapp_masked": _mask_phone(u.whatsapp_phone),
        "is_admin": email_matches_designated_admin(u.email),
        "must_change_password": bool(u.must_change_password),
    }


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def public_registration_enabled() -> bool:
    """Inscription libre (``/auth/register``). Débloque-moi crée les comptes depuis l'admin ;
    laisser à true seulement si une autre app du portefeuille partagé en a besoin."""
    return _env_flag("PUBLIC_REGISTRATION", True)


def self_password_reset_enabled() -> bool:
    """Réinitialisation « e-mail + NNI + WhatsApp » (faible). Débloque-moi passe par l'admin."""
    return _env_flag("SELF_PASSWORD_RESET", True)


class RegisterBody(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    nni: str
    whatsapp: str
    # Code de parrainage optionnel (alphanum sans 0/O/I/1, 6–16 chars). Validation tolérante :
    # un code invalide est silencieusement ignoré (mieux qu'un 422 confus pour l'utilisateur final).
    referral_code: Optional[str] = Field(default=None, max_length=24)

    @field_validator("nni", mode="before")
    @classmethod
    def nni_norm(cls, v: str) -> str:
        return normalize_nni(str(v).strip())

    @field_validator("whatsapp", mode="before")
    @classmethod
    def wa_norm(cls, v: str) -> str:
        return normalize_whatsapp(str(v).strip())


class BacupClientFields(BaseModel):
    """Champs envoyés par BacUp (site et appli) pour ouvrir une session BacUp (sessions.py).

    Sans ``app`` : ancien client ou autre appli (LectureAI) → jeton sans session.
    """

    app: Optional[str] = Field(default=None, max_length=16)
    client: Optional[str] = Field(default=None, max_length=8)
    device_id: Optional[str] = Field(default=None, max_length=64)


class LoginBody(BacupClientFields):
    # E-mail OU numéro WhatsApp (les comptes créés par l'admin se connectent au numéro).
    email: str = Field(min_length=3, max_length=254)
    password: str


def issue_token(db: Session, user: User, fields: Optional[BacupClientFields] = None) -> dict:
    """Jeton de connexion ; pour BacUp, ouvre aussi une session (et lie le téléphone d'un abonné).

    Lève 403 si l'abonné se connecte depuis un téléphone qui n'est pas le sien (verrou allumé).
    """
    if fields is None or (fields.app or "").strip().lower() != "bacup":
        return {"access_token": create_access_token(user.id, user.email), "token_type": "bearer"}
    try:
        sess, device = sessions.open_session(db, user, client=(fields.client or "app"), device_id=fields.device_id)
    except sessions.DeviceRefused as e:
        raise HTTPException(status_code=403, detail=str(e)) from None
    out: dict = {"access_token": create_access_token(user.id, user.email, sid=sess.id), "token_type": "bearer"}
    if device:
        out["device_id"] = device
    return out


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


class ResetBody(BaseModel):
    """Réinitialisation : vérification par re-saisie e-mail + NNI + WhatsApp (aucun envoi automatique)."""

    email: EmailStr
    nni: str
    whatsapp: str
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("nni", mode="before")
    @classmethod
    def nni_norm(cls, v: str) -> str:
        return normalize_nni(str(v).strip())

    @field_validator("whatsapp", mode="before")
    @classmethod
    def wa_check(cls, v: str) -> str:
        # Saisie gardée telle quelle : la route cherche le compte sous toutes ses formes.
        raw = str(v or "").strip()
        whatsapp_lookup_candidates(raw)
        return raw


def _find_by_whatsapp(db: Session, raw: str, *extra) -> Optional[User]:
    """Compte dont le numéro correspond à la saisie, quel que soit son format
    (8 chiffres, +222, 00222…). La forme canonique passe avant l'ancienne."""
    try:
        cands = whatsapp_lookup_candidates(raw)
    except ValueError:
        return None
    rows = db.execute(select(User).where(User.whatsapp_phone.in_(cands), *extra)).scalars().all()
    by_phone = {u.whatsapp_phone: u for u in rows}
    for c in cands:
        if c in by_phone:
            return by_phone[c]
    return None


@router.get("/auth/config")
def auth_config():
    return {
        "auth_required": auth_required(),
        "designated_admin_configured": bool(designated_admin_email_lower()),
    }


@router.post("/auth/register")
def register(request: Request, body: RegisterBody, db: Session = Depends(get_db)):
    if not auth_required():
        raise HTTPException(
            status_code=403,
            detail="Les inscriptions sont désactivées lorsque AUTH_REQUIRED=false.",
        )
    if not public_registration_enabled():
        raise HTTPException(
            status_code=403,
            detail="Les comptes sont créés sur demande : contacte-nous sur WhatsApp.",
        )
    bonus = registration_bonus_credits()
    # Les crédits Débloque-moi de bienvenue ne sont donnés qu'aux comptes créés
    # par l'admin (voir routes/admin_users.py) : pas de crédits gratuits en libre-service.
    user = User(
        email=body.email.strip().lower(),
        password_hash=hash_password(body.password),
        nni=body.nni,
        whatsapp_phone=body.whatsapp,
        credit_balance=bonus,
        credits_expire_at=(utc_now() + timedelta(days=registration_validity_days())) if bonus > 0 else None,
        free_hints_remaining=0,
        free_hints_expires_at=None,
        dm_credits=0,
        referral_code=generate_unique_code(db),
    )
    db.add(user)
    try:
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="Cet e-mail, ce NNI ou ce numéro WhatsApp est déjà enregistré.",
        ) from None
    apply_designated_admin(db)
    db.refresh(user)
    # Parrainage : tolérant — un code invalide / inconnu / self-référence n'empêche pas l'inscription.
    if body.referral_code and normalize_referral_code(body.referral_code):
        try:
            attach_referrer_and_apply_signup_bonus(db, user, body.referral_code)
            db.refresh(user)
        except Exception:
            db.rollback()
    token = create_access_token(user.id, user.email)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_payload(user),
    }


@router.post("/auth/login")
def login(request: Request, body: LoginBody, db: Session = Depends(get_db)):
    if not auth_required():
        raise HTTPException(
            status_code=403,
            detail="La connexion est désactivée lorsque AUTH_REQUIRED=false.",
        )
    ident = body.email.strip()
    if "@" in ident:
        email = ident.lower()
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    else:
        email = ""
        user = _find_by_whatsapp(db, ident)
        if user is None or not verify_password(body.password, user.password_hash):
            raise HTTPException(status_code=401, detail="Numéro ou mot de passe incorrect.")
    if user and verify_password(body.password, user.password_hash):
        return {**issue_token(db, user, body), "user": _user_payload(user)}
    if user is None and email in _LEGACY_REREGISTER_LOGIN_HINT_EMAILS:
        raise HTTPException(status_code=401, detail=_LEGACY_REREGISTER_LOGIN_HINT_DETAIL)
    raise HTTPException(status_code=401, detail="E-mail ou mot de passe incorrect.")


@router.get("/auth/me")
def me(
    user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not auth_required():
        return {"authenticated": False, "auth_disabled": True}
    if user is None:
        raise HTTPException(status_code=401, detail="Non authentifié.")
    u = db.get(User, user.id)
    if not u:
        raise HTTPException(status_code=401, detail="Non authentifié.")
    br = wallet_block_reason(u)
    exp = u.credits_expire_at
    fh_exp = as_utc_aware(u.free_hints_expires_at)
    now = utc_now()
    # Si la deadline est passée, les free hints sont effectivement nuls (même
    # si la colonne contient encore un solde — c'est l'expiration qui prime).
    fh_expired = fh_exp is None or fh_exp < now
    fh_remaining = 0 if fh_expired else int(u.free_hints_remaining or 0)
    return {
        "authenticated": True,
        "user": {
            "email": u.email,
            "nni_masked": _mask_nni(u.nni),
            "whatsapp_masked": _mask_phone(u.whatsapp_phone),
            "is_admin": email_matches_designated_admin(u.email),
            "credit_balance": u.credit_balance,
            "balance_mru": wallet_units_to_mru_display(int(u.credit_balance)),
            "credits_expire_at": exp.isoformat() if exp else None,
            "credits_blocked_reason": br,
            "can_use_paid_features": (br is None) or (fh_remaining > 0),
            "referral_code": u.referral_code,
            # Free hints (uploads gratuits)
            "free_hints_remaining": fh_remaining,
            "free_hints_expires_at": fh_exp.isoformat() if fh_exp else None,
            # Série du bac (Débloque-moi) : "C", "D" ou None si pas encore choisie
            "bac_filiere": u.bac_filiere,
            # Crédits Débloque-moi (1 crédit = 1 correction ou 1 photo)
            "dm_credits": int(u.dm_credits or 0),
            # Mot de passe temporaire donné par l'admin : à changer avant de continuer
            "must_change_password": bool(u.must_change_password),
            # Abonnement vidéos BacUp : date de fin (ISO) et état
            **video_subs.state(u),
        },
    }


BAC_FILIERES = ("C", "D")


class ProfileBody(BaseModel):
    bac_filiere: str

    @field_validator("bac_filiere", mode="before")
    @classmethod
    def filiere_norm(cls, v: str) -> str:
        f = str(v or "").strip().upper()
        if f not in BAC_FILIERES:
            raise ValueError("bac_filiere doit être C ou D.")
        return f


@router.patch("/auth/me/profile")
def update_profile(
    body: ProfileBody,
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Met à jour le profil de l'utilisateur connecté (pour l'instant : série du bac)."""
    if user is None:
        raise HTTPException(status_code=403, detail="Authentification désactivée.")
    u = db.get(User, user.id)
    if not u:
        raise HTTPException(status_code=401, detail="Non authentifié.")
    u.bac_filiere = body.bac_filiere
    db.commit()
    return {"ok": True, "bac_filiere": u.bac_filiere}


@router.post("/auth/reset-password")
def reset_password(request: Request, body: ResetBody, db: Session = Depends(get_db)):
    """Met à jour le mot de passe si e-mail + NNI + WhatsApp correspondent au compte (pas d’OTP ni WhatsApp automatique)."""
    if not auth_required() or not self_password_reset_enabled():
        raise HTTPException(status_code=403, detail="Réinitialisation indisponible : contacte-nous sur WhatsApp.")
    email = body.email.strip().lower()
    user = _find_by_whatsapp(db, body.whatsapp, User.email == email, User.nni == body.nni)
    if not user:
        raise HTTPException(
            status_code=400,
            detail="Ces informations ne correspondent à aucun compte ou ne sont pas identiques à celles enregistrées.",
        )

    user.password_hash = hash_password(body.new_password)
    db.add(user)
    db.commit()
    return {"message": "Mot de passe mis à jour. Tu peux te connecter avec le nouveau mot de passe."}


@router.post("/auth/change-password")
def change_password(
    body: ChangePasswordBody,
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    """L'utilisateur connecté remplace son mot de passe (obligatoire après un mot de passe temporaire)."""
    if user is None:
        raise HTTPException(status_code=403, detail="Authentification désactivée.")
    u = db.get(User, user.id)
    if not u or not verify_password(body.current_password, u.password_hash):
        raise HTTPException(status_code=400, detail="Mot de passe actuel incorrect.")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=400, detail="Choisis un mot de passe différent de l'actuel.")
    u.password_hash = hash_password(body.new_password)
    u.must_change_password = False
    db.commit()
    return {"ok": True}


class DeleteAccountBody(BaseModel):
    password: str = Field(min_length=1, max_length=128)


@router.post("/auth/me/delete")
def delete_account(
    body: DeleteAccountBody,
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Suppression définitive du compte par l'élève (App Store 5.1.1(v), Play Store).

    Confirmée par le mot de passe. Efface le compte et tout ce qui lui est rattaché :
    demandes de recharge (et leurs captures), mouvements de crédits, événements de
    parrainage, historique des exercices. Les filleuls gardent leur compte (leur parrain passe à vide).
    Le compte admin désigné ne peut pas être supprimé ici.
    """
    if user is None:
        raise HTTPException(status_code=403, detail="Authentification désactivée.")
    u = db.get(User, user.id)
    if not u:
        raise HTTPException(status_code=401, detail="Non authentifié.")
    if not verify_password(body.password, u.password_hash):
        raise HTTPException(status_code=400, detail="Mot de passe incorrect.")
    if email_matches_designated_admin(u.email):
        raise HTTPException(status_code=403, detail="Le compte administrateur ne peut pas être supprimé depuis l'app.")

    uid = u.id
    # SQLite n'applique pas les ON DELETE sans PRAGMA foreign_keys : on efface à la main.
    db.execute(delete(CreditTopUpRequest).where(CreditTopUpRequest.user_id == uid))
    db.execute(delete(DmCreditTransaction).where(DmCreditTransaction.user_id == uid))
    db.execute(delete(WalletTransaction).where(WalletTransaction.user_id == uid))
    db.execute(delete(HistorySession).where(HistorySession.user_id == uid))
    db.execute(delete(VideoSubscriptionEvent).where(VideoSubscriptionEvent.user_id == uid))
    db.execute(delete(BacupSession).where(BacupSession.user_id == uid))
    db.execute(
        delete(ReferralEvent).where(
            or_(ReferralEvent.referrer_user_id == uid, ReferralEvent.referred_user_id == uid)
        )
    )
    db.execute(update(User).where(User.referred_by_user_id == uid).values(referred_by_user_id=None))
    db.execute(delete(User).where(User.id == uid))
    db.commit()

    # Après le commit : une capture orpheline vaut mieux qu'un compte à moitié effacé.
    user_dir = TOPUP_ROOT / str(uid)
    try:
        if user_dir.is_dir():
            shutil.rmtree(user_dir)
    except OSError:
        log.warning("Captures de recharge non effacées pour l'utilisateur %s", uid)

    log.info("Compte %s supprimé par son titulaire", uid)
    return {"ok": True, "message": "Ton compte a été supprimé."}
