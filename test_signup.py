"""Inscription par WhatsApp : parcours, fraudes et limites. Meta est simulé.

Usage : python test_signup.py
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

tmp = tempfile.TemporaryDirectory()
os.environ.update(
    DATABASE_URL=f"sqlite:///{tmp.name}/test.db",
    JWT_SECRET=secrets.token_urlsafe(48),
    ADMIN_EMAIL="admin.test@radar-mr.com",
    AUTH_REQUIRED="true",
    GROQ_API_KEY="ci-dummy-key",
    RATE_LIMIT_DEFAULT="1000/minute",
    SIGNUP_MODE="beta",
    SIGNUP_BETA_CODE="testeurs",
    SIGNUP_DAILY_GIFTS="4",
    WHATSAPP_SIGNUP_NUMBER="+222 40 00 00 00",
    WHATSAPP_PHONE_NUMBER_ID="999",
    WHATSAPP_APP_SECRET="app-secret",
    WHATSAPP_VERIFY_TOKEN="verif",
)

from fastapi.testclient import TestClient  # noqa: E402

import main as app_main  # noqa: E402
from database import SessionLocal  # noqa: E402
from models import SignupRequest, User  # noqa: E402

PW = "motdepasse1"


def ok(name: str, cond: bool, detail: object = "") -> None:
    print(("✓ " if cond else "✗ ") + name, "" if cond else detail)
    assert cond, name


def start(c, phone: str, pw: str = PW, beta: str | None = "testeurs", **extra):
    return c.post("/api/auth/signup/start", json={"whatsapp": phone, "password": pw, "bac_filiere": "C", "beta_code": beta, **extra})


def wa(c, sender: str | None, text: str, *, secret: str = "app-secret", number_id: str = "999") -> int:
    message = {"type": "text", "id": "wamid.1", "text": {"body": text}, "from_user_id": "MR.1"}
    if sender:
        message["from"] = sender
    raw = json.dumps({"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": number_id}, "messages": [message]}}]}]}).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return c.post("/api/whatsapp/webhook", content=raw, headers={"X-Hub-Signature-256": sig}).status_code


def status(c, req: dict) -> dict:
    return c.post("/api/auth/signup/status", json={"request": req["request"]}).json()


def users() -> int:
    with SessionLocal() as db:
        return db.query(User).count()


with TestClient(app_main.app) as c:
    # Bêta
    cfg = lambda code: c.post("/api/auth/signup/config", json={"beta_code": code}).json()["enabled"]  # noqa: E731
    ok("bêta : fermée sans le code", not cfg(None) and not cfg("faux") and cfg("testeurs"))
    conf = lambda code: c.post("/api/auth/signup/config", json={"beta_code": code}).json()  # noqa: E731
    ok("crédits offerts annoncés quand l'inscription est ouverte", conf("testeurs")["credits"] == 3 and conf(None)["credits"] == 0)
    ok("bêta : demande refusée sans le code", start(c, "41000001", beta=None).status_code == 403)
    del os.environ["WHATSAPP_APP_SECRET"]
    ok("WhatsApp pas branché : fermée", not cfg("testeurs"))
    os.environ["WHATSAPP_APP_SECRET"] = "app-secret"

    # Vérification Meta
    q = {"hub.mode": "subscribe", "hub.challenge": "42", "hub.verify_token": "verif"}
    ok("adresse validée par Meta", c.get("/api/whatsapp/webhook", params=q).text == "42")
    ok("mauvais jeton refusé", c.get("/api/whatsapp/webhook", params={**q, "hub.verify_token": "x"}).status_code == 403)

    # Parcours normal
    ok("numéro invalide", start(c, "12").status_code == 422)
    ok("mot de passe trop court", start(c, "41000001", pw="court").status_code == 422)
    r = start(c, "41 00 00 01").json()
    text = unquote(r["whatsapp_url"].split("text=")[1])
    ok("lien WhatsApp vers notre numéro, code écrit", r["whatsapp_url"].startswith("https://wa.me/22240000000?") and r["code"] in text)
    ok("en attente", status(c, r) == {"status": "pending"}, status(c, r))

    # Fraudes
    n = users()
    ok("faux message (signature)", wa(c, "22241000001", text, secret="pirate") == 403)
    ok("sans signature", c.post("/api/whatsapp/webhook", content=b"{}").status_code == 403)
    ok("autre numéro WhatsApp que le nôtre : ignoré", wa(c, "22241000001", text, number_id="1") == 200 and users() == n)
    ok("bon code, mais envoyé par un autre numéro : refusé", wa(c, "22241999999", text) == 200 and users() == n)
    ok("message sans code : ignoré", wa(c, "22241000001", "Bonjour") == 200 and status(c, r)["status"] == "pending")

    ok("bon numéro, bon code", wa(c, "22241000001", text) == 200 and users() == n + 1)
    s = status(c, r)
    ok("connecté avec 3 crédits", s["status"] == "confirmed" and s["credits"] == 3 and "access_token" in s, s)
    me = c.get("/api/auth/me", headers={"Authorization": f"Bearer {s['access_token']}"}).json()["user"]
    ok("compte prêt (série, crédits, pas de mot de passe à changer)", (me["bac_filiere"], me["dm_credits"], me["must_change_password"]) == ("C", 3, False), me)
    ok("connexion donnée une seule fois", status(c, r) == {"status": "done"})
    ok("même message renvoyé : rien de plus", wa(c, "22241000001", text) == 200 and users() == n + 1)
    ok("connexion avec numéro + mot de passe", c.post("/api/auth/login", json={"email": "41000001", "password": PW}).status_code == 200)
    ok("secret inconnu", status(c, {"request": "x" * 43}) == {"status": "expired"})

    # Numéro déjà inscrit : révélé seulement à son propriétaire, mot de passe intact
    r = start(c, "41000001", pw="nouveaumotdepasse").json()
    ok("numéro déjà inscrit : pas révélé avant la preuve", status(c, r) == {"status": "pending"})
    wa(c, "22241000001", r["code"])
    ok("…puis « tu as déjà un compte »", status(c, r) == {"status": "exists"})
    ok("…ancien mot de passe gardé", c.post("/api/auth/login", json={"email": "41000001", "password": "nouveaumotdepasse"}).status_code == 401)

    # Codes faux
    r = start(c, "41000002").json()
    bad = "000000" if r["code"] != "000000" else "111111"
    for _ in range(5):
        wa(c, "22241000002", bad)
    ok("5 codes faux : demande bloquée", status(c, r) == {"status": "blocked"})
    wa(c, "22241000002", r["code"])
    ok("…même le bon code ne passe plus", status(c, r) == {"status": "blocked"} and users() == n + 1)

    # Expiration
    r = start(c, "41000003").json()
    with SessionLocal() as db:
        db.query(SignupRequest).filter_by(whatsapp_phone="+22241000003").update({"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
        db.commit()
    wa(c, "22241000003", r["code"])
    ok("code expiré", status(c, r) == {"status": "expired"} and users() == n + 1)

    # Numéro caché par WhatsApp (nom d'utilisateur)
    r = start(c, "41000004").json()
    wa(c, None, r["code"])
    ok("numéro caché : expliqué, aucun compte", status(c, r) == {"status": "number_hidden"} and users() == n + 1)

    # Chiffres arabes, message en arabe
    r = start(c, "41000004", locale="ar").json()
    ok("message en arabe", re.search("[ء-ي]", unquote(r["whatsapp_url"])) is not None)
    wa(c, "22241000004", "BacUp " + r["code"].translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")))
    ok("code en chiffres arabes", status(c, r)["credits"] == 3)

    # Même message livré 8 fois en même temps
    r = start(c, "41000005").json()
    before = users()
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda _: wa(c, "22241000005", r["code"]), range(8)))
    s = status(c, r)
    ok("8 livraisons simultanées : un compte, 3 crédits", set(codes) == {200} and users() == before + 1 and s["credits"] == 3, (codes, s))

    # Supprimer puis se réinscrire ne redonne pas de crédits
    h = {"Authorization": f"Bearer {s['access_token']}"}
    d = c.post("/api/auth/me/delete", json={"password": PW}, headers=h)
    ok("compte supprimé", d.status_code == 200, d.text)
    r = start(c, "41000005").json()
    wa(c, "22241000005", r["code"])
    s = status(c, r)
    ok("réinscription : compte créé, 0 crédit", s["status"] == "confirmed" and s["credits"] == 0, s)

    # Plafond du jour (4)
    gifts = []
    for i in range(6, 9):
        r = start(c, f"4100000{i}").json()
        wa(c, f"2224100000{i}", r["code"])
        gifts.append(status(c, r)["credits"])
    ok("plafond du jour : compte créé sans crédits au-delà", gifts == [3, 0, 0], gifts)

    codes = [start(c, "41000020").status_code for _ in range(21)]
    ok("20 demandes par numéro, puis pause", codes[:20] == [200] * 20 and codes[20] == 429, codes)

    os.environ["RATE_LIMIT_DEFAULT"] = "3/minute"
    r = {"request": "y" * 43}
    ok("suivi et messages Meta : pas de limite par IP", all("status" in status(c, r) for _ in range(20)) and wa(c, "22241000001", "x") == 200)
    ok("…le reste garde sa limite", 429 in [c.post("/api/auth/signup/config", json={}).status_code for _ in range(6)])
    os.environ["RATE_LIMIT_DEFAULT"] = "1000/minute"

    os.environ["SIGNUP_MODE"] = "on"
    ok("ouverte à tous : sans code bêta", start(c, "41000030", beta=None).status_code == 200)
    os.environ["SIGNUP_MODE"] = "off"
    ok("fermée", start(c, "41000031").status_code == 403)

print("inscription : ok")
