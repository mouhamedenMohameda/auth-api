"""Règles de l'historique « Mes exercices » partagé entre appareils (sans dépendance).

Le site et l'appli enregistrent chacun leurs sessions (un exercice traité, avec ses
corrections rangées par question). Ce module valide une session reçue et décide
si elle remplace celle déjà stockée : la plus récente (``updatedAt`` client) gagne,
et une session supprimée ne revient pas.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

# Même plafond que le site et l'appli (MAX_SESSIONS).
MAX_SESSIONS = 50
# Une session = texte d'énoncé + corrections ; 256 Ko laisse une large marge.
MAX_SESSION_BYTES = 256 * 1024
MAX_IMPORT = 100

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class InvalidSession(ValueError):
    pass


def _ms(v: Any, fallback: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return fallback
    if v != v or v < 0:  # NaN, négatif
        return fallback
    return int(v)


def valid_session_id(session_id: Any) -> bool:
    return isinstance(session_id, str) and bool(_ID_RE.match(session_id))


def normalize_session(raw: Any, now_ms: int) -> dict[str, Any]:
    """Valide une session envoyée par un client et la renvoie prête à stocker.

    Lève ``InvalidSession`` si elle est inutilisable. Les champs inconnus sont
    gardés (le format peut évoluer côté client), dans la limite de taille.
    """
    if not isinstance(raw, dict):
        raise InvalidSession("Session invalide.")
    sid = raw.get("id")
    if not valid_session_id(sid):
        raise InvalidSession("Identifiant de session invalide.")
    if not isinstance(raw.get("exercise"), str):
        raise InvalidSession("Énoncé manquant.")
    if not isinstance(raw.get("groups"), list):
        raise InvalidSession("Corrections manquantes.")
    out = dict(raw)
    updated = _ms(raw.get("updatedAt"), now_ms)
    out["updatedAt"] = updated
    out["createdAt"] = _ms(raw.get("createdAt"), updated)
    if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > MAX_SESSION_BYTES:
        raise InvalidSession("Session trop volumineuse.")
    return out


def should_store(existing_updated_ms: Optional[int], existing_deleted: bool, incoming_updated_ms: int) -> bool:
    """La session reçue remplace-t-elle celle du serveur ?

    - rien en base : oui ;
    - supprimée sur un autre appareil : non (elle ne doit pas revenir) ;
    - sinon : seulement si elle est au moins aussi récente.
    """
    if existing_updated_ms is None:
        return True
    if existing_deleted:
        return False
    return incoming_updated_ms >= existing_updated_ms


def ids_beyond_limit(rows: list[tuple[str, int]], limit: int = MAX_SESSIONS) -> list[str]:
    """Sessions (id, updated_ms) en trop : on garde les ``limit`` plus récentes."""
    ordered = sorted(rows, key=lambda r: r[1], reverse=True)
    return [sid for sid, _ in ordered[limit:]]
