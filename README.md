# auth-api

Backend partagé d'**authentification + portefeuille MRU + top-ups** pour les apps RIM (Débloque-moi, LectureAI, futurs projets).

Extrait du backend LectureAI, dépouillé de tout le code transcription/WhatsApp/Telegram. **Un seul compte utilisateur, un seul portefeuille, plusieurs apps consommatrices.**

## Démarrage local

```bash
cd auth-api
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# Édite .env : JWT_SECRET (32+ chars aléatoires), S2S_API_KEYS, ADMIN_EMAIL
.venv/bin/uvicorn main:app --reload --port 8000
```

Docs interactives : http://localhost:8000/docs

## Endpoints

### 🔐 Auth utilisateur (`/api/auth/...`)

| Endpoint | Description |
|---|---|
| `POST /api/auth/register` | Inscription (email, password, nni, whatsapp, referral_code optionnel) |
| `POST /api/auth/login` | Connexion → JWT |
| `GET  /api/auth/me` | Profil de l'utilisateur courant |
| `POST /api/auth/reset-password` | Réinit (email + nni + whatsapp → new_password) |

### 💸 Crédits & top-ups (`/api/credits/...`)

| Endpoint | Description |
|---|---|
| `GET  /api/credits/me` | Solde + expiration + blocage éventuel |
| `POST /api/credits/topup-requests` | Demande de recharge (upload preuve virement) |
| `GET  /api/credits/topup-requests/mine` | Mes demandes |

### 👮 Admin (`/api/admin/...`)

| Endpoint | Description |
|---|---|
| `GET  /api/admin/credit-topups?status=pending` | Lister demandes |
| `GET  /api/admin/credit-topups/{id}/proof` | Télécharger preuve |
| `POST /api/admin/credit-topups/{id}/approve` | Approuver |
| `POST /api/admin/credit-topups/{id}/reject` | Rejeter |
| `GET  /api/admin/users/search?email=...` | Chercher utilisateur |
| `POST /api/admin/users/{id}/grant-wallet` | Créditer manuellement |

### 🎬 Abonnement vidéos BacUp (`/api/admin/...`)

Payé sur WhatsApp, activé par l'admin. Un mois = `VIDEO_SUB_DAYS` jours (30) pour `VIDEO_SUB_PRICE_MRU` MRU (100), sans remboursement. `/api/auth/me` renvoie `video_sub_until` et `video_sub_active`.

| Endpoint | Description |
|---|---|
| `GET  /api/admin/users/{id}/video-subscription` | État + journal |
| `POST /api/admin/users/{id}/video-subscription` | Activer ou prolonger (`months`, `amount_mru`, `payment_ref` unique, `admin_note`) |
| `POST /api/admin/users/{id}/video-subscription/stop` | Arrêter tout de suite (erreur d'activation) |
| `GET  /api/admin/video-subscribers?scope=active\|expiring` | Abonnés actifs ou qui finissent dans 7 jours + montant du mois |

### 📱 Sessions BacUp (un téléphone par abonné)

Le site et l'appli BacUp envoient `app: "bacup"`, `client: "app"|"web"` et (appli) `device_id` à `/api/auth/login` et `/api/auth/signup/status`. Le jeton porte alors un `sid`. Voir `sessions.py`.

- `SESSION_UNIQUE=on` : une seule session par type (téléphone, site) ; un abonné ne se connecte que depuis son téléphone lié (403 sinon). Éteint par défaut : tout est enregistré, rien n'est refusé.
- `SESSION_LEGACY_TOKENS=reject` : refuse aussi les jetons sans `sid` (à n'allumer que si aucune autre appli n'utilise auth-api).

| Endpoint | Description |
|---|---|
| `GET  /api/admin/users/{id}/device` | Téléphone lié, dernière activité, sessions ouvertes |
| `POST /api/admin/users/{id}/device/allow-new` | Autoriser un nouveau téléphone (déconnecte l'ancien) |
| `POST /api/admin/users/{id}/sessions/revoke-all` | Déconnecter partout |
| `GET  /s2s/bacup/session?user_id=&sid=` | Pour le site : session ouverte ?, téléphone ou site, téléphone lié, abonnement |

### 🤝 Parrainage (`/api/referrals/me`)

Code public + stats du compte courant.

### 📚 Historique des exercices (`/api/history/...`)

Le même historique « Mes exercices » sur le site et dans l'appli, lié au compte (JWT).

| Endpoint | Description |
|---|---|
| `GET    /api/history/sessions` | Les 50 sessions les plus récentes |
| `PUT    /api/history/sessions/{id}` | Crée ou met à jour une session (la plus récente gagne) |
| `DELETE /api/history/sessions/{id}` | Supprime une session sur tous les appareils |
| `POST   /api/history/sessions/import` | Envoie l'historique local d'un appareil, renvoie la liste fusionnée |

Table `history_sessions`, créée au démarrage par `create_all` (aucune migration à lancer).

### 🔌 Server-to-server (`/s2s/wallet/...`) — pour les apps consommatrices

**Authentification** : header `X-Api-Key: <secret>` (clé dédiée par app, définie dans `S2S_API_KEYS`).

| Endpoint | Description |
|---|---|
| `GET  /s2s/wallet/me?user_id=X` | Lire solde + statut d'un user |
| `POST /s2s/wallet/debit` | Débiter après succès API |
| `POST /s2s/wallet/credit` | Créditer (remboursement, bonus...) |

## Workflow typique d'une app consommatrice (ex: Débloque-moi)

```
Élève → Débloque-moi (Next.js)
              │
              │ 1. Login → POST /api/auth/login → JWT
              │ 2. Frontend stocke JWT dans cookie httpOnly
              │
              │ 3. L'élève clique "Solution complète"
              ▼
       Débloque-moi backend (API route Next.js)
              │
              │ 4. Vérifie JWT, extrait user_id
              │ 5. GET /s2s/wallet/me?user_id=X → vérifie solde >= prix
              │ 6. Appelle Groq → réponse OK
              │ 7. POST /s2s/wallet/debit { user_id, amount_units, app_id="debloquemoi" }
              │ 8. Retourne réponse à l'élève
              ▼
        auth-api (FastAPI) sur api.rim.dev
              │
              │ Persiste tout dans la DB partagée
              ▼
          Postgres / SQLite
```

## Migration depuis LectureAI

Si tu as déjà une DB LectureAI avec des users :

```bash
# 1. Backup
cp /chemin/lecturai.db ./data/auth-api.db

# 2. Lance auth-api : les colonnes existantes (email, password_hash, nni, etc.)
#    sont conservées. Les colonnes transcription/whatsapp/telegram restent en
#    base mais sont ignorées par les nouveaux modèles.
.venv/bin/uvicorn main:app --port 8000

# 3. LectureAI doit pointer sur auth-api pour login/credits au lieu de
#    son backend interne. Garde son propre backend uniquement pour la
#    transcription.
```

## Inscription par l'élève (WhatsApp)

L'élève choisit son mot de passe, puis envoie un message déjà écrit (avec un code) à notre numéro WhatsApp. Meta le
transmet à `POST /api/whatsapp/webhook`, et le compte s'ouvre si le code correspond au numéro qui l'envoie. Aucun
message n'est envoyé à l'élève, donc rien à payer. Détails et protections : `signup.py`.

```ini
SIGNUP_MODE=beta                 # off (défaut) | beta (avec le code) | on (tout le monde)
SIGNUP_BETA_CODE=...             # site : /register?beta=CODE ; appli : debloquemoi://register?beta=CODE
SIGNUP_CREDITS=3                 # une seule fois par numéro (1 crédit = 1 question)
SIGNUP_DAILY_GIFTS=200           # comptes recevant des crédits par jour ; au-delà, compte sans crédits
WHATSAPP_SIGNUP_NUMBER=222...    # numéro WhatsApp Cloud API
WHATSAPP_PHONE_NUMBER_ID=...     # Meta > WhatsApp > Configuration de l'API
WHATSAPP_APP_SECRET=...          # Meta > Paramètres de l'app > Général > Clé secrète
WHATSAPP_VERIFY_TOKEN=...        # à inventer, puis recopier dans Meta
PUBLIC_REGISTRATION=false        # ferme l'ancienne inscription, qui ne vérifie pas le numéro
```

Chez Meta (developers.facebook.com), app de type Business avec le produit WhatsApp : adresse de rappel
`https://api.radar-mr.com/api/whatsapp/webhook`, le même jeton de vérification, et le champ `messages` coché. Tant
qu'une de ces valeurs manque, l'inscription reste fermée et l'élève voit la demande de compte habituelle.

## Surveillance et alertes de l'admin

`surveillance.py` contrôle chaque minute le site, l'IA, le serveur de comptes et rag-service. Après trois échecs
d'affilée, l'admin reçoit une notification sur le téléphone où il a activé les alertes (appli, Espace admin), puis une
autre au retour. Les pannes des 90 derniers jours restent visibles dans l'espace admin.

```bash
bash /opt/auth-api/scripts/install_surveillance.sh      # une seule fois, en root
/opt/auth-api/.venv/bin/python surveillance.py --test   # notification d'essai
```

Adresses contrôlées, si elles changent : `WATCH_SITE_URL`, `WATCH_AUTH_URL`, `WATCH_RAG_URL` dans `.env`.
Déployer d'abord le site : sans `/api/sante`, il serait déclaré en panne.

## Sécurité

- **JWT** : HS256, secret 32+ chars, expire en 14 jours.
- **Bcrypt** pour les mots de passe (passlib).
- **Rate-limiting** (slowapi) : 120 appels/minute et par route (`RATE_LIMIT_DEFAULT`), comptés par élève connecté, sinon par IP.
  Le site transmet l'IP de l'élève à la connexion (`X-Client-Ip` + sa clé S2S). `/s2s/*` avec une clé valide n'est pas limité.
- **Clés S2S** : 16+ chars, stockées en env, jamais loggées.
- **Row-locking** sur tous les débits/crédits pour éviter les races.

## Variables d'environnement clés

```ini
AUTH_REQUIRED=true
JWT_SECRET=...          # 32+ chars aléatoires
DATABASE_URL=...        # défaut: sqlite:///./data/auth-api.db
CORS_ALLOWED_ORIGINS=http://localhost:3000,https://bac.rim.dev
S2S_API_KEYS=debloquemoi:secret1,lecturai:secret2
ADMIN_EMAIL=mohameda.mouhameden@gmail.com
MRU_PER_USD=40
MARGIN_MULTIPLIER=2
```

## Déploiement Contabo

```bash
# Sur le serveur
git clone <repo>/auth-api && cd auth-api
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env  # éditer

# Service systemd
sudo tee /etc/systemd/system/auth-api.service <<'EOF'
[Unit]
Description=auth-api FastAPI
After=network.target

[Service]
User=mohameda
WorkingDirectory=/opt/auth-api
ExecStart=/opt/auth-api/.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl enable --now auth-api

# Caddy
cat >> /etc/caddy/Caddyfile <<'EOF'
api.rim.dev {
    reverse_proxy localhost:8000
}
EOF
systemctl reload caddy
```
