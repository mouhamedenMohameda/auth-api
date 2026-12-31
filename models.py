"""Modèles SQLAlchemy de l'API auth/billing partagée.

Conservé du LectureAI : User (sans champs spécifiques transcription/WhatsApp/Telegram),
CreditTopUpRequest, ReferralEvent.
Ajouté : WalletTransaction (audit S2S des débits/crédits par app consommatrice).
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


class User(Base):
    """Utilisateur applicatif partagé entre tous les apps (Débloque-moi, LectureAI, etc.).

    Portefeuille (`credit_balance`) :
      Solde en **unités entières** (pas de fraction stockée).
      ``MRU_affiché ≈ credit_balance / MRU_WALLET_MICRO`` (voir ``pricing``).
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    nni: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    whatsapp_phone: Mapped[str] = mapped_column(
        String(32), unique=True, index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    credit_balance: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
        default=0,
        comment=(
            "Solde portefeuille en unités entières. "
            "MRU affiché ≈ credit_balance / MRU_WALLET_MICRO (voir pricing.py)."
        ),
    )
    credits_expire_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    is_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false(), default=False
    )

    # Parrainage : code public unique généré au signup (alphanum sans 0/O/I/1).
    referral_code: Mapped[Optional[str]] = mapped_column(
        String(16), unique=True, index=True, nullable=True
    )
    referred_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    has_paid_topup: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false(), default=False
    )

    # ─── Free hints (uploads gratuits limités dans le temps) ────────────────
    # À l'inscription, on alloue N hints gratuits valides pendant H heures.
    # Chaque appel /api/hint Débloque-moi consomme un free hint (skip MRU)
    # tant qu'il en reste ET que la deadline n'est pas dépassée. Après quoi
    # on bascule sur le portefeuille MRU classique.
    free_hints_remaining: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", default=0
    )
    free_hints_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )

    # Série du bac de l'élève (Débloque-moi) : "C" ou "D". Demandée une seule
    # fois côté app, modifiable depuis le profil. NULL = pas encore choisie.
    bac_filiere: Mapped[Optional[str]] = mapped_column(String(4), nullable=True, default=None)

    # ─── Crédits Débloque-moi ───────────────────────────────────────────────
    # Solde propre à Débloque-moi, séparé du portefeuille MRU partagé (LectureAI…).
    # 1 crédit = 1 correction ou 1 photo lue. Pas d'expiration. Mouvements
    # tracés dans ``dm_credit_transactions`` (voir ``dm_credits.py``).
    dm_credits: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", default=0
    )
    # Compte créé par un admin (ou mot de passe réinitialisé par un admin) :
    # l'élève doit choisir son propre mot de passe à la connexion suivante.
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false(), default=False)
    # Abonnement vidéos BacUp (payé sur WhatsApp, activé par l'admin) : date de
    # fin, NULL = jamais abonné. Les vidéos payantes s'ouvrent tant qu'elle est
    # dans le futur. Mouvements tracés dans ``video_subscription_events``.
    video_sub_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Téléphone lié d'un abonné (identifiant donné par auth-api à l'appli) ;
    # changé seulement par l'admin. Voir ``sessions.py``.
    bacup_device_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    bacup_device_bound_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    bacup_device_changes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)

    topup_requests: Mapped[list["CreditTopUpRequest"]] = relationship(
        "CreditTopUpRequest", back_populates="user", cascade="all, delete-orphan"
    )


class CreditTopUpRequest(Base):
    __tablename__ = "credit_top_up_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stored_filename: Mapped[str] = mapped_column(String(384), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True, default="pending"
    )
    credits_granted: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Débloque-moi : pack demandé par l'élève (nombre de crédits) et crédits
    # réellement accordés à la validation (NULL = recharge MRU classique).
    requested_pack_credits: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dm_credits_granted: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    admin_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    user: Mapped["User"] = relationship("User", back_populates="topup_requests")


class ReferralEvent(Base):
    """Trace d'un bonus parrainage attribué — audit + idempotence.

    ``kind`` :
      - ``signup``                   : petit bonus immédiat à l'inscription.
      - ``first_paid_topup_approved``: gros bonus à la 1ère recharge approuvée.
    """

    __tablename__ = "referral_events"
    __table_args__ = (
        UniqueConstraint("referred_user_id", "kind", name="uq_referral_events_user_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    referrer_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    referred_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    referrer_bonus_units: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", default=0
    )
    referred_bonus_units: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", default=0
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WalletTransaction(Base):
    """Audit des opérations sur le portefeuille (débits/crédits par app consommatrice).

    Permet de tracer quel app a consommé combien chez quel user — utile pour la facturation
    interne et le suivi par app (Débloque-moi vs LectureAI etc.).
    """

    __tablename__ = "wallet_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Identifiant de l'app consommatrice (ex: "debloquemoi", "lecturai").
    app_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Sens : "debit" (consommation) | "credit" (remboursement / top-up).
    direction: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    # Montant en unités portefeuille (entiers).
    amount_units: Mapped[int] = mapped_column(Integer, nullable=False)
    # Solde APRÈS l'opération (pour pouvoir reconstruire l'historique).
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    # Référence externe optionnelle (ex: ID de réponse Groq, ID interne de l'app).
    external_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    # Métadonnée libre (ex: "ocr", "hint level 3", "topup #42 approved").
    note: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DmCreditTransaction(Base):
    """Journal des mouvements de crédits Débloque-moi (audit + remboursements).

    ``kind`` : signup | consume | refund | topup | admin | referral | conversion.
    ``delta`` est signé (négatif pour une consommation). Une consommation ne
    peut être remboursée qu'une fois (``refunded``).
    """

    __tablename__ = "dm_credit_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    app_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    external_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    note: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    refunded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false(), default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class VideoSubscriptionEvent(Base):
    """Journal de l'abonnement vidéos : chaque activation, prolongation ou arrêt.

    ``kind`` : activate | stop. ``payment_ref`` (référence de la transaction
    reçue sur WhatsApp) est unique : une même preuve ne sert qu'une fois.
    """

    __tablename__ = "video_subscription_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    amount_mru: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    payment_ref: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)
    until_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    admin_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class BacupSession(Base):
    """Une connexion BacUp (téléphone ou site). Son ``id`` est le ``sid`` du jeton.

    ``revoked_at`` rempli : session fermée (``revoked_reason`` : remplacee,
    nouvel_appareil, admin). Voir ``sessions.py``.
    """

    __tablename__ = "bacup_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client: Mapped[str] = mapped_column(String(8), nullable=False)
    device_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class HistorySession(Base):
    """Un exercice traité par l'élève (historique « Mes exercices »), partagé entre ses appareils.

    ``data`` contient la session telle que le site et l'appli la manipulent (JSON :
    énoncé, corrections rangées par question…). ``updated_at_ms`` est l'horodatage
    client (ms) : la version la plus récente gagne. Une session supprimée reste
    en « pierre tombale » (``deleted=True``, ``data=None``) pour qu'un appareil
    resté hors ligne ne la fasse pas réapparaître.
    """

    __tablename__ = "history_sessions"
    __table_args__ = (UniqueConstraint("user_id", "session_id", name="uq_history_user_session"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    data: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    server_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ServiceCheck(Base):
    """Dernier état connu d'un service surveillé (voir ``surveillance.py``)."""

    __tablename__ = "service_checks"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    # Contrôles ratés d'affilée : l'alerte part au troisième, pas à la première micro-coupure.
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_failure_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class ServiceIncident(Base):
    """Panne constatée : ``ended_at`` NULL = toujours en cours."""

    __tablename__ = "service_incidents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    detail: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Notification envoyée ? Sinon le contrôle suivant réessaie.
    start_notified: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false(), default=False)
    end_notified: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false(), default=False)


class AdminPushToken(Base):
    """Téléphone de l'admin qui reçoit les alertes (jeton Expo)."""

    __tablename__ = "admin_push_tokens"

    token: Mapped[str] = mapped_column(String(200), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SignupRequest(Base):
    """Inscription en attente du message WhatsApp de l'élève (voir ``signup.py``)."""

    __tablename__ = "signup_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Empreinte du secret gardé par le téléphone de l'élève pour suivre SA demande.
    secret_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    code: Mapped[str] = mapped_column(String(6), nullable=False)
    whatsapp_phone: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    bac_filiere: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    # pending | confirmed | exists (numéro déjà inscrit) | blocked (trop de codes faux) | done (connexion donnée)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    wrong_codes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Le bon code est arrivé, mais WhatsApp n'a pas donné le numéro (nom d'utilisateur).
    number_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false(), default=False)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    credits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SignupGift(Base):
    """Numéros ayant déjà reçu les crédits de bienvenue : supprimer son compte et se
    réinscrire n'en redonne pas. Empreinte seulement, jamais le numéro."""

    __tablename__ = "signup_gifts"

    phone_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
