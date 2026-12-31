"""Inscription par l'élève avec un message WhatsApp (règles dans ``signup.py``)."""

from __future__ import annotations

import hmac
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

import signup
from database import get_db
from deps import auth_required
from phone_norm import normalize_whatsapp
from rate_limit import limiter
from routes.auth import BacupClientFields, _user_payload, issue_token

router = APIRouter(tags=["signup"])
logger = logging.getLogger(__name__)

MAX_WEBHOOK_BYTES = 1_000_000


class ConfigBody(BaseModel):
    beta_code: Optional[str] = Field(default=None, max_length=64)


class StartBody(ConfigBody):
    whatsapp: str = Field(max_length=40)
    # bcrypt ignore ce qui dépasse 72 octets.
    password: str = Field(min_length=8, max_length=72)
    bac_filiere: Optional[str] = None
    locale: Optional[str] = Field(default=None, max_length=5)

    @field_validator("whatsapp")
    @classmethod
    def wa_norm(cls, v: str) -> str:
        return normalize_whatsapp(v)

    @field_validator("bac_filiere", mode="before")
    @classmethod
    def filiere_norm(cls, v):
        f = str(v or "").strip().upper()
        if f and f not in ("C", "D"):
            raise ValueError("bac_filiere doit être C ou D.")
        return f or None


class StatusBody(BacupClientFields):
    request: str = Field(min_length=20, max_length=100)


def _open(beta_code: Optional[str]) -> bool:
    return auth_required() and signup.allowed(beta_code)


@router.post("/auth/signup/config")
def config(body: ConfigBody):
    """L'écran d'inscription s'affiche-t-il ? Sinon : demande à l'admin, comme avant.

    ``credits`` : crédits offerts à l'inscription, que l'appli annonce à l'élève sans compte
    (une fois par numéro : un numéro déjà inscrit n'en reçoit pas).
    """
    enabled = _open(body.beta_code)
    return {"enabled": enabled, "credits": signup.welcome_credits() if enabled else 0}


@router.post("/auth/signup/start")
def start(body: StartBody, db: Session = Depends(get_db)):
    if not _open(body.beta_code):
        raise HTTPException(status_code=403, detail="Les comptes sont créés sur demande : contacte-nous sur WhatsApp.")
    try:
        return signup.start(db, body.whatsapp, body.password, body.bac_filiere, body.locale == "ar")
    except signup.TooMany:
        raise HTTPException(status_code=429, detail="Trop d'essais avec ce numéro. Réessaie dans 15 minutes.") from None


# Appelée toutes les trois secondes, souvent derrière une même IP (opérateurs
# mobiles) : la limite par IP bloquerait des élèves. Le secret fait 256 bits.
@router.post("/auth/signup/status")
def status(body: StatusBody, db: Session = Depends(get_db)):
    state, user, credits = signup.claim(db, body.request)
    if user is None:
        return {"status": state}
    return {
        "status": state,
        "credits": credits,
        **issue_token(db, user, body),
        "user": _user_payload(user),
    }


@router.get("/whatsapp/webhook")
def webhook_check(request: Request):
    """Vérification demandée par Meta quand on enregistre l'adresse."""
    q = request.query_params
    token = signup.env("WHATSAPP_VERIFY_TOKEN")
    if not token or q.get("hub.mode") != "subscribe" or not hmac.compare_digest(
        (q.get("hub.verify_token") or "").encode(), token.encode()
    ):
        raise HTTPException(status_code=403, detail="Refusé.")
    return Response(q.get("hub.challenge") or "", media_type="text/plain")


async def _signed_body(request: Request) -> bytes:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Trop gros.")
    if not signup.valid_signature(raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=403, detail="Signature refusée.")
    return raw


@router.post("/whatsapp/webhook")
def webhook(raw: bytes = Depends(_signed_body), db: Session = Depends(get_db)):
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="JSON invalide.") from None
    if signup.mode() == "off":
        return {"ok": True}
    for sender, text in signup.messages(payload):
        # Jamais le numéro ni le code dans les journaux.
        logger.info("inscription WhatsApp : %s", signup.receive(db, sender, text))
    return {"ok": True}


# En appel, pas en décorateur : l'enveloppe de slowapi cacherait les types à FastAPI.
for _route in (status, webhook_check, webhook):
    limiter.exempt(_route)
