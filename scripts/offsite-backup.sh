#!/usr/bin/env bash
# Sauvegarde quotidienne HORS du serveur (Débloque-moi : comptes, crédits,
# corrigés).
#
# Pourquoi : backup.sh ne tourne qu'au déploiement et garde ses copies sur le
# même disque. Si le serveur meurt (disque, fournisseur, piratage), on perd
# tout. Ce script fait chaque jour une copie cohérente, chiffrée, et l'envoie
# ailleurs avec rclone (n'importe quelle destination rclone : Backblaze B2,
# Google Drive, Cloudflare R2, un autre serveur en SFTP, etc.).
#
# Contenu de l'archive :
#   - auth-api.db       : copie atomique de la base SQLite (users, wallet,
#                         crédits, transactions) via `sqlite3 .backup`,
#                         vérifiée par PRAGMA integrity_check
#   - files/...         : fichiers admin hors git (corrigés de rag-service :
#                         json_bac.json, cours.json, publications.json, ...)
#   - env/...           : fichiers .env (secrets) — SEULEMENT si l'archive est
#                         chiffrée
#   - MANIFEST.txt      : date, commits déployés, sha256 de chaque fichier
#
# Rétention :
#   - local  : BACKUP_LOCAL_KEEP_DAYS jours (défaut 7)
#   - distant: daily/   BACKUP_REMOTE_KEEP_DAYS jours (défaut 30)
#              monthly/ copie du 1er du mois, BACKUP_REMOTE_KEEP_MONTHLY_DAYS
#              jours (défaut 365)
#
# Configuration : variables d'environnement, lues aussi depuis
# /etc/offsite-backup.env (voir deploy/offsite-backup.env.example).
#
# Usage :
#   bash /opt/auth-api/scripts/offsite-backup.sh
#   bash /opt/auth-api/scripts/offsite-backup.sh --dry-run   # n'envoie rien
#
# Codes de sortie : 0 OK, 1 config/outil manquant, 2 base introuvable ou KO,
# 3 envoi distant KO, 4 déjà en cours.

set -euo pipefail
umask 077

CONF="${OFFSITE_BACKUP_CONF:-/etc/offsite-backup.env}"
if [ -f "$CONF" ]; then
  _ENV_BEFORE=$(export -p)   # les variables déjà exportées gardent la priorité
  set -a
  # shellcheck disable=SC1090
  . "$CONF"
  set +a
  eval "$_ENV_BEFORE"
fi

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,36p' "$0"; exit 0 ;;
    *) echo "Argument inconnu : $arg" >&2; exit 1 ;;
  esac
done

# ── Configuration ────────────────────────────────────────────────────────────
AUTH_API_DIR="${AUTH_API_DIR:-/opt/auth-api}"
BACKUP_NAME_PREFIX="${BACKUP_NAME_PREFIX:-debloquemoi}"
BACKUP_EXTRA_PATHS="${BACKUP_EXTRA_PATHS-/opt/rag-service/json_bac.json /opt/rag-service/cours.json /opt/rag-service/publications.json /opt/rag-service/notions_registry.json}"
BACKUP_ENV_FILES="${BACKUP_ENV_FILES-/opt/auth-api/.env /opt/debloquemoi/.env.local /opt/rag-service/.env}"
BACKUP_GIT_DIRS="${BACKUP_GIT_DIRS-/opt/auth-api /opt/debloquemoi /opt/rag-service}"
BACKUP_AGE_RECIPIENT="${BACKUP_AGE_RECIPIENT:-}"
BACKUP_AGE_RECIPIENTS_FILE="${BACKUP_AGE_RECIPIENTS_FILE:-}"
BACKUP_ALLOW_PLAINTEXT="${BACKUP_ALLOW_PLAINTEXT:-0}"
BACKUP_LOCAL_DIR="${BACKUP_LOCAL_DIR:-/var/backups/debloquemoi-offsite}"
BACKUP_LOCAL_KEEP_DAYS="${BACKUP_LOCAL_KEEP_DAYS:-7}"
BACKUP_RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE:-}"
BACKUP_RCLONE_CONFIG="${BACKUP_RCLONE_CONFIG:-}"
BACKUP_REMOTE_KEEP_DAYS="${BACKUP_REMOTE_KEEP_DAYS:-30}"
BACKUP_REMOTE_KEEP_MONTHLY_DAYS="${BACKUP_REMOTE_KEEP_MONTHLY_DAYS:-365}"
BACKUP_LOCAL_ONLY="${BACKUP_LOCAL_ONLY:-0}"
BACKUP_HEALTHCHECK_URL="${BACKUP_HEALTHCHECK_URL:-}"
BACKUP_LOCK_FILE="${BACKUP_LOCK_FILE:-/run/lock/offsite-backup.lock}"

log()  { echo "[offsite-backup] $*"; }
warn() { echo "[offsite-backup] ATTENTION : $*" >&2; }
die()  { local code="$1"; shift; echo "[offsite-backup] ERREUR : $*" >&2; exit "$code"; }

ping_hc() {
  # Ping best-effort (healthchecks.io ou équivalent) : $1 = "" | "/start" | "/fail"
  [ -n "$BACKUP_HEALTHCHECK_URL" ] || return 0
  [ "$DRY_RUN" -eq 0 ] || return 0
  curl -fsS -m 10 --retry 3 -o /dev/null "${BACKUP_HEALTHCHECK_URL%/}$1" || true
}

# Chemin de la base : BACKUP_DB, sinon DATABASE_URL de auth-api/.env, sinon défaut.
resolve_db_path() {
  if [ -n "${BACKUP_DB:-}" ]; then echo "$BACKUP_DB"; return; fi
  local url=""
  if [ -f "$AUTH_API_DIR/.env" ]; then
    url=$(grep -E '^[[:space:]]*DATABASE_URL=' "$AUTH_API_DIR/.env" | tail -1 | cut -d= -f2- | tr -d "\"'[:space:]" || true)
  fi
  if [ -z "$url" ]; then echo "$AUTH_API_DIR/data/auth-api.db"; return; fi
  case "$url" in
    sqlite:////*) echo "/${url#sqlite:////}" ;;
    sqlite:///*)  echo "$AUTH_API_DIR/${url#sqlite:///}" ;;
    *) die 1 "DATABASE_URL n'est pas SQLite ($url) : ce script ne sait sauvegarder que SQLite. Mets BACKUP_DB ou adapte le dump." ;;
  esac
}

# ── Pré-requis ───────────────────────────────────────────────────────────────
for bin in sqlite3 tar gzip sha256sum; do
  command -v "$bin" >/dev/null 2>&1 || die 1 "outil manquant : $bin"
done

ENCRYPT=0
AGE_ARGS=()
if [ -n "$BACKUP_AGE_RECIPIENT" ]; then
  AGE_ARGS+=(-r "$BACKUP_AGE_RECIPIENT"); ENCRYPT=1
fi
if [ -n "$BACKUP_AGE_RECIPIENTS_FILE" ]; then
  [ -f "$BACKUP_AGE_RECIPIENTS_FILE" ] || die 1 "BACKUP_AGE_RECIPIENTS_FILE introuvable : $BACKUP_AGE_RECIPIENTS_FILE"
  AGE_ARGS+=(-R "$BACKUP_AGE_RECIPIENTS_FILE"); ENCRYPT=1
fi
if [ "$ENCRYPT" -eq 1 ]; then
  command -v age >/dev/null 2>&1 || die 1 "outil manquant : age (apt install age)"
elif [ "$BACKUP_ALLOW_PLAINTEXT" != "1" ]; then
  die 1 "aucune clé de chiffrement (BACKUP_AGE_RECIPIENT). La base contient des données personnelles : chiffrement obligatoire, ou BACKUP_ALLOW_PLAINTEXT=1 en connaissance de cause."
fi

RCLONE=()
if [ -n "$BACKUP_RCLONE_REMOTE" ]; then
  command -v rclone >/dev/null 2>&1 || die 1 "outil manquant : rclone"
  RCLONE=(rclone)
  [ -n "$BACKUP_RCLONE_CONFIG" ] && RCLONE+=(--config "$BACKUP_RCLONE_CONFIG")
elif [ "$BACKUP_LOCAL_ONLY" != "1" ]; then
  die 1 "BACKUP_RCLONE_REMOTE vide : aucune destination hors serveur. (BACKUP_LOCAL_ONLY=1 pour tester en local seulement.)"
fi

# ── Verrou : une seule exécution à la fois ───────────────────────────────────
mkdir -p "$(dirname "$BACKUP_LOCK_FILE")"
exec 9>"$BACKUP_LOCK_FILE"
flock -n 9 || die 4 "une sauvegarde tourne déjà ($BACKUP_LOCK_FILE)"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/offsite-backup.XXXXXX")
OK=0
cleanup() {
  rm -rf -- "$WORK"
  if [ "$OK" -ne 1 ]; then ping_hc /fail; fi
}
trap cleanup EXIT
ping_hc /start

TS=$(date -u +%Y%m%d-%H%M%SZ)
PAYLOAD="$WORK/payload"
mkdir -p "$PAYLOAD"

# ── 1. Base SQLite (copie atomique + intégrité) ──────────────────────────────
DB=$(resolve_db_path)
[ -f "$DB" ] || die 2 "base introuvable : $DB"
log "Base : $DB"
sqlite3 "$DB" ".timeout 30000" ".backup '$PAYLOAD/auth-api.db'"
INTEGRITY=$(sqlite3 "$PAYLOAD/auth-api.db" "PRAGMA integrity_check;")
[ "$INTEGRITY" = "ok" ] || die 2 "intégrité de la copie KO : $INTEGRITY"
USERS=$(sqlite3 "$PAYLOAD/auth-api.db" "SELECT count(*) FROM users;" 2>/dev/null || echo "?")
log "Copie de la base OK (intégrité ok, $USERS comptes)"

# ── 2. Fichiers admin hors git ───────────────────────────────────────────────
for p in $BACKUP_EXTRA_PATHS; do
  if [ -e "$p" ]; then
    mkdir -p "$PAYLOAD/files"
    cp -a --parents -- "$p" "$PAYLOAD/files/"
    case "$p" in
      *.json)
        if command -v python3 >/dev/null 2>&1 && ! python3 -c 'import json,sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$p" 2>/dev/null; then
          warn "$p n'est pas un JSON valide (copié quand même)"
        fi ;;
    esac
  else
    warn "introuvable, ignoré : $p"
  fi
done

# ── 3. Secrets (.env) : seulement si chiffré ─────────────────────────────────
if [ "$ENCRYPT" -eq 1 ]; then
  for f in $BACKUP_ENV_FILES; do
    if [ -f "$f" ]; then
      mkdir -p "$PAYLOAD/env"
      cp -a --parents -- "$f" "$PAYLOAD/env/"
    fi
  done
elif [ -n "$BACKUP_ENV_FILES" ]; then
  warn "archive non chiffrée : les fichiers .env ne sont PAS inclus"
fi

# ── 4. Manifeste ─────────────────────────────────────────────────────────────
{
  echo "date_utc: $TS"
  echo "host: $(hostname)"
  echo "db_source: $DB"
  echo "users: $USERS"
  echo "encrypted: $ENCRYPT"
  for d in $BACKUP_GIT_DIRS; do
    if [ -d "$d/.git" ]; then
      echo "git $d: $(git -C "$d" rev-parse --short HEAD 2>/dev/null || echo '?')"
    fi
  done
  echo "--- sha256"
  (cd "$PAYLOAD" && find . -type f ! -name MANIFEST.txt -print0 | sort -z | xargs -0 sha256sum)
} > "$PAYLOAD/MANIFEST.txt"

# ── 5. Archive + chiffrement ─────────────────────────────────────────────────
NAME="$BACKUP_NAME_PREFIX-$TS.tar.gz"
tar -C "$PAYLOAD" -czf "$WORK/$NAME" .
if [ "$ENCRYPT" -eq 1 ]; then
  age "${AGE_ARGS[@]}" -o "$WORK/$NAME.age" "$WORK/$NAME"
  rm -f -- "$WORK/$NAME"
  NAME="$NAME.age"
fi
(cd "$WORK" && sha256sum "$NAME" > "$NAME.sha256")
SIZE=$(du -h "$WORK/$NAME" | cut -f1)
log "Archive : $NAME ($SIZE)"

if [ "$DRY_RUN" -eq 1 ]; then
  log "--dry-run : rien n'est conservé ni envoyé. Contenu :"
  if [ "$ENCRYPT" -eq 0 ]; then tar -tzf "$WORK/$NAME"; else find "$PAYLOAD" -type f | sed "s|$PAYLOAD/||"; fi
  OK=1
  exit 0
fi

# ── 6. Copie locale + rotation locale ────────────────────────────────────────
mkdir -p "$BACKUP_LOCAL_DIR"
chmod 700 "$BACKUP_LOCAL_DIR"
mv -- "$WORK/$NAME" "$WORK/$NAME.sha256" "$BACKUP_LOCAL_DIR/"
find "$BACKUP_LOCAL_DIR" -maxdepth 1 -type f -name "$BACKUP_NAME_PREFIX-*" -mtime +"$BACKUP_LOCAL_KEEP_DAYS" -delete

# ── 7. Envoi hors serveur ────────────────────────────────────────────────────
if [ ${#RCLONE[@]} -gt 0 ]; then
  REMOTE="${BACKUP_RCLONE_REMOTE%/}"
  DESTS=("$REMOTE/daily")
  if [ "$(date -u +%d)" = "01" ]; then DESTS+=("$REMOTE/monthly"); fi
  LOCAL_BYTES=$(stat -c %s "$BACKUP_LOCAL_DIR/$NAME")
  for dest in "${DESTS[@]}"; do
    for f in "$NAME" "$NAME.sha256"; do
      "${RCLONE[@]}" copyto --retries 5 --low-level-retries 10 \
        "$BACKUP_LOCAL_DIR/$f" "$dest/$f" 2>&1 || die 3 "envoi de $f vers $dest KO"
    done
    # Vérifie que le fichier est bien arrivé, avec la bonne taille
    REMOTE_BYTES=$("${RCLONE[@]}" lsjson "$dest/$NAME" 2>/dev/null | sed -n 's/.*"Size":\([0-9]*\).*/\1/p' | head -1)
    [ "$REMOTE_BYTES" = "$LOCAL_BYTES" ] || die 3 "taille distante ($REMOTE_BYTES) ≠ locale ($LOCAL_BYTES) pour $dest/$NAME"
    log "Envoyé : $dest/$NAME"
  done

  # Rotation distante (0 = désactivée, ex. clé B2 sans droit de suppression
  # + règle de cycle de vie sur le bucket)
  if [ "$BACKUP_REMOTE_KEEP_DAYS" -gt 0 ]; then
    "${RCLONE[@]}" delete "$REMOTE/daily" --min-age "${BACKUP_REMOTE_KEEP_DAYS}d" \
      --include "$BACKUP_NAME_PREFIX-*" 2>&1 || warn "rotation distante daily KO"
  fi
  if [ "$BACKUP_REMOTE_KEEP_MONTHLY_DAYS" -gt 0 ]; then
    "${RCLONE[@]}" delete "$REMOTE/monthly" --min-age "${BACKUP_REMOTE_KEEP_MONTHLY_DAYS}d" \
      --include "$BACKUP_NAME_PREFIX-*" 2>/dev/null || true   # monthly/ peut ne pas exister encore
  fi
else
  warn "BACKUP_LOCAL_ONLY=1 : rien n'a été envoyé hors du serveur"
fi

OK=1
ping_hc ""
log "OK $NAME ($SIZE)"
