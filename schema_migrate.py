"""Migrations de schéma idempotentes pour l'évolution non-destructive de la DB.

``Base.metadata.create_all()`` crée les nouvelles tables ; ces fonctions ajoutent
les colonnes manquantes aux tables existantes (utile quand on migre depuis une
ancienne DB LectureAI vers la DB partagée).

Pour les nouveaux déploiements, ces fonctions sont essentiellement des no-ops.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def _has_column(insp, table: str, col: str) -> bool:
    try:
        cols = {c["name"] for c in insp.get_columns(table)}
        return col in cols
    except Exception:
        return False


def _add_column_safe(engine: Engine, table: str, col: str, ddl: str) -> None:
    """Ajoute une colonne si absente. ``ddl`` contient le type SQL et un DEFAULT/NULL."""
    insp = inspect(engine)
    if table not in insp.get_table_names():
        return  # table créée par metadata.create_all
    if _has_column(insp, table, col):
        return
    sql = f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"
    try:
        with engine.begin() as conn:
            conn.execute(text(sql))
        logger.info("schema_migrate: added %s.%s", table, col)
    except Exception as e:
        logger.warning("schema_migrate: could not add %s.%s (%s)", table, col, e)


def ensure_credit_schema(engine: Engine) -> None:
    """Ajoute les colonnes credit_balance / credits_expire_at / is_admin / has_paid_topup."""
    _add_column_safe(engine, "users", "credit_balance", "INTEGER NOT NULL DEFAULT 0")
    _add_column_safe(engine, "users", "credits_expire_at", "TIMESTAMP NULL")
    _add_column_safe(engine, "users", "is_admin", "BOOLEAN NOT NULL DEFAULT 0")
    _add_column_safe(engine, "users", "has_paid_topup", "BOOLEAN NOT NULL DEFAULT 0")


def ensure_referrals_schema(engine: Engine) -> None:
    """Ajoute les colonnes referral_code / referred_by_user_id à users."""
    _add_column_safe(engine, "users", "referral_code", "VARCHAR(16) NULL")
    _add_column_safe(engine, "users", "referred_by_user_id", "INTEGER NULL")


def ensure_free_hints_schema(engine: Engine) -> None:
    """Ajoute les colonnes free_hints_remaining / free_hints_expires_at à users.

    Users existants → free_hints_remaining=0 (pas de rétro-activité voulue).
    """
    _add_column_safe(engine, "users", "free_hints_remaining", "INTEGER NOT NULL DEFAULT 0")
    _add_column_safe(engine, "users", "free_hints_expires_at", "TIMESTAMP NULL")


def ensure_profile_schema(engine: Engine) -> None:
    """Ajoute la colonne bac_filiere (série du bac : C / D) à users."""
    _add_column_safe(engine, "users", "bac_filiere", "VARCHAR(4) NULL")


def ensure_dm_credits_schema(engine: Engine) -> None:
    """Crédits Débloque-moi : colonne ``users.dm_credits`` et colonnes de pack sur les recharges.

    À la première création de ``users.dm_credits``, les corrections gratuites
    encore valides (``free_hints_remaining`` non expirées) deviennent des crédits,
    pour qu'aucun élève ne perde ce qu'il avait. La table ``dm_credit_transactions``
    est créée par ``metadata.create_all``.
    """
    insp = inspect(engine)
    fresh = "users" in insp.get_table_names() and not _has_column(insp, "users", "dm_credits")
    _add_column_safe(engine, "users", "dm_credits", "INTEGER NOT NULL DEFAULT 0")
    _add_column_safe(engine, "credit_top_up_requests", "requested_pack_credits", "INTEGER NULL")
    _add_column_safe(engine, "credit_top_up_requests", "dm_credits_granted", "INTEGER NULL")
    _add_column_safe(engine, "users", "must_change_password", "BOOLEAN NOT NULL DEFAULT 0")
    if not fresh:
        return
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE users SET dm_credits = free_hints_remaining "
                    "WHERE free_hints_remaining > 0 AND free_hints_expires_at IS NOT NULL "
                    "AND free_hints_expires_at > CURRENT_TIMESTAMP"
                )
            )
        logger.info("schema_migrate: free hints encore valides reportés en crédits Débloque-moi")
    except Exception as e:
        logger.warning("schema_migrate: report des free hints impossible (%s)", e)


def ensure_video_sub_schema(engine: Engine) -> None:
    """Abonnement vidéos : colonne ``users.video_sub_until`` (la table du journal
    ``video_subscription_events`` est créée par ``metadata.create_all``)."""
    _add_column_safe(engine, "users", "video_sub_until", "TIMESTAMP NULL")


def ensure_bacup_sessions_schema(engine: Engine) -> None:
    """Sessions BacUp : téléphone lié d'un abonné (la table ``bacup_sessions``
    est créée par ``metadata.create_all``)."""
    _add_column_safe(engine, "users", "bacup_device_id", "VARCHAR(64) NULL")
    _add_column_safe(engine, "users", "bacup_device_bound_at", "TIMESTAMP NULL")
    _add_column_safe(engine, "users", "bacup_device_changes", "INTEGER NOT NULL DEFAULT 0")
