"""Surveillance : pannes simulées avec un faux site et un faux service Expo.

Usage : python test_surveillance.py
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

tmp = tempfile.TemporaryDirectory()
ADMIN = "admin.test@radar-mr.com"
os.environ.update(
    DATABASE_URL=f"sqlite:///{tmp.name}/test.db",
    JWT_SECRET=secrets.token_urlsafe(48),
    ADMIN_EMAIL=ADMIN,
    AUTH_REQUIRED="true",
    GROQ_API_KEY="ci-dummy-key",
)

world = {"site": 200, "ia": {"ok": True}, "auth": 200, "rag": 200, "expo": 200, "gone": False}
sent: list[dict] = []


class Fake(BaseHTTPRequestHandler):
    def _reply(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._reply(world[self.path.strip("/")], {"ok": True, "ia": world["ia"]})

    def do_POST(self):
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if world["expo"] != 200:
            return self._reply(world["expo"], {"errors": []})
        if world["gone"]:
            err = {"status": "error", "message": "x", "details": {"error": "DeviceNotRegistered"}}
            return self._reply(200, {"data": [err for _ in messages]})
        sent.extend(messages)
        self._reply(200, {"data": [{"status": "ok", "id": "1"} for _ in messages]})

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_port}"
os.environ.update(
    WATCH_SITE_URL=f"{base}/site", WATCH_AUTH_URL=f"{base}/auth", WATCH_RAG_URL=f"{base}/rag", EXPO_PUSH_URL=f"{base}/push"
)

from fastapi.testclient import TestClient  # noqa: E402

import main as app_main  # noqa: E402
import surveillance  # noqa: E402
from database import SessionLocal  # noqa: E402
from models import AdminPushToken, ServiceIncident  # noqa: E402

clock = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)


def tick(times: int = 1) -> list[str]:
    """Avance de ``times`` minutes ; titres des notifications reçues."""
    global clock
    sent.clear()
    for _ in range(times):
        clock += timedelta(minutes=1)
        with SessionLocal() as db:
            surveillance.record(db, surveillance.check_all(), clock)
            surveillance.notify(db)
    return [m["title"] for m in sent]


def ok(name: str, cond: bool, detail: object = "") -> None:
    print(("✓ " if cond else "✗ ") + name, "" if cond else detail)
    assert cond, name


def register(c: TestClient, email: str, n: int) -> dict:
    r = c.post("/api/auth/register", json={
        "email": email, "password": "motdepasse1", "nni": f"12345678{n:02d}", "whatsapp": f"412345{n:02d}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


with TestClient(app_main.app) as c:
    admin, student = register(c, ADMIN, 1), register(c, "eleve@test.com", 2)
    phone = {"token": "ExponentPushToken[abcDEF123]"}

    ok("élève : accès refusé", c.get("/api/admin/services", headers=student).status_code == 403)
    ok("élève : inscription aux alertes refusée", c.post("/api/admin/push-token", json=phone, headers=student).status_code == 403)
    ok("sans compte : refusé", c.get("/api/admin/services").status_code == 401)
    ok("essai sans téléphone : message clair", c.post("/api/admin/push-test", headers=admin).status_code == 409)
    ok("jeton invalide refusé", c.post("/api/admin/push-token", json={"token": "http://x"}, headers=admin).status_code == 422)
    for _ in range(2):
        ok("téléphone inscrit", c.post("/api/admin/push-token", json=phone, headers=admin).status_code == 200)
    ok("essai envoyé une seule fois", c.post("/api/admin/push-test", headers=admin).status_code == 200 and len(sent) == 1, sent)

    ok("tout marche : silence", tick(3) == [])

    world["site"] = 502
    ok("coupure de 2 min : silence", tick(2) == [])
    world["site"] = 200
    ok("retour : silence", tick() == [])

    world["site"] = 502
    ok("3 échecs : une alerte (pas pour l'IA, inconnue)", tick(3) == ["🔴 Le site ne répond plus"], sent)
    ok("cause indiquée", "502" in sent[0]["body"], sent)
    ok("la panne dure : pas de répétition", tick(10) == [])
    body = c.get("/api/admin/services", headers=admin).json()
    ok("panne visible dans l'espace admin", [s["name"] for s in body["services"] if not s["ok"]] == ["site"], body)
    world["site"] = 200
    ok("retour : une notification", tick(2) == ["🟢 Le site remarche"], sent)
    ok("panne fermée", c.get("/api/admin/services", headers=admin).json()["incidents"][0]["ended_at"] is not None)

    world["ia"] = {"ok": False, "detail": "corrections : limite Groq atteinte"}
    world["expo"] = 500
    ok("Expo en panne : rien n'arrive", tick(3) == [])
    world["expo"] = 200
    ok("puis l'alerte IA part, une fois", tick(2) == ["🔴 L'IA ne répond plus"], sent)
    ok("cause Groq indiquée", "limite Groq" in sent[0]["body"] or not sent, sent)
    world["ia"] = {"ok": True}
    ok("IA revenue", tick() == ["🟢 L'IA remarche"], sent)

    os.environ["WATCH_AUTH_URL"] = "http://127.0.0.1:1/health"
    ok("serveur de comptes injoignable", tick(3) == ["🔴 Le serveur de comptes ne répond plus"], sent)
    os.environ["WATCH_AUTH_URL"] = f"{base}/auth"
    tick()

    world["gone"], world["rag"] = True, 500
    tick(4)
    with SessionLocal() as db:
        ok("appli supprimée : téléphone oublié", db.query(AdminPushToken).count() == 0)
    world["gone"], world["rag"] = False, 200
    tick()

    c.post("/api/admin/push-token", json=phone, headers=admin)
    os.environ["ADMIN_EMAIL"] = "autre@radar-mr.com"
    world["site"] = 500
    ok("ancien admin : ne reçoit plus rien", tick(4) == [], sent)
    os.environ["ADMIN_EMAIL"] = ADMIN
    world["site"] = 200
    tick()
    ok("téléphone retiré", c.post("/api/admin/push-token/remove", json=phone, headers=admin).status_code == 200)

    clock += timedelta(days=91)
    tick()
    with SessionLocal() as db:
        ok("pannes de plus de 90 jours effacées", db.query(ServiceIncident).count() == 0)

server.shutdown()
print("surveillance : ok")
