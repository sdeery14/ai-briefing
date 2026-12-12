# Deployment

How to install AI Briefing on a Linux host with Docker and systemd, schedule it, upgrade it, roll it back and stop it. Every step is done by hand: nothing in this repository deploys anything. The decisions are in [ADR-008](../adr/008-pi-operations-and-security.md) and [ADR-015](../adr/015-deploy-before-the-comparison-completes.md).

Paths, names and the time zone in this guide are placeholders. Substitute your own; do not commit real ones.

What gets installed:

| What | Where on the host | From |
|---|---|---|
| The Compose project | `/etc/ai-briefing/compose.yaml` | [`deploy/compose.yaml`](../../deploy/compose.yaml) |
| The environment file, with the API key | `/etc/ai-briefing/ai-briefing.env` | [`deploy/ai-briefing.env.example`](../../deploy/ai-briefing.env.example) |
| Three services and three timers | `/etc/systemd/system/` | [`deploy/systemd/`](../../deploy/systemd) |
| Four directories you choose | data, export, feedback, snapshots | you create them |

Nothing stays running. Each job is one container that starts, does its work and is removed.

## 1. Before you start

Deployment does not proceed until all of these are true (ADR-008, "Preconditions for deployment"):

1. **The host is recorded:** operating system, architecture and Docker version (milestone step 0.11).

   ```sh
   uname -m                  # expect aarch64 on a Pi; the published image is linux/arm64 only
   docker --version
   docker compose version    # Compose v2 is required
   flock --version           # util-linux 2.31 or later
   timedatectl show -p Timezone --value
   ```

2. **The data directory is on reliable storage, not the boot microSD** (open question Q1). `ai-briefing doctor` runs inside the container and cannot see this, so check it on the host:

   ```sh
   findmnt -no SOURCE,FSTYPE -T /srv/ai-briefing/data
   lsblk -o NAME,TRAN,MODEL,SIZE
   ```

   A source beginning `/dev/mmcblk` is the microSD: stop. A USB SSD shows as `/dev/sd…` with `usb` in the `TRAN` column.

3. **The host has headroom:** free memory and CPU load over a normal day (0.11). A job is limited to 512 MB and one CPU.
4. **An off-device backup destination is chosen** (Q2), and you have read [backup and restore](backup-and-restore.md). The restore test in step 9 below must succeed before you rely on the briefing.

Tracing is off in this version, so MLflow compatibility (0.12) is not needed yet.

## 2. Create the directories

Four directories. The container runs as user id 10001, which need not exist on the host.

```sh
sudo mkdir -p /srv/ai-briefing/data /srv/ai-briefing/export /srv/ai-briefing/feedback
sudo mkdir -p /mnt/other-disk/ai-briefing-snapshots
sudo chown 10001:10001 /srv/ai-briefing/data /srv/ai-briefing/export /mnt/other-disk/ai-briefing-snapshots
sudo chmod 700 /srv/ai-briefing/data /mnt/other-disk/ai-briefing-snapshots
sudo chmod 755 /srv/ai-briefing/export /srv/ai-briefing/feedback
```

| Directory | AI Briefing | The consumer (Home Assistant) | Notes |
|---|---|---|---|
| data | read-write | no access | Holds the database and private article text. Mode 700. |
| export | read-write | mounts it **read-only** | Holds one file, the current briefing. |
| feedback | read-only | writes it | Owned by whichever user the consumer writes as. The daily run reads new feedback events from it ([consumer guide](../integration/home-assistant-consumer.md#feedback)); it stays empty until the consumer's feedback page exists. |
| snapshots | read-write (backup job only) | no access | Not inside the data directory; on a different disk where possible. |

## 3. Install the Compose file and the environment file

From a checkout of this repository at the commit you are deploying:

```sh
sudo install -d -m 755 /etc/ai-briefing
sudo install -m 644 deploy/compose.yaml /etc/ai-briefing/compose.yaml
sudo install -m 600 -o root -g root deploy/ai-briefing.env.example /etc/ai-briefing/ai-briefing.env
sudoedit /etc/ai-briefing/ai-briefing.env
```

Replace every `<placeholder>`:

| Variable | Value |
|---|---|
| `AI_BRIEFING_IMAGE_TAG` | The full commit hash of the image to run (step 4). Never `latest`. |
| `ANTHROPIC_API_KEY` | The model provider's key. |
| `AI_BRIEFING_TIMEZONE` | The host's time zone as an IANA name: the output of `timedatectl show -p Timezone --value`. The timers fire in host local time and the briefing's day is counted in this zone, so they must agree. |
| `HOST_DATA_DIR`, `HOST_EXPORT_DIR`, `HOST_FEEDBACK_DIR`, `HOST_BACKUP_DIR` | The four directories from step 2, as absolute paths. |

The file holds the key. Check it stays `-rw------- root root`:

```sh
sudo stat -c '%A %U %G' /etc/ai-briefing/ai-briefing.env
```

Anyone who can run `docker` on the host can read the key from a running job; that is true of any container given a secret.

The commands below are long, so define a shorthand for this shell session:

```sh
briefing() { sudo docker compose --file /etc/ai-briefing/compose.yaml --env-file /etc/ai-briefing/ai-briefing.env "$@"; }
```

Check the file is complete. This prints the project with your values filled in, **including the key**, so do not paste its output anywhere:

```sh
briefing config --quiet && echo complete
```

Expect `complete`. A missing value is named in the error.

## 4. Pull a pinned image

CI builds the image for `linux/arm64` on every merge to `main` and tags it with that commit's full hash. Choose a commit on `main` whose "Image" workflow run is green, put its hash in `AI_BRIEFING_IMAGE_TAG`, and pull:

```sh
briefing pull
briefing run --rm ai-briefing --version
```

Expect the pull to finish and the version to print. If the pull is refused, the package is private: make it public in the repository's package settings, or run `sudo docker login ghcr.io` with a token that has only `read:packages`.

## 5. Create the database

```sh
briefing run --rm ai-briefing db upgrade
```

Expect `upgraded from empty to <revision>`. Running it again changes nothing.

## 6. Check the host

```sh
briefing run --rm ai-briefing doctor
```

Expect every line to be `ok` except `export`, which warns that there is no export file yet. In particular: `api key`, `time zone`, `database`, `data directory`, `export directory` and `feedback directory`. `doctor` exits 1 if anything fails. It makes no model call and costs nothing.

## 7. The first run, by hand

This is the first step that calls the model provider and spends money. One day is bounded by the daily allowance `doctor` printed on its `budget` line.

```sh
briefing run --rm ai-briefing run
```

It collects, assesses, composes, exports and purges, and ends its output with one line of JSON. Expect `"ok": true` and a `briefing_status`. Then:

```sh
ls -l /srv/ai-briefing/export
briefing run --rm ai-briefing doctor
briefing run --rm ai-briefing budget status
```

Expect one briefing file in the export directory, `doctor`'s `export` line now `ok`, and the day's spend. Running `run` again the same day does nothing and spends nothing.

If `"ok"` is `false`, the output names the stage that failed and the exit status is 2. Running it again finishes what is left.

## 8. Install and enable the timers

```sh
sudo install -m 644 deploy/systemd/ai-briefing-*.service deploy/systemd/ai-briefing-*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/ai-briefing-*.service /etc/systemd/system/ai-briefing-*.timer
sudo systemctl enable --now ai-briefing-collect.timer ai-briefing-run.timer ai-briefing-backup.timer
systemctl list-timers 'ai-briefing-*'
```

Expect `verify` to print nothing and three timers with their next times:

| Timer | When (host local time) | What it runs |
|---|---|---|
| `ai-briefing-collect.timer` | 01:30, 04:30, 07:30 and every three hours | `collect` |
| `ai-briefing-run.timer` | 06:15, 06:30, 06:45 | `run`: the whole morning. The two repeats do nothing when the day is complete and finish it when it is not. |
| `ai-briefing-backup.timer` | 03:15 | `backup --to` the snapshot directory |

The consumer sends at 07:00 and reads whatever export is current then.

**Jobs never overlap.** Each unit takes a host lock before it starts a container. What happens when another job holds it:

- `collect` does not start. The journal says `flock: failed to get lock`, the unit exits 75 and systemd counts that as success, a clean skip. The next collection, or the morning run, fetches the same items.
- `run` waits up to 10 minutes, then fails. It is never skipped, so a morning run caught up after downtime is not lost to a collection that started beside it.
- `backup` waits up to 15 minutes, then fails, because a night without a snapshot should be noticed.

The morning run's own repeats cannot overlap: systemd does not start a service that is still running. The application has its own lock on the database as well, so a job you start by hand while a timer's job is running is refused with exit 1.

**Missed runs.** The timers are persistent: if the host was off at the scheduled time, each job runs once at the next boot. They may all start together then; the lock puts them in turn.

### Reading the journal

```sh
journalctl -u ai-briefing-run.service --since today
journalctl -u 'ai-briefing-*' --since yesterday
systemctl list-units --failed 'ai-briefing-*'
```

Each run writes structured JSON log lines and ends with one summary line: for `run`, the day, `ok`, the briefing's status and the counts for each stage. A failed stage makes the unit fail (exit 2), and the next scheduled run tries again.

To start a job now instead of waiting: `sudo systemctl start ai-briefing-collect.service`.

## 9. Backup, the off-device copy and the restore test

The backup timer writes a snapshot to the snapshot directory each night and removes its own expired ones. That is on the same machine, so it is not yet a backup. Following [backup and restore](backup-and-restore.md):

1. **Add the off-device copy** as a host step after the snapshot. The container is given no credentials for the destination. A drop-in keeps your command out of the repository's unit file:

   ```sh
   sudo systemctl edit ai-briefing-backup.service
   ```

   ```ini
   [Service]
   ExecStartPost=/usr/local/bin/ai-briefing-offsite
   ```

   where `/usr/local/bin/ai-briefing-offsite` is your own script that encrypts the newest snapshot and copies it (the guide has examples). If it fails, the unit fails and shows in `systemctl list-units --failed`.

2. **Set the destination to delete each copy by the expiry in its file name.** This is required: see "What a snapshot contains" in the backup guide.
3. **Do the restore test** from the off-device copy, as the backup guide describes, before you rely on the briefing. ADR-008 requires it before first real use and after any change to the backup method.

## 10. Connect the consumer

The consumer's side is described in [the Home Assistant consumer guide](../integration/home-assistant-consumer.md): mount the export directory read-only, apply the acceptance rule, render the briefing. That work is in the consumer's own repository, not this one.

## The baseline digest, for the blind comparison

The comparison in ADR-015 needs two briefings a day: the pipeline's, and a baseline digest made by one prompt over the same items. `run` makes the baseline as well when `AI_BRIEFING_BASELINE=1` is set in the container's environment. It is off by default.

- The baseline is a stage after the export and before the purge, so it never delays the file the consumer reads.
- It costs one more model call a day, inside the same budget. If the budget refuses it or the call fails, the run carries on and its exit status is unchanged; the next run that day tries again.
- A day has one baseline. Running again does not make a second.
- It is not printed or logged, so reading the journal does not spoil the comparison. `ai-briefing compare` stays a command you run by hand.

To make it for one run by hand:

```sh
briefing run --rm -e AI_BRIEFING_BASELINE=1 ai-briefing run
```

The scheduled run does not make it yet: `deploy/compose.yaml` passes the container only the settings it names, and this one is not among them. Adding it is a change to the Compose file. Until then, `briefing run --rm ai-briefing baseline generate` after the morning run does the same thing.

## Upgrading to a new image

1. Read what changed between the two commits, in particular anything under `migrations/` and `config/`.
2. Take a snapshot first, and note its name: `sudo systemctl start ai-briefing-backup.service`.
3. Stop the timers: `sudo systemctl stop 'ai-briefing-*.timer'`. Wait for any running job: `systemctl is-active 'ai-briefing-*.service'` should print `inactive` for each.
4. Change `AI_BRIEFING_IMAGE_TAG` in the environment file to the new commit, and note the old one.
5. If `deploy/compose.yaml` or the units changed between the two commits, install the new ones as in steps 3 and 8, then `sudo systemctl daemon-reload`.
6. Pull, migrate and check:

   ```sh
   briefing pull
   briefing run --rm ai-briefing db upgrade
   briefing run --rm ai-briefing doctor
   ```

7. Start the timers: `sudo systemctl start ai-briefing-collect.timer ai-briefing-run.timer ai-briefing-backup.timer`.

## Rolling back

1. Stop the timers, as above.
2. Put the previous commit back in `AI_BRIEFING_IMAGE_TAG`, and reinstall the previous Compose file and units if you changed them.
3. Run `briefing run --rm ai-briefing doctor`.
   - **`database` is `ok`:** the upgrade applied no migration. Start the timers; you are done.
   - **`database` reports another schema revision:** the upgrade migrated the database and the previous image cannot use it. There is no downgrade command. Restore the snapshot you took before upgrading, following "Restore" in the backup guide. What was collected since that snapshot is collected again where the sources still list it; briefings made since are lost.
4. Start the timers.

## Stopping everything

```sh
sudo systemctl disable --now ai-briefing-collect.timer ai-briefing-run.timer ai-briefing-backup.timer
systemctl is-active 'ai-briefing-*.service'
```

Nothing else is running once the services are inactive. The export file stays where it is; the consumer leaves the briefing out once the file is stale. To remove the installation, delete the six unit files and `/etc/ai-briefing`, run `sudo systemctl daemon-reload` and `sudo docker network rm ai-briefing_default`. The data, export and snapshot directories are yours to keep or delete; the data and snapshot directories hold private text.

## If something goes wrong

| What you see | What it means | What to do |
|---|---|---|
| `flock: failed to get lock`, `collect` succeeded | Another job was running; this collection was skipped | Nothing |
| `flock: failed to get lock`, `run` or `backup` failed | Another job held the lock for the whole wait | Find what is running (next row); then `sudo systemctl start` the unit |
| `another job holds ai_briefing.sqlite3.lock`, exit 1 | A job started outside the timers is still running, or a container outlived a unit that timed out | `sudo docker ps --filter name=ai-briefing`; wait for it or stop it. The next timer carries on. |
| `run` exits 2 | A stage failed; the summary names it | The 06:30 and 06:45 repeats retry. If it persists, read the journal. |
| `MissingApiKey` or a required-variable error | The environment file is incomplete | Step 3 |
| `is not at the current schema` | The image is newer than the database | `db upgrade` |
| Permission denied on `/data` or `/export` | The directory is not owned by id 10001 | Step 2 |
| A job is killed with exit 137 | It reached the memory limit | Tell the maintainer; do not raise the limit without measuring the host |

## Network access

For the host's firewall, if you restrict outbound traffic:

- **Outbound HTTPS (port 443)** to the hosts of the enabled sources and to the model provider's API. `briefing run --rm ai-briefing sources list` shows the sources; the endpoints are in `config/sources.yaml`. DNS is also needed.
- **No inbound connection.** The project publishes no port.
- **No LAN destination.** Tracing is off in this version, so the container needs to reach nothing on the local network. The fetcher itself refuses private, loopback and link-local addresses, after DNS resolution and on every redirect.
- **The backup job has no network at all.**
- The jobs use the project's own bridge network, `ai-briefing_default`, not the host's network and not another stack's. Docker's bridge does not by itself stop a container reaching the LAN; the application's own refusal does. If you want the host to enforce it as well, add a firewall rule for that bridge.

## What this guide does not do

- It does not install anything for you, and no agent or CI job has run any of it on your host.
- It does not set up the off-device destination or the consumer.
- It does not send alerts. A failed unit shows in `systemctl list-units --failed` and in the journal, and `doctor` reports stale sources, failed runs and a stale export. The consumer leaves the briefing out when the export is missing or stale.
