"""Surveillance de BacUp : prévient l'admin quand un service tombe, puis quand il revient.

Lancé chaque minute par ``deploy/bacup-surveillance.timer``, dans un processus à
part : l'alerte part même si auth-api est arrêté. Un contrôle ne coûte rien,
l'état de l'IA vient des vraies demandes des élèves (``/api/sante`` du site).

    .venv/bin/python surveillance.py            # un contrôle
    .venv/bin/python surveillance.py --test     # notification d'essai

Limite : si le serveur entier est éteint, ce programme l'est aussi. Ce cas est
couvert depuis GitHub (dépôt debloquemoi, ``.github/workflows/surveillance.yml``).
"""

from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

if __name__ == "__main__":  # avant ``database``, qui lit DATABASE_URL à l'import
    load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import Base, SessionLocal, engine
from models import ServiceCheck, ServiceIncident
from push import notify_admin

# Trois contrôles ratés d'affilée : un redémarrage ou un déploiement n'alerte pas.
FAILURES_BEFORE_ALERT = 3
KEEP_INCIDENTS_DAYS = 90

LABELS = {
    "site": "Le site",
    "comptes": "Le serveur de comptes",
    "ia": "L'IA",
    "annales": "Le service des annales",
}
CONSEQUENCES = {
    "site": "Les élèves ne peuvent pas ouvrir BacUp.",
    "comptes": "Les élèves ne peuvent ni se connecter ni utiliser leurs crédits.",
    "ia": "Les corrections ne marchent pas. Les crédits sont rendus aux élèves.",
    "annales": "Les annales et la recherche peuvent ne plus répondre.",
}


def urls() -> dict[str, str]:
    return {
        "site": os.getenv("WATCH_SITE_URL", "https://bac.radar-mr.com/api/sante"),
        "comptes": os.getenv("WATCH_AUTH_URL", "https://api.radar-mr.com/health"),
        "annales": os.getenv("WATCH_RAG_URL", "http://127.0.0.1:8001/health"),
    }


def _get(url: str) -> tuple[Optional[str], dict]:
    """(problème ou None, réponse JSON)."""
    try:
        r = httpx.get(url, timeout=10.0, headers={"Cache-Control": "no-cache"})
    except httpx.TimeoutException:
        return "pas de réponse en 10 secondes", {}
    except httpx.HTTPError:
        return "connexion impossible", {}
    if r.status_code != 200:
        return f"erreur HTTP {r.status_code}", {}
    try:
        body = r.json()
    except ValueError:
        return "réponse illisible", {}
    return None, body if isinstance(body, dict) else {}


def check_all() -> dict[str, Optional[str]]:
    """Problème de chaque service (None = il marche). Un service dont l'état est
    inconnu est absent : l'IA quand le site ne répond pas."""
    targets = urls()
    with ThreadPoolExecutor(len(targets)) as pool:
        answers = dict(zip(targets, pool.map(_get, targets.values())))
    found: dict[str, Optional[str]] = {name: problem for name, (problem, _) in answers.items()}
    problem, body = answers["site"]
    ai = body.get("ia")
    if problem is None and isinstance(ai, dict):
        found["ia"] = None if ai.get("ok") else str(ai.get("detail") or "elle ne répond plus")[:200]
    return found


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # SQLite rend l'heure sans fuseau


def _duration(start: datetime, end: datetime) -> str:
    minutes = max(1, round((_aware(end) - _aware(start)).total_seconds() / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d}"


def record(db: Session, found: dict[str, Optional[str]], now: datetime) -> None:
    """Met à jour les compteurs, ouvre ou ferme les pannes."""
    for name, problem in found.items():
        check = db.get(ServiceCheck, name)
        if check is None:
            check = ServiceCheck(name=name, failures=0)
            db.add(check)
        check.checked_at = now
        current = db.execute(
            select(ServiceIncident).where(ServiceIncident.name == name, ServiceIncident.ended_at.is_(None))
        ).scalars().first()
        if problem is None:
            check.failures = 0
            check.first_failure_at = None
            if current:
                current.ended_at = now
            continue
        if check.failures == 0:
            check.first_failure_at = now
        check.failures += 1
        if check.failures >= FAILURES_BEFORE_ALERT and current is None:
            db.add(ServiceIncident(name=name, detail=problem, started_at=check.first_failure_at or now))
    old = now - timedelta(days=KEEP_INCIDENTS_DAYS)
    for incident in db.execute(select(ServiceIncident).where(ServiceIncident.ended_at < old)).scalars():
        db.delete(incident)
    db.commit()


def notify(db: Session) -> None:
    """Envoie ce qui ne l'a pas encore été : une alerte par panne, une au retour."""
    waiting = db.execute(
        select(ServiceIncident)
        .where(
            ServiceIncident.start_notified.is_(False)
            | (ServiceIncident.ended_at.is_not(None) & ServiceIncident.end_notified.is_(False))
        )
        .order_by(ServiceIncident.id)
    ).scalars().all()
    for incident in waiting:
        label = LABELS.get(incident.name, incident.name)
        if incident.ended_at is None:
            text = f"{CONSEQUENCES.get(incident.name, '')} Cause : {incident.detail}.".strip()
            if notify_admin(db, f"🔴 {label} ne répond plus", text):
                incident.start_notified = True
        else:
            lasted = _duration(incident.started_at, incident.ended_at)
            if notify_admin(db, f"🟢 {label} remarche", f"La panne a duré {lasted}."):
                incident.start_notified = incident.end_notified = True
        db.commit()


def main() -> int:
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        if "--test" in sys.argv[1:]:
            ok = notify_admin(db, "🔔 Essai BacUp", "Les alertes arrivent bien sur ce téléphone.")
            print("envoyé (ou aucun téléphone inscrit)" if ok else "échec")
            return 0 if ok else 1
        found = check_all()
        record(db, found, datetime.now(timezone.utc))
        notify(db)
    print(" · ".join(f"{name}: {problem or 'ok'}" for name, problem in found.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
