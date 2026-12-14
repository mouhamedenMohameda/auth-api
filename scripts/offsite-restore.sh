#!/usr/bin/env bash
# Récupère une sauvegarde hors serveur (faite par offsite-backup.sh), la
# déchiffre, la vérifie et l'extrait dans un dossier. Ne touche JAMAIS à la
# base en service : il affiche ensuite les commandes pour la remettre en place.
#
# Marche sur le serveur ou sur ton ordinateur (il faut rclone, age, sqlite3,
# tar). La clé PRIVÉE age (age-key.txt) n'est normalement pas sur le serveur :
# copie-la seulement le temps de la restauration, ou restaure sur ton ordi.
#
# Usage :
#   bash offsite-restore.sh list
#   bash offsite-restore.sh latest  -i ~/age-key.txt [-o /tmp/restore]
#   bash offsite-restore.sh debloquemoi-20261214-033012Z.tar.gz.age -i ~/age-key.txt
#   bash offsite-restore.sh ./fichier-local.tar.gz.age -i ~/age-key.txt   # fichier déjà téléchargé
#
# Variables : BACKUP_RCLONE_REMOTE, BACKUP_RCLONE_CONFIG (lues aussi depuis
# /etc/offsite-backup.env si présent).

set -euo pipefail
umask 077

CONF="${OFFSITE_BACKUP_CONF:-/etc/offsite-backup.env}"
if [ -f "$CONF" ] && [ -r "$CONF" ]; then
  _ENV_BEFORE=$(export -p)   # les variables déjà exportées gardent la priorité
  set -a
  # shellcheck disable=SC1090
  . "$CONF"
  set +a
  eval "$_ENV_BEFORE"
fi

BACKUP_NAME_PREFIX="${BACKUP_NAME_PREFIX:-debloquemoi}"
REMOTE="${BACKUP_RCLONE_REMOTE%/}"
RCLONE=(rclone)
[ -n "${BACKUP_RCLONE_CONFIG:-}" ] && RCLONE+=(--config "$BACKUP_RCLONE_CONFIG")

die() { echo "[offsite-restore] ERREUR : $*" >&2; exit 1; }
usage() { sed -n '2,17p' "$0"; exit "${1:-0}"; }

[ $# -ge 1 ] || usage 1
WHAT="$1"; shift
IDENTITY=""
OUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    -i) IDENTITY="${2:-}"; shift 2 ;;
    -o) OUT="${2:-}"; shift 2 ;;
    -h|--help) usage 0 ;;
    *) die "argument inconnu : $1" ;;
  esac
done

list_remote() {
  [ -n "$REMOTE" ] || die "BACKUP_RCLONE_REMOTE vide"
  for sub in daily monthly; do
    echo "── $REMOTE/$sub"
    "${RCLONE[@]}" lsf "$REMOTE/$sub" --filter "- *.sha256" --filter "+ $BACKUP_NAME_PREFIX-*" --filter "- *" 2>/dev/null | sort || true
  done
}

if [ "$WHAT" = "list" ]; then list_remote; exit 0; fi

OUT="${OUT:-$(mktemp -d "${TMPDIR:-/tmp}/offsite-restore.XXXXXX")}"
mkdir -p "$OUT"
DL="$OUT/download"
mkdir -p "$DL"

if [ -f "$WHAT" ]; then
  # Fichier déjà local
  cp -p -- "$WHAT" "$DL/"
  [ -f "$WHAT.sha256" ] && cp -p -- "$WHAT.sha256" "$DL/"
  NAME=$(basename -- "$WHAT")
else
  [ -n "$REMOTE" ] || die "BACKUP_RCLONE_REMOTE vide"
  if [ "$WHAT" = "latest" ]; then
    NAME=$("${RCLONE[@]}" lsf "$REMOTE/daily" --filter "- *.sha256" --filter "+ $BACKUP_NAME_PREFIX-*" --filter "- *" | sort | tail -1)
    [ -n "$NAME" ] || die "aucune sauvegarde dans $REMOTE/daily"
    SRC="$REMOTE/daily"
  else
    NAME="$WHAT"
    if [ -n "$("${RCLONE[@]}" lsf "$REMOTE/daily" --include "$NAME" 2>/dev/null)" ]; then
      SRC="$REMOTE/daily"
    else
      SRC="$REMOTE/monthly"
    fi
  fi
  echo "→ Téléchargement de $SRC/$NAME"
  "${RCLONE[@]}" copyto "$SRC/$NAME" "$DL/$NAME"
  "${RCLONE[@]}" copyto "$SRC/$NAME.sha256" "$DL/$NAME.sha256" 2>/dev/null || true
fi

if [ -f "$DL/$NAME.sha256" ]; then
  (cd "$DL" && sha256sum -c "$NAME.sha256") || die "somme de contrôle KO : fichier abîmé"
else
  echo "(pas de .sha256 : contrôle d'intégrité du fichier sauté)"
fi

ARCHIVE="$DL/$NAME"
case "$NAME" in
  *.age)
    [ -n "$IDENTITY" ] || die "archive chiffrée : donne la clé privée avec -i age-key.txt"
    command -v age >/dev/null 2>&1 || die "outil manquant : age"
    age -d -i "$IDENTITY" -o "$DL/${NAME%.age}" "$ARCHIVE"
    ARCHIVE="$DL/${NAME%.age}"
    ;;
esac

EXTRACT="$OUT/contenu"
mkdir -p "$EXTRACT"
tar -C "$EXTRACT" -xzf "$ARCHIVE"

[ -f "$EXTRACT/auth-api.db" ] || die "auth-api.db absent de l'archive"
INTEGRITY=$(sqlite3 "$EXTRACT/auth-api.db" "PRAGMA integrity_check;")
[ "$INTEGRITY" = "ok" ] || die "intégrité de la base KO : $INTEGRITY"
if [ -f "$EXTRACT/MANIFEST.txt" ]; then
  (cd "$EXTRACT" && sed -n '/^--- sha256$/,$p' MANIFEST.txt | tail -n +2 | sha256sum -c --quiet) \
    || die "un fichier ne correspond pas au manifeste"
fi
USERS=$(sqlite3 "$EXTRACT/auth-api.db" "SELECT count(*) FROM users;" 2>/dev/null || echo "?")

TS=$(echo "$NAME" | sed -n "s/^$BACKUP_NAME_PREFIX-\([0-9]\{8\}-[0-9]\{6\}\)Z.*/\1/p")
echo
echo "✅ Sauvegarde vérifiée : $NAME ($USERS comptes)"
echo "   Extraite dans : $EXTRACT"
sed -n '1,/^--- sha256$/p' "$EXTRACT/MANIFEST.txt" 2>/dev/null | sed '$d' | sed 's/^/   /'
cat <<EOF

Pour remettre la base en service (sur le serveur, en root) :
  cp $EXTRACT/auth-api.db /opt/auth-api/data/backups/auth-api-${TS:-<horodatage>}.db
  bash /opt/auth-api/scripts/restore.sh ${TS:-<horodatage>}
  (restore.sh fait d'abord une copie de l'état actuel, arrête auth-api, remplace la base, redémarre)

Fichiers admin de rag-service : $EXTRACT/files/opt/rag-service/
Fichiers .env (si chiffré)     : $EXTRACT/env/
Pense à effacer $OUT quand tu as fini (il contient des données personnelles).
EOF
