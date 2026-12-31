"""Inscription par l'élève : il prouve son numéro en envoyant un message WhatsApp.

1. ``start`` : numéro + mot de passe. Le serveur garde la demande 15 minutes et
   donne un code, déjà écrit dans le message WhatsApp que l'élève envoie.
2. Meta transmet le message (``routes/signup.py``, signature vérifiée). Le compte
   est créé si le code reçu est celui demandé POUR le numéro qui l'envoie.
3. ``claim`` : le téléphone qui a fait la demande reçoit la connexion, une fois.

Rien n'est envoyé à l'élève : recevoir un message est gratuit.

Variables (``.env``) : ``SIGNUP_MODE`` = off (défaut) | beta | on ; en bêta,
``SIGNUP_BETA_CODE`` est demandé. ``SIGNUP_CREDITS`` (3), ``SIGNUP_DAILY_GIFTS``
(200 comptes avec crédits par jour ; au-delà, compte créé sans crédits).
``WHATSAPP_SIGNUP_NUMBER``, ``WHATSAPP_PHONE_NUMBER_ID``, ``WHATSAPP_APP_SECRET``,
``WHATSAPP_VERIFY_TOKEN`` : voir README.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import dm_credits
from models import SignupGift, SignupRequest, User
from phone_norm import normalize_whatsapp, whatsapp_lookup_candidates
from referrals import generate_unique_code
from security import hash_password, jwt_secret

logger = logging.getLogger(__name__)

VALID_MINUTES = 15
MAX_WRONG_CODES = 5
# Assez pour se tromper et recommencer, pas pour remplir la base.
MAX_PENDING_PER_PHONE = 20

_REQUIRED = ("WHATSAPP_SIGNUP_NUMBER", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN")


def env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(env(name)))
    except ValueError:
        return default


def mode() -> str:
    """``off`` tant que WhatsApp n'est pas branché : l'élève ne reste jamais bloqué devant un code."""
    m = env("SIGNUP_MODE").lower()
    if m not in ("beta", "on") or not all(env(k) for k in _REQUIRED):
        return "off"
    if m == "beta" and not env("SIGNUP_BETA_CODE"):
        return "off"
    return m


def allowed(beta_code: Optional[str]) -> bool:
    m = mode()
    if m == "beta":
        return hmac.compare_digest((beta_code or "").strip().encode(), env("SIGNUP_BETA_CODE").encode())
    return m == "on"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _phone_hash(phone: str) -> str:
    return hmac.new(jwt_secret().encode(), f"signup-gift:{phone}".encode(), hashlib.sha256).hexdigest()


def _message(code: str, ar: bool) -> str:
    # L'avertissement protège un élève à qui un inconnu demanderait d'envoyer ce message.
    if ar:
        return f"BacUp {code}\nأنشئ حسابي في BacUp بهذا الرقم.\nلا ترسل هذه الرسالة إذا طلبها منك شخص آخر."
    return f"BacUp {code}\nJe crée mon compte BacUp avec ce numéro.\nN'envoie pas ce message si quelqu'un d'autre te l'a demandé."


class TooMany(Exception):
    pass


def start(db: Session, phone: str, password: str, filiere: Optional[str], ar: bool) -> dict:
    now = _now()
    # Les demandes finies contiennent un mot de passe chiffré : elles ne restent pas en base.
    db.execute(delete(SignupRequest).where(SignupRequest.expires_at < now - timedelta(hours=1)))
    waiting = db.scalar(
        select(func.count()).select_from(SignupRequest).where(
            SignupRequest.whatsapp_phone == phone, SignupRequest.expires_at > now
        )
    )
    if int(waiting or 0) >= MAX_PENDING_PER_PHONE:
        db.commit()
        raise TooMany
    secret, code = secrets.token_urlsafe(32), f"{secrets.randbelow(10**6):06d}"
    db.add(
        SignupRequest(
            secret_hash=_hash(secret),
            code=code,
            whatsapp_phone=phone,
            password_hash=hash_password(password),
            bac_filiere=filiere,
            status="pending",
            created_at=now,
            expires_at=now + timedelta(minutes=VALID_MINUTES),
        )
    )
    db.commit()
    number = "".join(c for c in env("WHATSAPP_SIGNUP_NUMBER") if c.isdigit())
    return {
        "request": secret,
        "code": code,
        "whatsapp_url": f"https://wa.me/{number}?text={quote(_message(code, ar))}",
        "expires_in": VALID_MINUTES * 60,
    }


def _codes(text: str) -> list[str]:
    ascii_text = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text)
    return re.findall(r"(?<!\d)\d{6}(?!\d)", ascii_text)[:3]


def _pending(now: datetime):
    return select(SignupRequest).where(SignupRequest.status == "pending", SignupRequest.expires_at > now)


def receive(db: Session, sender: Optional[str], text: str) -> str:
    """Message WhatsApp reçu. Renvoie ce qui s'est passé (journaux et tests)."""
    codes = _codes(text)
    if not codes:
        return "ignored"
    now = _now()
    if not sender:
        db.execute(
            update(SignupRequest)
            .where(SignupRequest.status == "pending", SignupRequest.expires_at > now, SignupRequest.code.in_(codes))
            .values(number_hidden=True)
        )
        db.commit()
        return "number_hidden"
    try:
        phone = normalize_whatsapp(f"+{sender.lstrip('+')}")
    except ValueError:
        return "ignored"
    waiting = db.execute(_pending(now).where(SignupRequest.whatsapp_phone == phone)).scalars().all()
    if not waiting:
        return "no_request"
    match = next((r for r in waiting if r.code in codes), None)
    if match is None:
        for r in waiting:
            r.wrong_codes += 1
            if r.wrong_codes >= MAX_WRONG_CODES:
                r.status = "blocked"
        db.commit()
        return "wrong_code"
    # Usage unique : un seul des messages identiques (Meta renvoie parfois le même) passe ici.
    taken = db.execute(
        update(SignupRequest)
        .where(SignupRequest.id == match.id, SignupRequest.status == "pending")
        .values(status="creating")
        .execution_options(synchronize_session=False)
    )
    if taken.rowcount != 1:
        db.rollback()
        return "already_used"
    db.expire_all()
    return _create_account(db, match.id, phone, now)


def _create_account(db: Session, request_id: int, phone: str, now: datetime) -> str:
    req = db.get(SignupRequest, request_id)
    digits = phone.lstrip("+")
    # Mêmes valeurs techniques que les comptes créés par l'admin (e-mail et NNI obligatoires en base).
    email, nni = f"{digits}@wa.radar-mr.com", f"WA{digits}"
    taken = select(User.id).where(
        or_(User.whatsapp_phone.in_(whatsapp_lookup_candidates(phone)), User.email == email, User.nni == nni)
    )
    if db.execute(taken).first() is not None:
        req.status = "exists"
        db.commit()
        return "exists"
    user = User(
        email=email,
        password_hash=req.password_hash,
        nni=nni,
        whatsapp_phone=phone,
        credit_balance=0,
        free_hints_remaining=0,
        dm_credits=0,
        bac_filiere=req.bac_filiere,
        referral_code=generate_unique_code(db),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        # L'admin a créé ce compte au même instant.
        db.rollback()
        db.execute(update(SignupRequest).where(SignupRequest.id == request_id).values(status="exists"))
        db.commit()
        return "exists"
    credits = _gift(db, phone, now)
    if credits:
        dm_credits.grant(db, user.id, credits, "signup", note="Crédits de bienvenue (inscription WhatsApp)", commit=False)
    req.status, req.user_id, req.credits = "confirmed", user.id, credits
    db.commit()
    return "created"


def welcome_credits() -> int:
    """Crédits offerts à l'inscription (1 crédit = 1 question à l'IA)."""
    return max(0, _env_int("SIGNUP_CREDITS", 3))


def _gift(db: Session, phone: str, now: datetime) -> int:
    """Crédits de bienvenue : une fois par numéro, et un nombre limité de comptes par jour."""
    credits = welcome_credits()
    key = _phone_hash(phone)
    if credits == 0 or db.get(SignupGift, key) is not None:
        return 0
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)  # minuit à Nouakchott = UTC
    given = db.scalar(select(func.count()).select_from(SignupGift).where(SignupGift.created_at >= today))
    if int(given or 0) >= _env_int("SIGNUP_DAILY_GIFTS", 200):
        logger.warning("inscription : plafond de crédits offerts atteint pour aujourd'hui")
        return 0
    db.add(SignupGift(phone_hash=key, created_at=now))
    return credits


def claim(db: Session, secret: str) -> tuple[str, Optional[User], int]:
    """(état, compte à connecter, crédits offerts). Le compte n'est rendu qu'une seule fois."""
    req = db.execute(select(SignupRequest).where(SignupRequest.secret_hash == _hash(secret))).scalar_one_or_none()
    if req is None:
        return "expired", None, 0
    if req.status == "confirmed":
        done = db.execute(
            update(SignupRequest)
            .where(SignupRequest.id == req.id, SignupRequest.status == "confirmed")
            .values(status="done")
            .execution_options(synchronize_session=False)
        )
        credits, user_id = req.credits, req.user_id
        db.commit()
        user = db.get(User, user_id) if done.rowcount == 1 else None
        return ("confirmed", user, credits) if user else ("done", None, 0)
    if req.status in ("pending", "creating"):
        if _aware(req.expires_at) <= _now():
            return "expired", None, 0
        return ("number_hidden" if req.number_hidden else "pending"), None, 0
    return req.status, None, 0


def valid_signature(raw: bytes, header: Optional[str]) -> bool:
    """Message bien envoyé par Meta (``X-Hub-Signature-256``), sinon n'importe qui créerait des comptes."""
    secret = env("WHATSAPP_APP_SECRET")
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header[7:].strip().encode())


def messages(payload: object):
    """(expéditeur ou None, texte) des messages reçus sur NOTRE numéro."""
    if not isinstance(payload, dict):
        return
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            value = (change or {}).get("value") or {}
            if str((value.get("metadata") or {}).get("phone_number_id")) != env("WHATSAPP_PHONE_NUMBER_ID"):
                continue
            for m in value.get("messages") or []:
                if m.get("type") == "text":
                    yield m.get("from") or None, str((m.get("text") or {}).get("body") or "")[:1000]
