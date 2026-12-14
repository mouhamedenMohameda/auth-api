"""Crédits Débloque-moi : 1 crédit = 1 correction ou 1 photo lue par l'IA.

Solde entier ``users.dm_credits``, séparé du portefeuille MRU partagé (les
autres apps, LectureAI…, continuent d'utiliser ``credit_balance``).

Tarifs (variables d'environnement) :
  - ``DM_SIGNUP_CREDITS``  : crédits offerts à l'inscription (défaut 10, sans expiration).
  - ``DM_CREDIT_PACKS``    : packs vendus, ``crédits:prix_MRU`` séparés par des virgules
                             (défaut ``10:10,30:27,100:80``).

Le prix le plus bas par crédit fixe le budget de coût IA par requête côté app
(``prix_min / 3`` pour garantir au moins 200 % de profit) : garder la variable
``DM_MIN_CREDIT_PRICE_MRU`` de l'app alignée sur ces packs.

Chaque mouvement est tracé dans ``dm_credit_transactions``. La consommation est
atomique (``UPDATE … WHERE dm_credits >= n``) : deux requêtes simultanées ne
peuvent pas dépenser le même dernier crédit.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import update
from sqlalchemy.orm import Session

from models import DmCreditTransaction, User

_DEFAULT_PACKS = "10:10,30:27,100:80"


@dataclass(frozen=True)
class Pack:
    credits: int
    price_mru: float

    @property
    def unit_price_mru(self) -> float:
        return self.price_mru / self.credits


def signup_credits() -> int:
    raw = os.getenv("DM_SIGNUP_CREDITS")
    try:
        return max(0, int(raw)) if raw and raw.strip() else 10
    except ValueError:
        return 10


def credit_packs() -> list[Pack]:
    """Packs triés par nombre de crédits. Entrées invalides ignorées."""
    raw = (os.getenv("DM_CREDIT_PACKS") or "").strip() or _DEFAULT_PACKS
    packs: list[Pack] = []
    for part in raw.split(","):
        if ":" not in part:
            continue
        c, p = part.split(":", 1)
        try:
            credits, price = int(c.strip()), float(p.strip())
        except ValueError:
            continue
        if credits > 0 and price > 0:
            packs.append(Pack(credits, price))
    if not packs:
        packs = [Pack(10, 10.0), Pack(30, 27.0), Pack(100, 80.0)]
    return sorted(packs, key=lambda x: x.credits)


def find_pack(credits: Optional[int]) -> Optional[Pack]:
    if credits is None:
        return None
    return next((p for p in credit_packs() if p.credits == credits), None)


def base_unit_price_mru() -> float:
    """Prix d'un crédit dans le plus petit pack (sert aux conversions MRU → crédits)."""
    return credit_packs()[0].unit_price_mru


def mru_to_credits_favorable(mru: float) -> int:
    """Convertit un solde MRU en crédits, arrondi en faveur de l'élève."""
    if mru <= 0:
        return 0
    return int(math.ceil(round(mru / base_unit_price_mru(), 6)))


def packs_payload() -> list[dict]:
    return [
        {
            "credits": p.credits,
            "price_mru": p.price_mru,
            "unit_price_mru": round(p.unit_price_mru, 4),
        }
        for p in credit_packs()
    ]


def _record(
    db: Session,
    user_id: int,
    kind: str,
    delta: int,
    *,
    app_id: Optional[str] = None,
    external_ref: Optional[str] = None,
    note: Optional[str] = None,
) -> DmCreditTransaction:
    balance = db.get(User, user_id).dm_credits  # type: ignore[union-attr]
    tx = DmCreditTransaction(
        user_id=user_id,
        kind=kind,
        delta=delta,
        balance_after=int(balance),
        app_id=app_id,
        external_ref=external_ref,
        note=(note or None) and note[:256],
    )
    db.add(tx)
    return tx


def consume(
    db: Session,
    user_id: int,
    amount: int = 1,
    *,
    app_id: Optional[str] = None,
    external_ref: Optional[str] = None,
    note: Optional[str] = None,
) -> Optional[DmCreditTransaction]:
    """Débite ``amount`` crédits si le solde suffit. ``None`` sinon (rien débité)."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    res = db.execute(
        update(User)
        .where(User.id == user_id, User.dm_credits >= amount)
        .values(dm_credits=User.dm_credits - amount)
        .execution_options(synchronize_session="fetch")
    )
    if res.rowcount == 0:
        db.rollback()
        return None
    tx = _record(db, user_id, "consume", -amount, app_id=app_id, external_ref=external_ref, note=note)
    db.commit()
    db.refresh(tx)
    return tx


def refund(
    db: Session,
    user_id: int,
    consume_tx_id: int,
    *,
    app_id: Optional[str] = None,
    note: Optional[str] = None,
) -> Optional[DmCreditTransaction]:
    """Rend les crédits d'une consommation (échec de l'IA). Une seule fois par consommation."""
    res = db.execute(
        update(DmCreditTransaction)
        .where(
            DmCreditTransaction.id == consume_tx_id,
            DmCreditTransaction.user_id == user_id,
            DmCreditTransaction.kind == "consume",
            DmCreditTransaction.refunded.is_(False),
        )
        .values(refunded=True)
    )
    if res.rowcount == 0:
        db.rollback()
        return None
    original = db.get(DmCreditTransaction, consume_tx_id)
    amount = -int(original.delta)  # type: ignore[union-attr]
    db.execute(
        update(User)
        .where(User.id == user_id)
        .values(dm_credits=User.dm_credits + amount)
        .execution_options(synchronize_session="fetch")
    )
    tx = _record(
        db, user_id, "refund", amount, app_id=app_id,
        external_ref=str(consume_tx_id), note=note,
    )
    db.commit()
    db.refresh(tx)
    return tx


def grant(
    db: Session,
    user_id: int,
    amount: int,
    kind: str,
    *,
    note: Optional[str] = None,
    external_ref: Optional[str] = None,
    allow_negative_result: bool = False,
    commit: bool = True,
) -> DmCreditTransaction:
    """Ajoute (ou retire, si ``amount`` < 0) des crédits. Lève ``ValueError`` si le solde deviendrait négatif."""
    if amount == 0:
        raise ValueError("amount must be non-zero")
    u = db.get(User, user_id)
    if u is None:
        raise ValueError("user not found")
    if not allow_negative_result and int(u.dm_credits) + amount < 0:
        raise ValueError("solde de crédits insuffisant pour ce retrait")
    db.execute(
        update(User)
        .where(User.id == user_id)
        .values(dm_credits=User.dm_credits + amount)
        .execution_options(synchronize_session="fetch")
    )
    tx = _record(db, user_id, kind, amount, external_ref=external_ref, note=note)
    if commit:
        db.commit()
        db.refresh(tx)
    return tx
