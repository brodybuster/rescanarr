# Roadrunner release verification and cutover

Roadrunner was inspected read-only during preparation. Docker Engine 29.10.2 and Compose 5.8.1 are present on x86-64. The existing worker and storage names are:

| Component | Roadrunner value |
| --- | --- |
| Upgrade worker | Container `rescanarr`, Compose service `rescanarr` in `/mnt/disk.appdata/arcane/projects/media_apps/compose.yaml` |
| Upgrade storage | `/mnt/disk.appdata/rescanarr` mounted at `/config`, dashboard port `9898` |
| Standalone Scanner | Container `radarr-library-scan`, Compose service `scanner` in `/mnt/disk.appdata/arcane/projects/radarr-library-scan/compose.yaml` |
| Scanner storage | Named volume `radarr-library-scan_scan-state` mounted at `/data`, plus the Scanner project’s `outcomes` directory |
| Scanner API settings | `https://radarr.slinknet.net` and `https://sabnzbd.slinknet.net`; native Radarr retry coordination enabled |
| Shared media network | `media_apps_default` |

Run the isolated check and the production cutover under their respective approvals. Leave the existing Arcane projects and containers in place. The unified service has its own Compose project and fresh appdata.

## Isolated Docker verification

After approval to run this check, transfer the reviewed local commit without pushing to GitHub. From the local repository:

```sh
commit=$(git rev-parse HEAD)
git archive "$commit" | ssh -o HostKeyAlias=roadrunner -o StrictHostKeyChecking=yes roadrunner.local '
  set -eu
  stage=$(mktemp -d)
  trap '\''rm -rf -- "$stage"'\'' EXIT
  tar -xf - -C "$stage"
  cd "$stage"
  python3 tests/docker_smoke.py
'
```

The build may retrieve its base image and Python dependencies. The test containers use a uniquely named internal network, temporary volumes, synthetic titles and dummy keys. They have no production mounts, network attachments or published ports. The harness removes its containers, volumes, network and image. Review its output before approving publication.

## Production cutover

After publication and separate deployment approval, enter Roadrunner with:

```sh
ssh -o HostKeyAlias=roadrunner -o StrictHostKeyChecking=yes roadrunner.local
```

Run the remaining snippets in the same shell. The first creates private release and backup folders. Load the approved Compose file from the reviewed release source. Verify the image exists before stopping either worker.

```sh
set -eu
umask 077
scanner_dir=/mnt/disk.appdata/arcane/projects/radarr-library-scan
data_dir=/mnt/disk.appdata/rescanarr-unified
project_dir=/mnt/disk.appdata/rescanarr-unified-project
image=ghcr.io/brodybuster/rescanarr:1.0.0
backup_root=/mnt/disk.appdata/rescanarr-unified-backups
install -d -m 700 "$data_dir" "$project_dir" "$backup_root"
backup=$(mktemp -d "$backup_root/cutover-XXXXXXXX")
test -z "$(ls -A "$data_dir")"
test ! -e "$project_dir/.env"
docker pull "$image"
docker run --rm --network none --entrypoint python "$image" -c \
  'import os; assert os.environ["APP_VERSION"] == "v1.0.0"'
```

From a second local terminal in the reviewed repository, copy only the tracked Compose file:

```sh
git show HEAD:docker-compose.yml | ssh -o HostKeyAlias=roadrunner -o StrictHostKeyChecking=yes \
  roadrunner.local 'umask 077; set -C; cat > /mnt/disk.appdata/rescanarr-unified-project/docker-compose.yml'
```

Back in the Roadrunner shell, verify that it is in place:

```sh
test -f "$project_dir/docker-compose.yml"
docker inspect --format '{{.Name}} {{.Image}} {{.State.Status}}' rescanarr radarr-library-scan
```

Stop both workers. Keep Radarr and SABnzbd running. In Radarr Queue and History, account for any work submitted by the old upgrade worker. Let it settle before enabling unified active execution. The Scanner’s outstanding attempts will be migrated.

```sh
docker stop --time 30 rescanarr radarr-library-scan
test "$(docker inspect -f '{{.State.Running}}' rescanarr)" = false
test "$(docker inspect -f '{{.State.Running}}' radarr-library-scan)" = false
scanner_image=$(docker inspect -f '{{.Image}}' radarr-library-scan)
docker image save -o "$backup/scanner-image.tar" "$scanner_image"
cp -a "$scanner_dir/outcomes" "$backup/outcomes"
install -d -m 700 "$backup/scanner-config"
for name in compose.yaml .env radarr.env sabnzbd.env; do
  test ! -f "$scanner_dir/$name" || install -m 600 "$scanner_dir/$name" "$backup/scanner-config/$name"
done
docker inspect -f '{{.Name}} {{.Image}}' rescanarr radarr-library-scan > "$backup/original-images.txt"
```

Use the retained Scanner image as an offline Python/SQLite utility. Its database volume is mounted read-only. The command copies the database and any journal files to scratch space, opens that copy, writes a consistent backup, then checks its integrity. This also works when the host has Python but lacks the SQLite CLI.

```sh
docker run --rm --interactive --network none --read-only --tmpfs /tmp \
  --mount type=volume,source=radarr-library-scan_scan-state,target=/source,readonly \
  --mount "type=bind,source=$backup,target=/backup" \
  --env "BACKUP_UID=$(id -u)" --env "BACKUP_GID=$(id -g)" \
  --entrypoint python "$scanner_image" - <<'PY'
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

os.umask(0o077)
source = Path("/source/scan.sqlite3")
target = Path("/backup/scan-backup.sqlite3")
if target.exists():
    raise SystemExit("The backup destination already exists")
with tempfile.TemporaryDirectory() as directory:
    work = Path(directory) / source.name
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = source.with_name(source.name + suffix)
        if path.is_file():
            shutil.copyfile(path, work.with_name(work.name + suffix))
    with closing(sqlite3.connect(work)) as db, closing(sqlite3.connect(target)) as backup:
        db.backup(backup)
        if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SystemExit("Scanner backup failed SQLite integrity_check")
os.chmod(target, 0o600)
os.chown(target, int(os.environ["BACKUP_UID"]), int(os.environ["BACKUP_GID"]))
PY

sha256sum "$backup/scan-backup.sqlite3" > "$backup/scan-backup.sha256"
```

Create the new private environment using the existing Scanner key files. The keys are passed to Compose through a file with mode 600 and are never printed. Use the same HTTPS API endpoints as the Scanner. The dashboard retains Roadrunner’s port `9898` when the old worker is stopped.

```sh
export scanner_dir data_dir project_dir image
python3 - <<'PY'
import os
import re
from pathlib import Path

scanner = Path(os.environ["scanner_dir"])
config = Path(os.environ["project_dir"]) / ".env"
keys = {}
for env_name, filename in (("RADARR_API_KEY", "radarr.env"), ("SABNZBD_API_KEY", "sabnzbd.env")):
    value = (scanner / filename).read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9]{32}", value):
        raise SystemExit(f"Check Scanner secret file {filename}")
    keys[env_name] = value
values = {
    "RESCANARR_IMAGE": os.environ["image"],
    "RESCANARR_APPDATA": os.environ["data_dir"],
    "RESCANARR_MODE": "recovery",
    "RESCANARR_EXECUTION": "preview",
    "RESCANARR_ALLOW_RADARR_RETRIES": "true",
    "MEDIA_NETWORK": "media_apps_default",
    "RADARR_URL": "https://radarr.slinknet.net",
    "SABNZBD_URL": "https://sabnzbd.slinknet.net",
    "PUID": str(os.getuid()),
    "PGID": str(os.getgid()),
    "TZ": "America/New_York",
    "RESCANARR_PORT_BINDING": "9898:9898",
    **keys,
}
with config.open("x") as stream:
    stream.writelines(f"{name}={value}\n" for name, value in values.items())
PY
```

Use an explicit project name and files for every subsequent Compose operation. Migrate, verify the source checksum and repeat the migration. The second result must say `"imported": false`. Each import validates the persisted records against the source before committing.

```sh
cd "$project_dir"
rr() {
  docker compose --project-name rescanarr-unified --env-file "$project_dir/.env" \
    -f "$project_dir/docker-compose.yml" "$@"
}
rr config --quiet
rr run --rm --no-deps -T \
  --volume "$backup/scan-backup.sqlite3:/migration/scan-backup.sqlite3:ro" \
  rescanarr python /app/cli.py recovery migrate --source /migration/scan-backup.sqlite3 \
  > "$backup/migration.json"
rr run --rm --no-deps -T \
  --volume "$backup/scan-backup.sqlite3:/migration/scan-backup.sqlite3:ro" \
  rescanarr python /app/cli.py recovery migrate --source /migration/scan-backup.sqlite3 \
  > "$backup/migration-rerun.json"
sha256sum --check "$backup/scan-backup.sha256"
rr run --rm --no-deps -T rescanarr python /app/cli.py recovery status
rr run --rm --no-deps -T rescanarr python /app/cli.py recovery report > "$backup/movies-before.csv"
rr run --rm --no-deps -T rescanarr python /app/cli.py recovery attempt-report > "$backup/attempts-before.csv"
rr run --rm --no-deps -T rescanarr python /app/cli.py recovery rebuild-nfos
rr up -d rescanarr
```

Open `http://roadrunner.local:9898/`. Validate the recovery pass ID, counts, NFOs and outstanding download IDs against the fresh backup. Save the baseline by querying the read-only API.

```sh
base=http://127.0.0.1:9898
curl --fail --silent --show-error "$base/api/v1/passes?mode=recovery" > "$backup/passes-before.json"
curl --fail --silent --show-error "$base/api/v1/diagnostics?mode=recovery" > "$backup/diagnostics-before.json"
```

After confirming the baseline and approval to resume recovery, change only the execution level and recreate the unified service:

```sh
sed -i 's/^RESCANARR_EXECUTION=preview$/RESCANARR_EXECUTION=active/' "$project_dir/.env"
grep -qx 'RESCANARR_EXECUTION=active' "$project_dir/.env"
rr config --quiet
rr up -d --force-recreate rescanarr
rr logs --tail=100 rescanarr

curl --fail --silent --show-error "$base/api/v1/passes?mode=recovery" > "$backup/passes-after.json"
curl --fail --silent --show-error "$base/api/v1/unsuccessful?mode=recovery&pass_id=1" > "$backup/needs-review.json"
rr exec -T rescanarr python /app/cli.py recovery attempt-report > "$backup/attempts-after.csv"
```

Compare the live export with the baseline. This checks the snapshot ID and size, verifies that prior attempt identity fields are retained, and detects any new attempt for a movie already marked successful at cutover.

```sh
BACKUP_DIR="$backup" python3 - <<'PY_COMPARE'
import csv
import json
import os
from pathlib import Path

directory = Path(os.environ["BACKUP_DIR"])

def rows(name):
    with (directory / name).open(newline="") as stream:
        return list(csv.DictReader(stream))

def passes(name):
    return json.loads((directory / name).read_text())["passes"]

before, after = passes("passes-before.json"), passes("passes-after.json")
assert [(p["pass_id"], p["total"]) for p in before] == [(p["pass_id"], p["total"]) for p in after]
old = {r["id"]: (r["movie_id"], r["release"], r["indexer"]) for r in rows("attempts-before.csv")}
new = {r["id"]: (r["movie_id"], r["release"], r["indexer"]) for r in rows("attempts-after.csv")}
assert old.items() <= new.items()
finished = {r["id"] for r in rows("movies-before.csv")
            if r["outcome"] in {"download_succeeded", "radarr_download_succeeded"}}
assert not any(new[key][0] in finished for key in new.keys() - old.keys())
print("Same recovery snapshot, all prior attempts retained, no new attempt for a recorded success.")
PY_COMPARE
```

Confirm the same pass ID and that the worker is reconciling the same in-flight download IDs. Compare any newly appended attempt against pending or eligible fallback work in the baseline. Previously completed movies should retain their attempt counts. Check the intended movie ID and download ID in Radarr History after the first new import. SABnzbd completion alone is insufficient. The dashboard’s **Pass reports** menu downloads full diagnostics. To inspect a specific Radarr movie, substitute its ID:

```sh
movie_id=1555
curl --fail --silent --show-error "$base/api/v1/movies/$movie_id/attempts?mode=recovery&pass_id=1"
```

Retain the stopped old containers, original images, Scanner volume, original outcome files and backup until the unified worker demonstrates successful live imports and you approve retirement.

## Roll back to the standalone Scanner

Stop the unified worker. Keep its database, reports and NFOs. Account for all post-cutover submissions, ambiguous grabs and completed imports in Radarr Queue and History. The Scanner’s old database predates those actions. Resume it only after reconciling the affected titles and establishing that it will not repeat their work.

```sh
rr stop -t 30 rescanarr
test "$(docker inspect -f '{{.State.Running}}' radarr-library-scan)" = false
rr run --rm --no-deps -T rescanarr python /app/cli.py recovery attempt-report > "$backup/attempts-rollback.csv"
rr run --rm --no-deps -T rescanarr python /app/cli.py diagnostics --mode recovery > "$backup/diagnostics-rollback.json"
```

Once the post-cutover work is accounted for, restart the preserved Scanner container from its existing image and volume. Leave the old upgrade worker stopped while the Scanner is active.

```sh
docker start radarr-library-scan
docker logs --tail=75 radarr-library-scan
```

If the old Scanner cannot safely resume from its saved state, leave both workers stopped for operator review. Restoring a container cannot undo media replacements already imported by Radarr.
