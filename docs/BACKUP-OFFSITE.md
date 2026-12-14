# Sauvegarde quotidienne hors serveur

`scripts/backup.sh` ne tourne qu'au déploiement, et ses copies restent sur le
même disque que la base. Si le serveur est perdu (panne disque, problème chez
l'hébergeur, piratage, erreur de commande), les comptes et les crédits sont
perdus avec lui.

`scripts/offsite-backup.sh` fait chaque nuit :

1. une copie cohérente de la base SQLite d'auth-api (`sqlite3 .backup`, sans
   arrêter le service), vérifiée par `PRAGMA integrity_check` ;
2. une copie des fichiers admin de rag-service qui ne sont pas dans git
   (`json_bac.json`, `cours.json`, `publications.json`, `notions_registry.json`) ;
3. une copie des fichiers `.env` des trois services ;
4. une archive `.tar.gz` **chiffrée avec age** (la clé privée n'est pas sur le
   serveur : même quelqu'un qui pirate le serveur ne peut pas relire les
   anciennes sauvegardes) ;
5. l'envoi de l'archive vers une destination rclone, avec vérification de la
   taille à l'arrivée ;
6. la rotation : 7 jours en local, 30 jours dans `daily/`, et la copie du 1er
   de chaque mois gardée 1 an dans `monthly/`.

Le script s'arrête avec une erreur (et prévient l'URL d'alerte si elle est
configurée) si la base est introuvable, si la copie est abîmée, si le
chiffrement n'est pas configuré ou si l'envoi échoue.

## Installation sur le serveur (en root)

### 1. Outils

```bash
apt update && apt install -y sqlite3 age rclone
```

(La version de rclone dans apt peut être ancienne mais suffit. Pour la
dernière : voir https://rclone.org/install/.)

### 2. Clé de chiffrement — sur TON ordinateur, pas sur le serveur

```bash
age-keygen -o age-key.txt
```

La commande affiche la clé publique (`age1...`). Garde `age-key.txt` en lieu
sûr **à deux endroits** (gestionnaire de mots de passe + clé USB, par
exemple). Sans elle, les sauvegardes sont illisibles.

### 3. Configuration

```bash
cd /opt/auth-api && git pull   # une fois la branche fusionnée
install -d -m 700 /etc/offsite-backup
install -m 600 deploy/offsite-backup.env.example /etc/offsite-backup.env
nano /etc/offsite-backup.env
```

À remplir : `BACKUP_AGE_RECIPIENT` (la clé publique `age1...`) et
`BACKUP_RCLONE_REMOTE` (voir l'étape 4).

### 4. Destination rclone

Toujours avec `rclone config --config /etc/offsite-backup/rclone.conf`
(interactif : les identifiants ne passent pas dans l'historique du shell).
Ensuite `chmod 600 /etc/offsite-backup/rclone.conf`.

**Backblaze B2**
- Sur backblaze.com : créer un bucket **privé** (ex. `debloquemoi-backups`),
  puis une *Application Key* limitée à ce bucket.
- `rclone config` → `n` (new) → nom `b2` → type `b2` → coller keyID et
  applicationKey.
- `BACKUP_RCLONE_REMOTE=b2:debloquemoi-backups/backups`

**Google Drive**
- `rclone config` → `n` → nom `gdrive` → type `drive` → scope
  `drive.file` (rclone ne voit que les fichiers qu'il a créés, pas le reste
  de ton Drive) → « Use auto config? » `n`.
- rclone affiche une commande `rclone authorize "drive" ...` : la lancer sur
  ton ordinateur (il faut rclone installé dessus), te connecter à Google
  dans le navigateur, puis coller le résultat dans le terminal du serveur.
- `BACKUP_RCLONE_REMOTE=gdrive:debloquemoi-backups`

**Cloudflare R2**
- Sur le tableau de bord Cloudflare : créer un bucket R2, puis un jeton API
  R2 « Object Read & Write » limité à ce bucket.
- `rclone config` → `n` → nom `r2` → type `s3` → provider `Cloudflare` →
  coller Access Key ID, Secret Access Key et l'endpoint
  `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`.
- `BACKUP_RCLONE_REMOTE=r2:debloquemoi-backups/backups`

Vérifier : `rclone --config /etc/offsite-backup/rclone.conf lsd <remote>:`

### 5. Premier essai

```bash
bash /opt/auth-api/scripts/offsite-backup.sh --dry-run   # rien n'est envoyé
bash /opt/auth-api/scripts/offsite-backup.sh             # vraie sauvegarde
bash /opt/auth-api/scripts/offsite-restore.sh list       # elle doit apparaître
```

### 6. Planification quotidienne

```bash
cp /opt/auth-api/deploy/systemd/offsite-backup.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now offsite-backup.timer
systemctl list-timers offsite-backup.timer     # prochaine exécution
journalctl -u offsite-backup.service -n 50     # journal de la dernière
```

### 7. Alerte si ça casse (conseillé)

Une sauvegarde qui échoue en silence ne sert à rien. Avec un service de ping
comme healthchecks.io (offre gratuite), créer un « check » quotidien et mettre
son URL dans `BACKUP_HEALTHCHECK_URL` : tu reçois un mail si aucune
sauvegarde réussie n'arrive dans la journée.

## Restaurer

À faire de préférence sur ton ordinateur (il faut `rclone`, `age`, `sqlite3`
et la même config rclone), ou sur le serveur en y copiant `age-key.txt`
juste le temps de la restauration.

```bash
bash offsite-restore.sh list
bash offsite-restore.sh latest -i ~/age-key.txt -o /tmp/restore
bash offsite-restore.sh debloquemoi-20261214-033012Z.tar.gz.age -i ~/age-key.txt
```

Le script télécharge, vérifie la somme de contrôle, déchiffre, vérifie la base
et chaque fichier du manifeste, puis affiche les commandes pour remettre la
base en service via `restore.sh` (qui garde une copie de l'état actuel avant
de remplacer). Il ne touche jamais à la base en service tout seul.

**Teste une restauration une fois par mois** : une sauvegarde jamais relue
n'est pas une sauvegarde.

## Serveur entièrement perdu

1. Nouveau serveur : installer auth-api, rag-service et le site comme dans
   leurs README.
2. `offsite-restore.sh latest -i age-key.txt -o /root/restore`
3. Remettre `env/opt/...` dans `/opt/...` (les `.env`), `files/opt/rag-service/*`
   dans `/opt/rag-service/`, et `auth-api.db` dans `/opt/auth-api/data/`.
4. Démarrer les services, puis réinstaller cette sauvegarde quotidienne.
