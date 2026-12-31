"""Test d'intégration : démarre uvicorn en background, exerce TOUS les
endpoints touchés ou ajoutés, et vérifie les codes HTTP + payloads.

Usage :  .venv/bin/python test_integration.py

Quitte avec exit code 0 si tout passe, 1 sinon. Affiche un rapport coloré.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import httpx

# ─── Setup ───────────────────────────────────────────────────────────────────
HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"

JWT_SECRET = secrets.token_urlsafe(48)
S2S_KEY = secrets.token_urlsafe(32)
ADMIN_EMAIL = "admin.test@radar-mr.com"

env = {
    **os.environ,
    "JWT_SECRET": JWT_SECRET,
    "S2S_API_KEYS": f"debloquemoi:{S2S_KEY}",
    "ADMIN_EMAIL": ADMIN_EMAIL,
    "DATABASE_URL": f"sqlite:///{DATA}/test_integration.db",
    "CORS_ALLOWED_ORIGINS": "http://localhost:3000",
    "AUTH_REQUIRED": "true",
    # Verrou des sessions BacUp allumé pour les tests (les jetons sans session restent acceptés).
    "SESSION_UNIQUE": "on",
    "PATH": os.environ["PATH"],
}

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
RESET = "\033[0m"
BOLD = "\033[1m"

results: list[tuple[str, bool, str]] = []


def log_test(name: str, ok: bool, detail: str = "") -> None:
    badge = f"{GREEN}✓ PASS{RESET}" if ok else f"{RED}✗ FAIL{RESET}"
    print(f"  {badge}  {name}" + (f"  {YELLOW}{detail}{RESET}" if detail else ""))
    results.append((name, ok, detail))


def section(title: str) -> None:
    print(f"\n{BOLD}━━━ {title} ━━━{RESET}")


def fatal(msg: str) -> None:
    print(f"{RED}FATAL: {msg}{RESET}")
    sys.exit(1)


# ─── Démarrage serveur ──────────────────────────────────────────────────────
def start_server() -> subprocess.Popen:
    # Nettoie l'ancienne DB de test
    db_path = DATA / "test_integration.db"
    db_path.unlink(missing_ok=True)
    topups = DATA / "topups"
    if topups.is_dir():
        shutil.rmtree(topups)

    # .venv local si présent, sinon l'interpréteur courant (CI : pip install sans venv).
    venv_uvicorn = HERE / ".venv" / "bin" / "uvicorn"
    launcher = [str(venv_uvicorn)] if venv_uvicorn.exists() else [sys.executable, "-m", "uvicorn"]
    proc = subprocess.Popen(
        [*launcher, "main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        env=env,
        cwd=str(HERE),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    # Attend que le serveur soit prêt
    for _ in range(40):
        try:
            r = httpx.get(f"{BASE}/health", timeout=1.0)
            if r.status_code == 200:
                return proc
        except httpx.RequestError:
            pass
        time.sleep(0.25)
    err = proc.stderr.read().decode() if proc.stderr else ""
    proc.kill()
    fatal(f"Le serveur n'a pas démarré.\n{err[-2000:]}")
    return proc  # unreachable


def stop_server(proc: subprocess.Popen) -> None:
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


# ─── Helpers ─────────────────────────────────────────────────────────────────
def post(path: str, *, json_body=None, headers=None, files=None) -> httpx.Response:
    return httpx.post(f"{BASE}{path}", json=json_body, headers=headers, files=files, timeout=10.0)


def get(path: str, *, headers=None) -> httpx.Response:
    return httpx.get(f"{BASE}{path}", headers=headers, timeout=10.0)


def auth_header(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def s2s_header() -> dict:
    return {"X-Api-Key": S2S_KEY}


def expect(r: httpx.Response, status: int, name: str, contains_key: str | None = None) -> bool:
    if r.status_code != status:
        log_test(name, False, f"HTTP {r.status_code} (attendu {status}) — {r.text[:200]}")
        return False
    if contains_key:
        try:
            j = r.json()
            if contains_key not in j:
                log_test(name, False, f"clé '{contains_key}' manquante — {j}")
                return False
        except Exception:
            log_test(name, False, f"JSON invalide — {r.text[:200]}")
            return False
    log_test(name, True)
    return True


# ─── Promotion admin (set is_admin=1 en DB) ──────────────────────────────────
def promote_admin(email: str) -> None:
    """Bypass : on met is_admin=1 directement via le module DB de l'app."""
    sys.path.insert(0, str(HERE))
    # Charge l'env DB
    os.environ["DATABASE_URL"] = env["DATABASE_URL"]
    from database import SessionLocal  # type: ignore
    from models import User  # type: ignore

    with SessionLocal() as db:
        u = db.query(User).filter(User.email == email).first()
        if u:
            u.is_admin = True
            db.commit()


# ─── Tests ──────────────────────────────────────────────────────────────────
def test_health():
    section("Health & routes publiques")
    r = get("/health")
    expect(r, 200, "GET /health → 200", "status")


def test_register_login_me(state: dict) -> None:
    section("Auth : register / login / me")

    # Register user A (admin futur)
    r = post(
        "/api/auth/register",
        json_body={
            "email": ADMIN_EMAIL,
            "password": "motdepasseTest123",
            "nni": "1234567890",
            "whatsapp": "+22245123456",
        },
    )
    if expect(r, 200, "POST /api/auth/register (user A)", "access_token"):
        state["tokenA"] = r.json()["access_token"]

    # Register user B (avec referral code de A → on l'aura plus tard)
    r = post(
        "/api/auth/register",
        json_body={
            "email": "userB@radar-mr.com",
            "password": "motdepasseTest123",
            "nni": "9876543210",
            "whatsapp": "+22245987654",
        },
    )
    if expect(r, 200, "POST /api/auth/register (user B)", "access_token"):
        state["tokenB"] = r.json()["access_token"]

    # Email déjà pris (l'API renvoie 400 avec un message clair)
    r = post(
        "/api/auth/register",
        json_body={
            "email": ADMIN_EMAIL,
            "password": "motdepasseTest123",
            "nni": "5555555555",
            "whatsapp": "+22245555555",
        },
    )
    expect(r, 400, "POST /api/auth/register (email dupliqué) → 400")

    # Login user A
    r = post(
        "/api/auth/login",
        json_body={"email": ADMIN_EMAIL, "password": "motdepasseTest123"},
    )
    expect(r, 200, "POST /api/auth/login (user A) → 200", "access_token")

    # Login mauvais mot de passe
    r = post(
        "/api/auth/login",
        json_body={"email": ADMIN_EMAIL, "password": "MAUVAIS"},
    )
    expect(r, 401, "POST /api/auth/login (mauvais MDP) → 401")

    # GET /me — réponse imbriquée : {authenticated, user: {email, ...}}
    r = get("/api/auth/me", headers=auth_header(state["tokenA"]))
    if r.status_code == 200 and r.json().get("user", {}).get("email"):
        log_test("GET /api/auth/me (JWT valide)", True)
    else:
        log_test("GET /api/auth/me (JWT valide)", False, f"HTTP {r.status_code} — {r.text[:200]}")

    # GET /me sans JWT
    r = get("/api/auth/me")
    expect(r, 401, "GET /api/auth/me (sans JWT) → 401")

    # Série du bac : absente au départ, puis C, valeur invalide refusée
    r = get("/api/auth/me", headers=auth_header(state["tokenA"]))
    log_test("GET /api/auth/me → bac_filiere null au départ",
             r.status_code == 200 and "bac_filiere" in r.json()["user"] and r.json()["user"]["bac_filiere"] is None)
    r = httpx.patch(BASE + "/api/auth/me/profile", json={"bac_filiere": "c"},
                    headers=auth_header(state["tokenA"]), timeout=10)
    log_test("PATCH /api/auth/me/profile (c → C)", r.status_code == 200 and r.json().get("bac_filiere") == "C",
             f"HTTP {r.status_code} — {r.text[:200]}")
    r = get("/api/auth/me", headers=auth_header(state["tokenA"]))
    log_test("GET /api/auth/me → bac_filiere = C", r.status_code == 200 and r.json()["user"]["bac_filiere"] == "C")
    r = httpx.patch(BASE + "/api/auth/me/profile", json={"bac_filiere": "A"},
                    headers=auth_header(state["tokenA"]), timeout=10)
    expect(r, 422, "PATCH /api/auth/me/profile (A) → 422")
    r = httpx.patch(BASE + "/api/auth/me/profile", json={"bac_filiere": "D"}, timeout=10)
    expect(r, 401, "PATCH /api/auth/me/profile (sans JWT) → 401")


def test_credits_me(state: dict) -> None:
    section("Credits : /credits/me")

    r = get("/api/credits/me", headers=auth_header(state["tokenA"]))
    if expect(r, 200, "GET /api/credits/me (user A)", "credit_balance"):
        state["userA_balance_initial"] = r.json()["credit_balance"]

    r = get("/api/credits/me")
    expect(r, 401, "GET /api/credits/me (sans JWT) → 401")

    r = get("/api/credits/pricing-info")
    expect(r, 200, "GET /api/credits/pricing-info", "mru_per_usd")


def test_referrals(state: dict) -> None:
    section("Referrals : /referrals/me")

    r = get("/api/referrals/me", headers=auth_header(state["tokenA"]))
    if expect(r, 200, "GET /api/referrals/me (user A)", "referral_code"):
        state["referral_code_A"] = r.json().get("referral_code")


def test_topup_request(state: dict) -> None:
    section("Top-ups : création + lecture")

    # POST topup avec un faux fichier image
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    files = {"file": ("preuve.png", io.BytesIO(fake_png), "image/png")}
    r = httpx.post(
        f"{BASE}/api/credits/topup-requests",
        files=files,
        headers=auth_header(state["tokenA"]),
        timeout=10.0,
    )
    if expect(r, 200, "POST /api/credits/topup-requests", "id"):
        state["topup_id"] = r.json()["id"]

    # GET mine
    r = get("/api/credits/topup-requests/mine", headers=auth_header(state["tokenA"]))
    expect(r, 200, "GET /api/credits/topup-requests/mine", "requests")


def test_admin_flow(state: dict) -> None:
    section("Admin : promotion + approve topup + grant manuel")

    # Promotion admin (bypass)
    promote_admin(ADMIN_EMAIL)
    log_test("Promotion is_admin=true via DB direct", True)

    # Re-login pour avoir un JWT à jour (au cas où is_admin soit dans le payload)
    r = post(
        "/api/auth/login",
        json_body={"email": ADMIN_EMAIL, "password": "motdepasseTest123"},
    )
    if r.status_code == 200:
        state["tokenA"] = r.json()["access_token"]

    # List topups pending
    r = get("/api/admin/credit-topups?status=pending", headers=auth_header(state["tokenA"]))
    expect(r, 200, "GET /api/admin/credit-topups?status=pending", "requests")

    # Get proof
    if "topup_id" in state:
        r = get(
            f"/api/admin/credit-topups/{state['topup_id']}/proof",
            headers=auth_header(state["tokenA"]),
        )
        ok = r.status_code == 200 and len(r.content) > 0
        log_test("GET /api/admin/credit-topups/{id}/proof", ok, f"size={len(r.content)}")

        # Approve topup — l'API attend "mru_credit" (en MRU) ou "supplier_cost_usd" ou "credit_amount"
        r = post(
            f"/api/admin/credit-topups/{state['topup_id']}/approve",
            json_body={"mru_credit": 100, "admin_note": "Test"},
            headers=auth_header(state["tokenA"]),
        )
        expect(r, 200, "POST /api/admin/credit-topups/{id}/approve")

    # User B id ?
    r = get(
        "/api/admin/users/search?q=userB@radar-mr.com",
        headers=auth_header(state["tokenA"]),
    )
    if expect(r, 200, "GET /api/admin/users/search", "users"):
        users = r.json().get("users", [])
        if users:
            state["userB_id"] = users[0]["id"]

    # Grant wallet à user B — l'API attend "mru_credit" (ou supplier_cost_usd ou credit_amount)
    if "userB_id" in state:
        r = post(
            f"/api/admin/users/{state['userB_id']}/grant-wallet",
            json_body={"mru_credit": 50, "admin_note": "Bonus test"},
            headers=auth_header(state["tokenA"]),
        )
        expect(r, 200, "POST /api/admin/users/{id}/grant-wallet")


def test_s2s(state: dict) -> None:
    section("S2S : /s2s/wallet/{me,debit,credit}")

    # /me sans clé
    r = get("/s2s/wallet/me?user_id=1")
    expect(r, 401, "GET /s2s/wallet/me sans X-Api-Key → 401")

    # /me avec mauvaise clé
    r = get("/s2s/wallet/me?user_id=1", headers={"X-Api-Key": "wrongkey16chars!"})
    expect(r, 403, "GET /s2s/wallet/me avec mauvaise clé → 403")

    # /me avec bonne clé, user inexistant
    r = get("/s2s/wallet/me?user_id=99999", headers=s2s_header())
    expect(r, 404, "GET /s2s/wallet/me user inexistant → 404")

    # /me avec bonne clé, user A (id=1)
    r = get("/s2s/wallet/me?user_id=1", headers=s2s_header())
    if expect(r, 200, "GET /s2s/wallet/me user existant", "balance_units"):
        state["userA_balance_s2s"] = r.json()["balance_units"]

    # Débit 1000 unités
    r = post(
        "/s2s/wallet/debit",
        json_body={
            "user_id": 1,
            "amount_units": 1000,
            "external_ref": "test-1",
            "note": "Test debit",
        },
        headers=s2s_header(),
    )
    if expect(r, 200, "POST /s2s/wallet/debit", "balance_units"):
        new_balance = r.json()["balance_units"]
        expected = state["userA_balance_s2s"] - 1000
        ok = new_balance == expected
        log_test(
            f"Débit cohérent ({state['userA_balance_s2s']} − 1000 = {new_balance})",
            ok,
            "" if ok else f"attendu {expected}",
        )

    # Crédit 500
    r = post(
        "/s2s/wallet/credit",
        json_body={"user_id": 1, "amount_units": 500, "note": "Test credit"},
        headers=s2s_header(),
    )
    expect(r, 200, "POST /s2s/wallet/credit", "balance_units")

    # Débit montant invalide
    r = post(
        "/s2s/wallet/debit",
        json_body={"user_id": 1, "amount_units": -10},
        headers=s2s_header(),
    )
    expect(r, 422, "POST /s2s/wallet/debit amount<=0 → 422")


def test_dm_credits(state: dict) -> None:
    section("Crédits Débloque-moi : bienvenue, consommation, remboursement, packs, admin, parrainage")
    tokB = state.get("tokenB")
    uid = state.get("userB_id")
    if not tokB or not uid:
        log_test("Pré-requis user B", False, "tokenB / userB_id manquant")
        return

    r = get("/api/auth/me", headers=auth_header(tokB))
    creds = r.json().get("user", {}).get("dm_credits") if r.status_code == 200 else None
    log_test("Inscription libre → aucun crédit offert", creds == 0, f"dm_credits={creds}")
    r = post(f"/api/admin/users/{uid}/grant-dm-credits", json_body={"credits": 10}, headers=auth_header(state["tokenA"]))
    log_test("Admin ajoute 10 crédits", r.status_code == 200 and r.json().get("dm_credits") == 10, r.text[:120])

    r = get("/api/credits/me", headers=auth_header(tokB))
    packs = r.json().get("dm_packs", []) if r.status_code == 200 else []
    log_test(
        "GET /api/credits/me expose les packs 10/30/100",
        [p["credits"] for p in packs] == [10, 30, 100] and [p["price_mru"] for p in packs] == [10, 27, 80],
        str(packs),
    )

    r = post("/s2s/dm-credits/consume", json_body={"user_id": uid, "note": "hint L4"}, headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test("Consommation 1 crédit → 9", j.get("consumed") is True and j.get("credits") == 9, str(j))
    tx = j.get("transaction_id")

    r = post("/s2s/dm-credits/refund", json_body={"user_id": uid, "transaction_id": tx}, headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test("Remboursement → 10", j.get("refunded") is True and j.get("credits") == 10, str(j))
    r = post("/s2s/dm-credits/refund", json_body={"user_id": uid, "transaction_id": tx}, headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test("Double remboursement refusé", j.get("refunded") is False and j.get("credits") == 10, str(j))

    r = post("/s2s/dm-credits/consume", json_body={"user_id": uid, "amount": 10}, headers=s2s_header())
    r = post("/s2s/dm-credits/consume", json_body={"user_id": uid}, headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test("Solde à 0 → consommation refusée", j.get("consumed") is False and j.get("credits") == 0, str(j))

    r = post("/s2s/dm-credits/consume", json_body={"user_id": uid}, headers={})
    log_test("Consommation sans clé S2S → 401", r.status_code == 401, f"status={r.status_code}")

    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    r = httpx.post(
        f"{BASE}/api/credits/topup-requests",
        files={"file": ("preuve.png", io.BytesIO(fake_png), "image/png")},
        data={"pack_credits": "7"},
        headers=auth_header(tokB), timeout=10.0,
    )
    log_test("Recharge avec un pack inconnu → 400", r.status_code == 400, f"status={r.status_code}")
    r = httpx.post(
        f"{BASE}/api/credits/topup-requests",
        files={"file": ("preuve.png", io.BytesIO(fake_png), "image/png")},
        data={"pack_credits": "30"},
        headers=auth_header(tokB), timeout=10.0,
    )
    topup_id = r.json().get("id") if r.status_code == 200 else None
    log_test("Recharge pack 30 enregistrée", topup_id is not None, f"status={r.status_code}")

    r = get("/api/admin/credit-topups?status=pending", headers=auth_header(state["tokenA"]))
    row = next((x for x in r.json().get("requests", []) if x["id"] == topup_id), {}) if r.status_code == 200 else {}
    log_test(
        "Admin voit le pack demandé (30 crédits, 27 MRU)",
        row.get("requested_pack_credits") == 30 and row.get("requested_pack_price_mru") == 27,
        str({k: row.get(k) for k in ("requested_pack_credits", "requested_pack_price_mru")}),
    )
    r = post(
        f"/api/admin/credit-topups/{topup_id}/approve",
        json_body={"dm_credits": 30, "admin_note": "Pack 30"},
        headers=auth_header(state["tokenA"]),
    )
    j = r.json() if r.status_code == 200 else {}
    log_test("Validation admin → +30 crédits", j.get("dm_credits") == 30, str({k: j.get(k) for k in ("dm_credits", "dm_credits_granted")}))

    r = post(f"/api/admin/users/{uid}/grant-dm-credits", json_body={"credits": -5}, headers=auth_header(state["tokenA"]))
    j = r.json() if r.status_code == 200 else {}
    log_test("Retrait manuel -5 → 25", j.get("dm_credits") == 25, str(j))
    r = post(f"/api/admin/users/{uid}/grant-dm-credits", json_body={"credits": -1000}, headers=auth_header(state["tokenA"]))
    log_test("Retrait au-delà du solde → 400", r.status_code == 400, f"status={r.status_code}")
    r = post(f"/api/admin/users/{uid}/grant-dm-credits", json_body={"credits": 5}, headers=auth_header(tokB))
    log_test("Ajustement par un non-admin → 403", r.status_code in (401, 403), f"status={r.status_code}")

    # Parrainage : C s'inscrit avec le code de B
    r = get("/api/referrals/me", headers=auth_header(tokB))
    code = r.json().get("referral_code") if r.status_code == 200 else None
    r = post(
        "/api/auth/register",
        json_body={
            "email": "userC@radar-mr.com", "password": "motdepasseTest123",
            "nni": "5555555555", "whatsapp": "+22245555555", "referral_code": code,
        },
    )
    tokC = r.json().get("access_token") if r.status_code == 200 else None
    r = get("/api/auth/me", headers=auth_header(tokC)) if tokC else None
    c_creds = r.json()["user"]["dm_credits"] if r is not None and r.status_code == 200 else None
    r = get("/api/auth/me", headers=auth_header(tokB))
    b_creds = r.json()["user"]["dm_credits"] if r.status_code == 200 else None
    log_test("Parrainage inscription : filleul 0+3, parrain 25+3", c_creds == 3 and b_creds == 28, f"C={c_creds} B={b_creds}")


def test_admin_created_accounts(state: dict) -> None:
    section("Comptes créés par l'admin : numéro + mot de passe temporaire")
    adm = auth_header(state["tokenA"])
    r = post("/api/admin/users", json_body={"whatsapp": "41234567", "bac_filiere": "d"}, headers=adm)
    j = r.json() if r.status_code == 200 else {}
    log_test("Création élève (numéro national → +222)", j.get("login") == "+22241234567" and len(j.get("temp_password", "")) == 10, r.text[:160])
    log_test("10 crédits de bienvenue", j.get("dm_credits") == 10, str(j.get("dm_credits")))
    temp, uid = j.get("temp_password", ""), j.get("user_id")

    r = post("/api/admin/users", json_body={"whatsapp": "+222 41 23 45 67"}, headers=adm)
    log_test("Même numéro → 409", r.status_code == 409, f"status={r.status_code}")
    r = post("/api/admin/users", json_body={"whatsapp": "41239999"}, headers=auth_header(state["tokenB"]))
    log_test("Création par un non-admin → 403", r.status_code == 403, f"status={r.status_code}")

    r = post("/api/auth/login", json_body={"email": "41 23 45 67", "password": temp})
    tok = r.json().get("access_token") if r.status_code == 200 else None
    log_test("Connexion avec le numéro", tok is not None and r.json()["user"]["must_change_password"] is True, r.text[:160])
    r = post("/api/auth/login", json_body={"email": "41234567", "password": "mauvais-mdp"})
    log_test("Mauvais mot de passe → 401", r.status_code == 401, f"status={r.status_code}")

    me_ = get("/api/auth/me", headers=auth_header(tok)).json()["user"]
    log_test("/me : changement obligatoire + série D", me_["must_change_password"] is True and me_["bac_filiere"] == "D", str(me_)[:160])

    r = post("/api/auth/change-password", json_body={"current_password": "faux", "new_password": "nouveauMdp42"}, headers=auth_header(tok))
    log_test("Changement avec mauvais mdp actuel → 400", r.status_code == 400, f"status={r.status_code}")
    r = post("/api/auth/change-password", json_body={"current_password": temp, "new_password": "nouveauMdp42"}, headers=auth_header(tok))
    log_test("Changement de mot de passe", r.status_code == 200, r.text[:120])
    me_ = get("/api/auth/me", headers=auth_header(tok)).json()["user"]
    log_test("Flag levé après changement", me_["must_change_password"] is False, str(me_.get("must_change_password")))
    r = post("/api/auth/login", json_body={"email": "+22241234567", "password": "nouveauMdp42"})
    log_test("Connexion avec le nouveau mot de passe", r.status_code == 200, f"status={r.status_code}")

    r = post(f"/api/admin/users/{uid}/reset-password", headers=adm)
    j = r.json() if r.status_code == 200 else {}
    log_test("Réinitialisation admin → nouveau mdp temporaire", len(j.get("temp_password", "")) == 10, r.text[:120])
    r = post("/api/auth/login", json_body={"email": "41234567", "password": j.get("temp_password", "")})
    log_test("Connexion avec le mdp réinitialisé (à changer)", r.status_code == 200 and r.json()["user"]["must_change_password"] is True, r.text[:120])

    r = get("/api/admin/users?q=4123", headers=adm)
    log_test("Recherche admin par numéro", r.status_code == 200 and any(u["id"] == uid for u in r.json().get("users", [])), r.text[:120])


def test_phone_formats(state: dict) -> None:
    section("Numéro WhatsApp : +222, 00222, chiffres arabes…")
    adm = auth_header(state["tokenA"])
    r = post("/api/admin/users", json_body={"whatsapp": "+222 43 21 87 65"}, headers=adm)
    j = r.json() if r.status_code == 200 else {}
    log_test("Création avec +222 → forme enregistrée +222XXXXXXXX", j.get("login") == "+22243218765", r.text[:160])
    temp = j.get("temp_password", "")
    for ident in ["43218765", "+22243218765", "+222 43 21 87 65", "00222 43 21 87 65", "222-43-21-87-65", "+222 0 43218765", "٤٣٢١٨٧٦٥"]:
        r = post("/api/auth/login", json_body={"email": ident, "password": temp})
        log_test(f"Connexion avec « {ident} »", r.status_code == 200, f"status={r.status_code} {r.text[:100]}")
    for dup in ["0022243218765", "٤٣٢١٨٧٦٥", "222 43 21 87 65"]:
        r = post("/api/admin/users", json_body={"whatsapp": dup}, headers=adm)
        log_test(f"Doublon « {dup} » → 409", r.status_code == 409, f"status={r.status_code}")

    r = post("/api/admin/users", json_body={"whatsapp": "22234567"}, headers=adm)
    j = r.json() if r.status_code == 200 else {}
    log_test("Numéro local qui commence par 222 accepté", j.get("login") == "+22222234567", r.text[:160])
    r = post("/api/auth/login", json_body={"email": "+222 22 23 45 67", "password": j.get("temp_password", "")})
    log_test("Connexion avec +222 devant ce numéro", r.status_code == 200, f"status={r.status_code}")

    r = get("/api/admin/users?q=%2B222%2043%2021", headers=adm)
    log_test("Recherche admin « +222 43 21 »", r.status_code == 200 and any(u.get("whatsapp_phone") == "+22243218765" for u in r.json().get("users", [])), r.text[:120])

    # Compte enregistré avant ce changement sous l'ancienne forme « +0022245671234 » :
    # aucun numéro n'est réécrit en base, et l'élève se connecte toujours.
    sys.path.insert(0, str(HERE))
    os.environ["DATABASE_URL"] = env["DATABASE_URL"]
    from database import SessionLocal  # type: ignore
    from models import User  # type: ignore
    from security import hash_password  # type: ignore

    with SessionLocal() as db:
        db.add(User(email="ancien.format@wa.radar-mr.com", password_hash=hash_password("ancienMdp123"),
                    nni="WA0022245671234", whatsapp_phone="+0022245671234"))
        db.commit()
    r = post("/api/auth/login", json_body={"email": "0022245671234", "password": "ancienMdp123"})
    log_test("Ancien compte « +00222… » : connexion inchangée", r.status_code == 200, f"status={r.status_code} {r.text[:100]}")
    with SessionLocal() as db:
        stored = db.query(User).filter(User.email == "ancien.format@wa.radar-mr.com").one().whatsapp_phone
    log_test("Numéro en base non modifié", stored == "+0022245671234", stored)

def put(path: str, *, json_body=None, headers=None) -> httpx.Response:
    return httpx.put(f"{BASE}{path}", json=json_body, headers=headers, timeout=10.0)


def delete(path: str, *, headers=None) -> httpx.Response:
    return httpx.delete(f"{BASE}{path}", headers=headers, timeout=10.0)


def _hist(sid: str, updated: int, exercise: str = "Ex") -> dict:
    return {
        "id": sid,
        "createdAt": 1_000,
        "updatedAt": updated,
        "mode": "correct",
        "subjectId": "math",
        "chapterId": "autre",
        "exercise": exercise,
        "focusQuestion": "",
        "treatAll": True,
        "groups": [{"focusKey": "__all__", "focusLabel": "Cet exercice", "hints": [{"level": 4, "text": "x = 2"}]}],
    }


def test_history(state: dict) -> None:
    section("Historique des exercices partagé entre appareils")
    a = auth_header(state["tokenA"])
    b = auth_header(state["tokenB"])

    r = get("/api/history/sessions")
    log_test("Historique sans connexion → 401", r.status_code == 401, r.text[:120])

    r = get("/api/history/sessions", headers=a)
    log_test("Historique vide au départ", r.status_code == 200 and r.json() == {"sessions": []}, r.text[:120])

    # « Téléphone » : enregistre une session.
    r = put("/api/history/sessions/s1", json_body=_hist("s1", 2_000, "Énoncé téléphone"), headers=a)
    log_test("PUT session (téléphone)", r.status_code == 200 and r.json()["applied"] is True, r.text[:120])

    # « PC » : la voit.
    r = get("/api/history/sessions", headers=a)
    ok = r.status_code == 200 and [s["id"] for s in r.json()["sessions"]] == ["s1"]
    log_test("Le PC voit la session du téléphone", ok and r.json()["sessions"][0]["exercise"] == "Énoncé téléphone", r.text[:160])

    # Liste inchangée : 304 sans corps. Changée : liste complète, compressée.
    etag = r.headers.get("etag", "")
    r = get("/api/history/sessions", headers={**a, "If-None-Match": etag})
    log_test("Historique inchangé → 304 sans corps", bool(etag) and r.status_code == 304 and not r.content, f"HTTP {r.status_code}")
    r = get("/api/history/sessions", headers={**b, "If-None-Match": etag})
    log_test("L'ETag d'un compte ne vaut pas pour un autre", r.status_code == 200 and r.json()["sessions"] == [], r.text[:120])
    # Même date, autre contenu : la liste a changé quand même.
    put("/api/history/sessions/s1", json_body=_hist("s1", 2_000, "Énoncé téléphone " * 100), headers=a)
    r = get("/api/history/sessions", headers={**a, "If-None-Match": etag})
    log_test(
        "Historique changé → liste complète compressée",
        r.status_code == 200 and r.headers.get("content-encoding") == "gzip" and r.json()["sessions"][0]["id"] == "s1",
        f"HTTP {r.status_code} {dict(r.headers)}",
    )

    # Un autre compte ne la voit pas.
    r = get("/api/history/sessions", headers=b)
    log_test("Un autre compte ne voit pas l'historique", r.status_code == 200 and r.json()["sessions"] == [], r.text[:120])

    # Version plus ancienne refusée, plus récente acceptée.
    r = put("/api/history/sessions/s1", json_body=_hist("s1", 1_500, "vieux"), headers=a)
    log_test("Version plus ancienne ignorée", r.status_code == 200 and r.json()["applied"] is False, r.text[:120])
    r = put("/api/history/sessions/s1", json_body=_hist("s1", 3_000, "modifié sur le PC"), headers=a)
    log_test("Version plus récente enregistrée", r.status_code == 200 and r.json()["applied"] is True, r.text[:120])

    # Identifiant incohérent / session invalide.
    r = put("/api/history/sessions/autre", json_body=_hist("s1", 4_000), headers=a)
    log_test("Identifiant incohérent → 422", r.status_code == 422, r.text[:120])
    r = put("/api/history/sessions/s9", json_body={"id": "s9"}, headers=a)
    log_test("Session sans énoncé → 422", r.status_code == 422, r.text[:120])
    big = _hist("s8", 5_000, "x" * (300 * 1024))
    r = put("/api/history/sessions/s8", json_body=big, headers=a)
    log_test("Session trop grosse → 422", r.status_code == 422, r.text[:120])

    # Import de l'historique local d'un appareil (migration).
    r = post(
        "/api/history/sessions/import",
        json_body={"sessions": [_hist("s1", 2_500, "copie locale ancienne"), _hist("s2", 2_200, "PC local"), {"bad": 1}]},
        headers=a,
    )
    ok = r.status_code == 200
    j = r.json() if ok else {}
    log_test(
        "Import local fusionné (plus récent gardé, invalide ignoré)",
        ok
        and j.get("imported") == 1
        and j.get("skipped") == 1
        and [s["id"] for s in j["sessions"]] == ["s1", "s2"]
        and j["sessions"][0]["exercise"] == "modifié sur le PC",
        r.text[:200],
    )

    # Suppression : partout, et pas de retour par un appareil resté hors ligne.
    r = delete("/api/history/sessions/s2", headers=a)
    log_test("DELETE session", r.status_code == 200, r.text[:120])
    r = put("/api/history/sessions/s2", json_body=_hist("s2", 9_000), headers=a)
    log_test("Session supprimée ne revient pas", r.status_code == 200 and r.json()["applied"] is False, r.text[:120])
    r = post("/api/history/sessions/import", json_body={"sessions": [_hist("s2", 9_500)]}, headers=a)
    log_test("…ni par un import", r.status_code == 200 and [s["id"] for s in r.json()["sessions"]] == ["s1"], r.text[:160])

    # Plafond de 50 sessions : les plus anciennes sortent.
    many = [_hist(f"m{i}", 10_000 + i) for i in range(55)]
    r = post("/api/history/sessions/import", json_body={"sessions": many}, headers=a)
    ids = [s["id"] for s in r.json()["sessions"]] if r.status_code == 200 else []
    log_test("Plafond de 50 sessions", len(ids) == 50 and ids[0] == "m54" and "s1" not in ids and "m4" not in ids, f"{len(ids)} {ids[:3]}")
    # Une nouvelle session enregistrée une à une fait sortir la plus ancienne.
    r = put("/api/history/sessions/n1", json_body=_hist("n1", 20_000), headers=a)
    r = get("/api/history/sessions", headers=a)
    ids = [s["id"] for s in r.json()["sessions"]] if r.status_code == 200 else []
    log_test("Plafond tenu à l'enregistrement", len(ids) == 50 and ids[0] == "n1" and "m5" not in ids and "m6" in ids, f"{len(ids)} {ids[:3]} {ids[-2:]}")
    r = put("/api/history/sessions/m5", json_body=_hist("m5", 30_000), headers=a)
    log_test("Session sortie du plafond ne revient pas", r.status_code == 200 and r.json()["applied"] is False, r.text[:120])

    # Suppression de compte : l'historique part avec.
    r = post(
        "/api/auth/register",
        json_body={"email": "hist.delete@radar-mr.com", "password": "motdepasseTest123", "nni": "5550001112", "whatsapp": "+22245000111"},
    )
    if r.status_code != 200:
        log_test("Compte pour suppression", False, r.text[:120])
        return
    c = auth_header(r.json()["access_token"])
    put("/api/history/sessions/c1", json_body=_hist("c1", 2_000), headers=c)
    r = post("/api/auth/me/delete", json_body={"password": "motdepasseTest123"}, headers=c)
    sys.path.insert(0, str(HERE))
    os.environ["DATABASE_URL"] = env["DATABASE_URL"]
    from database import SessionLocal  # type: ignore
    from models import HistorySession  # type: ignore

    with SessionLocal() as db:
        left = db.query(HistorySession).filter(HistorySession.session_id == "c1").count()
    log_test("Suppression du compte efface son historique", r.status_code == 200 and left == 0, f"HTTP {r.status_code}, {left} restante(s)")


def test_rate_limit(state):
    section("Limite d'appels : par élève, pas pour tout le site")
    s2s = s2s_header()

    codes = [get("/api/history/sessions", headers=auth_header(state["tokenB"])).status_code for _ in range(125)]
    log_test("Un élève qui abuse est bloqué", 429 in codes, str(set(codes)))
    r = get("/api/history/sessions", headers=auth_header(state["tokenA"]))
    log_test("…sans bloquer les autres, même IP", r.status_code == 200, f"HTTP {r.status_code}")

    codes = [get("/s2s/dm-credits/me?user_id=1", headers=s2s).status_code for _ in range(150)]
    log_test("Serveur du site : pas de limite", set(codes) == {200}, str(set(codes)))
    codes = [get("/s2s/dm-credits/me?user_id=1", headers={"X-Api-Key": "x" * 32}).status_code for _ in range(150)]
    log_test("Mauvaise clé S2S : toujours limitée", codes[0] == 403 and codes[-1] == 429, str(set(codes)))

    def login_code(headers):
        # Compte inconnu : pas de bcrypt, l'essai est rapide.
        return post("/api/auth/login", json_body={"email": "personne@radar-mr.com", "password": "x"}, headers=headers).status_code

    codes = [login_code({**s2s, "X-Client-Ip": "41.188.0.1"}) for _ in range(125)]
    log_test("Connexions depuis une même IP : limitées", codes[0] == 401 and codes[-1] == 429, str(set(codes)))
    code = login_code({**s2s, "X-Client-Ip": "41.188.0.2"})
    log_test("…les autres élèves du site se connectent", code == 401, f"HTTP {code}")
    codes = [login_code({"X-Client-Ip": f"41.188.1.{i}"}) for i in range(125)]
    log_test("X-Client-Ip sans la clé : ignorée", codes[-1] == 429, str(set(codes)))
    codes = [get("/api/history/sessions", headers=auth_header(f"faux{i}")).status_code for i in range(125)]
    log_test("Faux jetons : limités par IP", codes[-1] == 429, str(set(codes)))


def test_burst(state):
    section("Pic : 100 élèves en même temps")
    import asyncio

    # Avec la réserve de 15 connexions, le serveur se bloquait 30 secondes : des
    # demandes gardaient leur connexion en attendant un fil, et tous les fils
    # attendaient une connexion.
    heads = [auth_header(state["tokenA"]), auth_header(state["tokenB"])]

    async def ask(client, i):
        h = heads[i % 2]
        if i % 4 < 2:
            return (await client.get(f"{BASE}/api/credits/me", headers=h)).status_code
        sid = f"pic{i}"
        body = _hist(sid, int(time.time() * 1000), "Énoncé " * 400)
        return (await client.put(f"{BASE}/api/history/sessions/{sid}", json=body, headers=h)).status_code

    async def everyone():
        limits = httpx.Limits(max_connections=100)
        async with httpx.AsyncClient(limits=limits, timeout=20.0) as client:
            return await asyncio.gather(*[ask(client, i) for i in range(300)], return_exceptions=True)

    t = time.time()
    codes = {c if isinstance(c, int) else type(c).__name__ for c in asyncio.run(everyone())}
    log_test("Toutes répondent, sans blocage", codes == {200}, f"{codes} en {time.time() - t:.1f} s")


def test_video_subs(state: dict) -> None:
    section("Abonnement vidéos : activation, prolongation, référence unique, arrêt, liste")
    tokA, tokB, uid = state.get("tokenA"), state.get("tokenB"), state.get("userB_id")
    if not tokA or not tokB or not uid:
        log_test("Pré-requis admin + user B", False, "jetons manquants")
        return
    from datetime import datetime, timedelta, timezone

    def parse(iso):
        return datetime.fromisoformat(iso) if iso else None

    r = get("/api/auth/me", headers=auth_header(tokB))
    u = r.json().get("user", {}) if r.status_code == 200 else {}
    log_test("Jamais abonné → inactif", u.get("video_sub_active") is False and u.get("video_sub_until") is None, str(u)[:160])

    r = post(f"/api/admin/users/{uid}/video-subscription", json_body={"payment_ref": "abc 123"}, headers=auth_header(tokB))
    log_test("Élève ne peut pas s'activer lui-même", r.status_code == 403, f"HTTP {r.status_code}")

    r = post(f"/api/admin/users/{uid}/video-subscription", json_body={"payment_ref": "abc 123", "admin_note": "WhatsApp"}, headers=auth_header(tokA))
    j = r.json() if r.status_code == 200 else {}
    until1 = parse(j.get("video_sub_until"))
    now = datetime.now(timezone.utc)
    ev0 = (j.get("events") or [{}])[0]
    log_test(
        "Activation 1 mois → ~30 jours, 100 MRU notés",
        j.get("video_sub_active") is True and until1 is not None
        and timedelta(days=29) < until1 - now <= timedelta(days=30, minutes=1)
        and ev0.get("amount_mru") == 100 and ev0.get("payment_ref") == "ABC123",
        str(j)[:200],
    )

    r = post(f"/api/admin/users/{uid}/video-subscription", json_body={"payment_ref": "ABC123"}, headers=auth_header(tokA))
    log_test("Même référence refusée (409)", r.status_code == 409, f"HTTP {r.status_code}")

    r = post(f"/api/admin/users/{uid}/video-subscription", json_body={"payment_ref": "XYZ-9"}, headers=auth_header(tokA))
    j = r.json() if r.status_code == 200 else {}
    until2 = parse(j.get("video_sub_until"))
    log_test(
        "Renouvellement en avance → +30 jours sur la date de fin",
        until1 is not None and until2 is not None and abs((until2 - until1) - timedelta(days=30)) < timedelta(minutes=1),
        f"{until1} → {until2}",
    )

    r = get("/api/auth/me", headers=auth_header(tokB))
    u = r.json().get("user", {}) if r.status_code == 200 else {}
    log_test("/api/auth/me montre l'abonnement", u.get("video_sub_active") is True and bool(u.get("video_sub_until")), str(u.get("video_sub_until")))

    r = get("/api/admin/video-subscribers", headers=auth_header(tokA))
    j = r.json() if r.status_code == 200 else {}
    log_test(
        "Liste des abonnés + montant du mois",
        any(s.get("id") == uid for s in j.get("subscribers", [])) and j.get("month", {}).get("amount_mru") == 200,
        str(j.get("month")),
    )
    r = get("/api/admin/video-subscribers?scope=expiring", headers=auth_header(tokA))
    j = r.json() if r.status_code == 200 else {}
    log_test("Qui finissent dans 7 jours : pas lui (60 jours)", r.status_code == 200 and all(s.get("id") != uid for s in j.get("subscribers", [])), str(j)[:120])

    r = post(f"/api/admin/users/{uid}/video-subscription/stop", json_body={"admin_note": "erreur"}, headers=auth_header(tokA))
    j = r.json() if r.status_code == 200 else {}
    log_test(
        "Arrêt → inactif, gardé dans le journal",
        j.get("video_sub_active") is False and [e.get("kind") for e in j.get("events", [])][:1] == ["stop"] and len(j.get("events", [])) == 3,
        str(j)[:200],
    )


def _sid(tok: str) -> str:
    import base64
    import json as _json

    part = tok.split(".")[1]
    return _json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("sid", "")


def test_bacup_sessions(state: dict) -> None:
    section("Sessions BacUp : une session à la fois, téléphone lié pour l'abonné")
    tokA, uid = state.get("tokenA"), state.get("userB_id")
    if not tokA or not uid:
        log_test("Pré-requis admin + user B", False, "jetons manquants")
        return
    creds = {"email": "userb@radar-mr.com", "password": "motdepasseTest123", "app": "bacup"}
    D1, D2 = "telephoneAhmed0000001", "telephoneSidi00000002"

    def login(client: str, device: str | None = None) -> httpx.Response:
        body = {**creds, "client": client}
        if device:
            body["device_id"] = device
        return post("/api/auth/login", json_body=body)

    def me_status(tok: str) -> int:
        return get("/api/auth/me", headers=auth_header(tok)).status_code

    r = login("app")
    j = r.json() if r.status_code == 200 else {}
    t1, d_new = j.get("access_token", ""), j.get("device_id", "")
    log_test("Connexion appli sans identifiant → le serveur en donne un", r.status_code == 200 and len(d_new) >= 16 and bool(_sid(t1)), r.text[:120])

    r = login("app", D2)
    t2 = r.json().get("access_token", "") if r.status_code == 200 else ""
    log_test("Compte sans abonnement : 2e téléphone accepté", r.status_code == 200, f"HTTP {r.status_code}")
    log_test("… et l'ancienne session est fermée (401)", me_status(t1) == 401 and me_status(t2) == 200, "")
    r = get("/api/auth/me", headers=auth_header(t1))
    log_test("Message « ouvert sur un autre appareil »", "autre appareil" in r.text, r.text[:120])

    r = login("web")
    w1 = r.json().get("access_token", "") if r.status_code == 200 else ""
    log_test("Session web à côté du téléphone", r.status_code == 200 and me_status(t2) == 200 and me_status(w1) == 200, "")

    r = post(f"/api/admin/users/{uid}/video-subscription", json_body={"payment_ref": "SESS-1"}, headers=auth_header(tokA))
    log_test("Activation de l'abonnement", r.status_code == 200, f"HTTP {r.status_code}")
    r = get(f"/api/admin/users/{uid}/device", headers=auth_header(tokA))
    j = r.json() if r.status_code == 200 else {}
    log_test("Le téléphone connecté devient l'appareil lié", j.get("device_bound") is True and j.get("device_hint") == D2[-6:], str(j))

    r = login("app", D1)
    log_test("Abonné : autre téléphone refusé (403)", r.status_code == 403 and "WhatsApp" in r.text and me_status(t2) == 200, f"HTTP {r.status_code} {r.text[:100]}")

    r = login("app", D2)
    t3 = r.json().get("access_token", "") if r.status_code == 200 else ""
    log_test("Abonné : son téléphone se reconnecte", r.status_code == 200 and me_status(t3) == 200 and me_status(t2) == 401, f"HTTP {r.status_code}")

    r = get(f"/s2s/bacup/session?user_id={uid}&sid={_sid(t3)}", headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test(
        "S2S : session valide, téléphone lié, abonné",
        j.get("valid") is True and j.get("client") == "app" and j.get("is_bound_device") is True and j.get("video_sub_active") is True,
        str(j),
    )
    r = get(f"/s2s/bacup/session?user_id={uid}&sid={_sid(w1)}", headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test("S2S : session web, pas le téléphone lié", j.get("valid") is True and j.get("client") == "web" and j.get("is_bound_device") is False, str(j))
    r = get(f"/s2s/bacup/session?user_id={uid}&sid={_sid(t2)}", headers=s2s_header())
    j = r.json() if r.status_code == 200 else {}
    log_test("S2S : session fermée → invalide", j.get("valid") is False, str(j))

    r = post(f"/api/admin/users/{uid}/device/allow-new", headers=auth_header(tokA))
    log_test("Admin autorise un nouveau téléphone → l'ancien est déconnecté", r.status_code == 200 and me_status(t3) == 401, f"HTTP {r.status_code}")
    r = login("app", D1)
    r2 = get(f"/api/admin/users/{uid}/device", headers=auth_header(tokA))
    j = r2.json() if r2.status_code == 200 else {}
    log_test("Le nouveau téléphone se connecte et devient l'appareil lié", r.status_code == 200 and j.get("device_hint") == D1[-6:] and j.get("device_changes") == 1, str(j))

    r = post(f"/api/admin/users/{uid}/sessions/revoke-all", headers=auth_header(tokA))
    log_test("Admin déconnecte partout (site compris)", r.status_code == 200 and me_status(w1) == 401, f"HTTP {r.status_code}")

    log_test("Ancien jeton sans session (autres applis) toujours accepté", me_status(state["tokenB"]) == 200, "")


# ─── Main ────────────────────────────────────────────────────────────────────
def main():
    print(f"{BOLD}Lancement du serveur de test sur {BASE}...{RESET}")
    proc = start_server()
    state: dict = {}
    try:
        test_health()
        test_register_login_me(state)
        test_credits_me(state)
        test_referrals(state)
        test_topup_request(state)
        test_admin_flow(state)
        test_s2s(state)
        test_dm_credits(state)
        test_video_subs(state)
        test_bacup_sessions(state)
        test_admin_created_accounts(state)
        test_phone_formats(state)
        test_history(state)
        test_burst(state)
        test_rate_limit(state)
    finally:
        stop_server(proc)

    # ─── Rapport ─────────────────────────────────────────────────────────────
    total = len(results)
    passed = sum(1 for _, ok, _ in results if ok)
    failed = total - passed
    print(f"\n{BOLD}━━━ Rapport ━━━{RESET}")
    print(f"{GREEN}{passed} OK{RESET} · {RED if failed else GREEN}{failed} KO{RESET} · {total} total")
    if failed:
        print(f"\n{RED}Échecs :{RESET}")
        for name, ok, detail in results:
            if not ok:
                print(f"  • {name}  {YELLOW}{detail}{RESET}")
        sys.exit(1)
    print(f"{GREEN}🎉 Tous les endpoints exercés répondent correctement.{RESET}")


if __name__ == "__main__":
    main()
