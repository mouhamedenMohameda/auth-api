"""Historique « Mes exercices », lié au compte et partagé entre le site et l'appli.

Avant, chaque appareil gardait sa propre liste (localStorage sur le site,
AsyncStorage dans l'appli) : un même compte ne voyait pas sur le PC les
exercices faits sur le téléphone. Les clients gardent désormais une copie
locale (affichage immédiat, hors ligne) et la synchronisent ici.

- ``GET    /api/history/sessions``          : les sessions du compte, plus récentes d'abord
  (avec un ETag : 304 sans corps si l'appareil a déjà cette liste)
- ``PUT    /api/history/sessions/{id}``     : crée ou met à jour une session
- ``DELETE /api/history/sessions/{id}``     : supprime une session (sur tous les appareils)
- ``POST   /api/history/sessions/import``   : envoie d'un coup l'historique local
  d'un appareil (première connexion après la mise à jour) et renvoie la liste fusionnée
"""

from __future__ import annotations

import gzip
import hashlib
import json
import time
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from database import get_db
from deps import require_user
from history_logic import (
    MAX_IMPORT,
    MAX_SESSIONS,
    InvalidSession,
    ids_beyond_limit,
    normalize_session,
    should_store,
    valid_session_id,
)
from models import HistorySession, User

router = APIRouter(tags=["history"])


def _now_ms() -> int:
    return int(time.time() * 1000)


def _user_or_403(user: Optional[User]) -> User:
    if user is None:
        raise HTTPException(status_code=403, detail="Authentification désactivée.")
    return user


def _row(db: Session, user_id: int, session_id: str) -> Optional[HistorySession]:
    return db.scalars(
        select(HistorySession).where(
            HistorySession.user_id == user_id, HistorySession.session_id == session_id
        )
    ).first()


def _store(db: Session, user_id: int, session: dict[str, Any]) -> bool:
    """Enregistre la session si elle est plus récente que celle du serveur."""
    sid = session["id"]
    row = _row(db, user_id, sid)
    if not should_store(
        row.updated_at_ms if row else None, bool(row.deleted) if row else False, session["updatedAt"]
    ):
        return False
    data = json.dumps(session, ensure_ascii=False)
    if row is None:
        db.add(
            HistorySession(
                user_id=user_id,
                session_id=sid,
                data=data,
                created_at_ms=session["createdAt"],
                updated_at_ms=session["updatedAt"],
                deleted=False,
            )
        )
    else:
        row.data = data
        row.updated_at_ms = session["updatedAt"]
        row.created_at_ms = min(row.created_at_ms or session["createdAt"], session["createdAt"])
    db.flush()
    return True


def _tombstone(row: HistorySession) -> None:
    row.deleted = True
    row.data = None


def _prune(db: Session, user_id: int) -> None:
    """Passe en pierre tombale les sessions au-delà du plafond.

    Appelé à chaque enregistrement : on lit seulement l'identifiant et la date
    de chaque session, pas leur JSON (jusqu'à 50 corrections complètes)."""
    rows = db.execute(
        select(HistorySession.session_id, HistorySession.updated_at_ms).where(
            HistorySession.user_id == user_id, HistorySession.deleted.is_(False)
        )
    ).all()
    extra = ids_beyond_limit([(sid, upd) for sid, upd in rows])
    if extra:
        db.execute(
            update(HistorySession)
            .where(HistorySession.user_id == user_id, HistorySession.session_id.in_(extra))
            .values(deleted=True, data=None)
        )


def _raw_list(db: Session, user_id: int) -> list[str]:
    """Le JSON enregistré de chaque session, plus récentes d'abord."""
    rows = db.scalars(
        select(HistorySession.data)
        .where(HistorySession.user_id == user_id, HistorySession.deleted.is_(False))
        # session_id : ordre stable à date égale, sinon l'ETag changerait sans raison.
        .order_by(HistorySession.updated_at_ms.desc(), HistorySession.session_id)
        .limit(MAX_SESSIONS)
    ).all()
    return [r or "" for r in rows]


def _parse(raw: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for data in raw:
        try:
            s = json.loads(data)
        except ValueError:
            continue
        if isinstance(s, dict):
            out.append(s)
    return out


def _list(db: Session, user_id: int) -> list[dict[str, Any]]:
    return _parse(_raw_list(db, user_id))


def _etag(user_id: int, raw: list[str]) -> str:
    h = hashlib.sha256(str(user_id).encode())
    for data in raw:
        h.update(b"\0")
        h.update(data.encode())
    # « W/ » : même contenu, compressé ou non.
    return f'W/"{h.hexdigest()[:32]}"'


def _same_etag(if_none_match: Optional[str], etag: str) -> bool:
    tags = [t.strip() for t in (if_none_match or "").split(",")]
    return any(t == "*" or t.removeprefix("W/") == etag.removeprefix("W/") for t in tags)


@router.get("/history/sessions")
def list_sessions(
    request: Request,
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    u = _user_or_403(user)
    raw = _raw_list(db, u.id)
    etag = _etag(u.id, raw)
    headers = {
        "ETag": etag,
        "Cache-Control": "private, no-cache",
        "Vary": "Accept-Encoding, Authorization",
    }
    if _same_etag(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    body = json.dumps({"sessions": _parse(raw)}, ensure_ascii=False, separators=(",", ":")).encode()
    if len(body) >= 1000 and "gzip" in (request.headers.get("accept-encoding") or "").lower():
        body = gzip.compress(body, compresslevel=6)
        headers["Content-Encoding"] = "gzip"
    return Response(body, media_type="application/json", headers=headers)


@router.put("/history/sessions/{session_id}")
def put_session(
    session_id: str,
    body: Any = Body(...),
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    u = _user_or_403(user)
    try:
        session = normalize_session(body, _now_ms())
    except InvalidSession as e:
        raise HTTPException(status_code=422, detail=str(e))
    if session["id"] != session_id:
        raise HTTPException(status_code=422, detail="L'identifiant ne correspond pas.")
    applied = _store(db, u.id, session)
    if applied:
        _prune(db, u.id)
    db.commit()
    return {"ok": True, "applied": applied}


@router.delete("/history/sessions/{session_id}")
def delete_session(
    session_id: str,
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    u = _user_or_403(user)
    if not valid_session_id(session_id):
        raise HTTPException(status_code=422, detail="Identifiant de session invalide.")
    row = _row(db, u.id, session_id)
    if row is None:
        # Pierre tombale : la session ne reviendra pas d'un appareil resté hors ligne.
        row = HistorySession(user_id=u.id, session_id=session_id, created_at_ms=0, updated_at_ms=_now_ms())
        db.add(row)
    _tombstone(row)
    db.commit()
    return {"ok": True}


@router.post("/history/sessions/import")
def import_sessions(
    body: Any = Body(...),
    user: Optional[User] = Depends(require_user),
    db: Session = Depends(get_db),
):
    """Fusionne l'historique local d'un appareil avec celui du compte.

    Les sessions invalides sont ignorées (un vieil historique abîmé ne doit pas
    bloquer les autres). Renvoie la liste fusionnée.
    """
    u = _user_or_403(user)
    raw = body.get("sessions") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        raise HTTPException(status_code=422, detail="Liste de sessions attendue.")
    now = _now_ms()
    imported = 0
    skipped = 0
    for item in raw[:MAX_IMPORT]:
        try:
            session = normalize_session(item, now)
        except InvalidSession:
            skipped += 1
            continue
        if _store(db, u.id, session):
            imported += 1
    _prune(db, u.id)
    db.commit()
    return {"imported": imported, "skipped": skipped, "sessions": _list(db, u.id)}
