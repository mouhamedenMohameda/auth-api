"""Convertit les soldes MRU restants en crédits Débloque-moi (opération unique).

Chaque solde MRU positif devient ``ceil(solde / prix d'un crédit du plus petit pack)``
crédits (arrondi en faveur de l'élève), puis le solde MRU passe à 0. Chaque
conversion est tracée dans ``dm_credit_transactions`` (kind="conversion") et
dans ``wallet_transactions`` (débit app_id="dm-conversion").

⚠️ Le portefeuille MRU est partagé avec les autres apps (LectureAI…). Lancer
d'abord en simulation et vérifier la liste : un utilisateur qui se sert de son
solde MRU ailleurs le perdrait. ``--only-ids`` permet de limiter la conversion.

Usage (sur le serveur, après une sauvegarde : ``bash scripts/backup.sh``) :
    .venv/bin/python scripts/convert_mru_to_dm_credits.py            # simulation
    .venv/bin/python scripts/convert_mru_to_dm_credits.py --apply    # conversion réelle
    .venv/bin/python scripts/convert_mru_to_dm_credits.py --apply --only-ids 12,57
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env", override=False)  # une variable passée en ligne de commande prime

from sqlalchemy import select  # noqa: E402

import dm_credits  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from models import User, WalletTransaction  # noqa: E402
from pricing import wallet_units_to_mru_display  # noqa: E402
from schema_migrate import (  # noqa: E402
    ensure_credit_schema,
    ensure_dm_credits_schema,
    ensure_free_hints_schema,
    ensure_profile_schema,
    ensure_referrals_schema,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="Effectue la conversion (sinon : simulation).")
    ap.add_argument("--only-ids", default="", help="IDs utilisateurs séparés par des virgules.")
    args = ap.parse_args()

    only = {int(x) for x in args.only_ids.split(",") if x.strip()}
    # Mêmes migrations qu'au démarrage du serveur (main.lifespan), dans le même ordre.
    Base.metadata.create_all(bind=engine)
    ensure_credit_schema(engine)
    ensure_referrals_schema(engine)
    ensure_free_hints_schema(engine)
    ensure_profile_schema(engine)
    ensure_dm_credits_schema(engine)

    price = dm_credits.base_unit_price_mru()
    print(f"Prix d'un crédit (plus petit pack) : {price:g} MRU — {'CONVERSION' if args.apply else 'SIMULATION'}")
    db = SessionLocal()
    total_users = total_credits = 0
    try:
        users = db.execute(select(User).where(User.credit_balance > 0).order_by(User.id)).scalars().all()
        for u in users:
            if only and u.id not in only:
                continue
            mru = wallet_units_to_mru_display(int(u.credit_balance))
            credits = dm_credits.mru_to_credits_favorable(mru)
            if credits <= 0:
                continue
            print(f"  #{u.id:<5} {u.email:<40} {mru:>10.2f} MRU → +{credits} crédits (solde actuel {u.dm_credits})")
            total_users += 1
            total_credits += credits
            if not args.apply:
                continue
            units = int(u.credit_balance)
            u.credit_balance = 0
            db.add(u)
            db.add(
                WalletTransaction(
                    user_id=u.id, app_id="dm-conversion", direction="debit",
                    amount_units=units, balance_after=0,
                    note=f"Conversion en {credits} crédits Débloque-moi",
                )
            )
            dm_credits.grant(
                db, u.id, credits, "conversion",
                note=f"Conversion de {mru:.2f} MRU", commit=False,
            )
            db.commit()
        print(f"{total_users} utilisateur(s), {total_credits} crédits {'accordés' if args.apply else 'à accorder'}.")
        if not args.apply and total_users:
            print("Relance avec --apply pour effectuer la conversion.")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
