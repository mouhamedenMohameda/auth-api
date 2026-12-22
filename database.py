from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

_data_dir = Path(__file__).resolve().parent / "data"
_default_sqlite = _data_dir / "lecturai.db"
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{_default_sqlite}")

_is_sqlite = DATABASE_URL.startswith("sqlite")

# Une requête garde sa connexion du contrôle du jeton jusqu'à la réponse. Avec une
# réserve de connexions trop petite (15 par défaut), un pic bloquait tout le
# serveur 30 secondes : les 40 fils attendaient une connexion, et celles déjà
# prises attendaient un fil pour finir. Ouvrir un fichier SQLite ne coûte
# presque rien : une connexion par requête, sans réserve ni attente.
if _is_sqlite:
    engine = create_engine(
        DATABASE_URL,
        poolclass=NullPool,
        # Secondes d'attente si une autre requête est en train d'écrire.
        connect_args={"check_same_thread": False, "timeout": 15},
    )
else:
    engine = create_engine(DATABASE_URL, pool_size=20, max_overflow=60)


def _sqlite_pragmas(dbapi_connection, _record) -> None:
    """WAL : lire le solde ou l'historique n'attend plus la fin d'une écriture."""
    cur = dbapi_connection.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
    finally:
        cur.close()


if _is_sqlite:
    event.listen(engine, "connect", _sqlite_pragmas)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
