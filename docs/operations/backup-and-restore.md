# Backup and restore

How to take a snapshot of the AI Briefing database, copy it off the device, and prove that it restores. The decisions are in [ADR-008](../adr/008-pi-operations-and-security.md) (storage, backup and recovery) and [ADR-002](../adr/002-persistence.md).

**A restore must succeed before the first real use, and again after any change to the backup method** (ADR-008). Until one has, there is no backup, only files.

Paths in this guide are placeholders. Substitute your own; do not commit real ones.

## What is backed up

One file: the SQLite database. It is the system of record and holds everything: sources' state, documents and observations, assessments, evidence, decisions, briefings, model-call records and comparison judgments.

Not backed up, because each can be recreated:

- **The export directory.** `ai-briefing briefing export` rewrites the current file from the database.
- **The configuration.** It is in the repository and in the image.
- **The API key and the environment file.** Keep those wherever you keep credentials. They are never part of a snapshot.

## What a snapshot contains, and why that matters

A snapshot holds stored article text and the model requests that quoted it, for as long as those are inside their retention. That text is private and was collected under each source's terms (ADR-010: "Backups contain the same private text and follow the same retention").

The database purges text when its retention ends. A copy made earlier would still hold it. So every snapshot has a **lifetime**, 14 days unless you say otherwise, and two rules keep a snapshot from ever holding text past its retention:

1. **A snapshot is written without any text that would expire during its lifetime.** Article text and model requests whose retention ends within the next 14 days, plus one day's margin, are left out of the copy. The live database keeps them until their own deadline.
2. **A snapshot is deleted when its lifetime ends.** The expiry is fixed when the snapshot is made and is part of its file name. Each time the command runs it removes its own snapshots whose expiry has come. A later run with a longer lifetime never extends an earlier snapshot.

**You must apply rule 2 wherever you copy a snapshot.** The command cannot reach the off-device destination. Delete each copy there by the expiry in its name: a lifecycle rule on a bucket set to the lifetime you use, or a dated clean-up on another machine. A copy kept past the expiry in its name holds text past its retention.

The one-day margin in rule 1 is there because an expired snapshot is removed by the next nightly run, not at the instant it expires. If the nightly run stops, expired snapshots stay until it runs again; `ls` on the snapshot directory shows each one's expiry.

What this costs: after a restore, article text that was within 14 days of expiry is gone. Its hash, the document's metadata, the stored quotations and every assessment remain, exactly as after the ordinary purge.

Also:

- **Encrypt a snapshot before it leaves the device.**
- **After any restore, run `ai-briefing retention purge`**, so anything whose retention ended since the snapshot was made is removed at once.
- Never commit a snapshot, and never put one in the export directory.

## Take a snapshot

```sh
ai-briefing backup --to /srv/ai-briefing/backup
```

What it does:

1. Takes the job lock, so no job is part-way through writing. If a job is running it refuses and exits 1; run it again later.
2. Removes the snapshots it wrote in that directory whose own expiry has come, and any working files left by an earlier run that was interrupted. This happens first, so it still happens when the disk is too full to make a new snapshot. It never removes any other file.
3. Copies a consistent view of the database with SQLite's online backup. This is safe in WAL mode and while something is reading.
4. Removes from the copy the text that would expire during the snapshot's lifetime, and rebuilds the file so that text is not left in unused pages.
5. Checks the copy: `PRAGMA integrity_check`, and that it is at this version's schema revision.
6. Only then renames it into place as `ai_briefing-<taken>-until-<expires>.sqlite3`, both times in UTC. A failed backup leaves nothing behind.
7. Prints one line of JSON: the snapshot's path, size, SHA-256, schema revision, the lifetime in days, how much was left out, and the names it removed.

`--keep-days N` sets the lifetime of the snapshot being made (default 14). A shorter lifetime leaves less out of each snapshot and gives fewer nights to go back to. Changing it affects new snapshots only.

The snapshot needs free space in the snapshot directory of about twice the database's size while it is being written.

Use one snapshot directory per database, and put nothing else there whose name begins `.ai_briefing-`.

The live database is only read. The snapshot is a single ordinary file with no `-wal` or `-shm` companion.

The snapshot directory must not be the database's own directory, and should be on a different disk from the database where possible. It is still on the same machine: this step alone is not a backup.

To check any snapshot later, wherever it is:

```sh
ai-briefing backup verify /path/to/ai_briefing-20261201T031500Z-until-20261215T031500Z.sqlite3
```

It exits 0 and prints the same facts if the file is whole and at this version's schema, and exits 1 with the reason if not. It never changes the file.

## Copy it off the device

ADR-008 requires a nightly copy on a different device. The Pi's own disk and its MinIO do not count. Which destination to use is the owner's decision (open question Q2). The container is given no credentials for the destination: the copy is a host command, run after the snapshot.

Encrypt first. With [age](https://github.com/FiloSottile/age), encrypting to a public key means the Pi never holds a key that can read old backups:

```sh
# Once, on a machine that is not the Pi: make a key pair and keep the private key safe.
age-keygen -o ai-briefing-backup.key        # prints the public key, "age1..."

# Nightly, on the Pi, after the snapshot:
snapshot=/srv/ai-briefing/backup/ai_briefing-20261201T031500Z-until-20261215T031500Z.sqlite3
age -r "age1...the public key..." -o "$snapshot.age" "$snapshot"
```

Then copy the `.age` file. Two common destinations:

```sh
# Another always-on machine, over SSH:
rsync -a --ignore-existing /srv/ai-briefing/backup/*.age backup-host:/srv/backups/ai-briefing/

# An object-storage bucket, with rclone already configured for it:
rclone copy --include "*.age" /srv/ai-briefing/backup remote:bucket/ai-briefing
```

These are examples. Check each tool's own documentation for your versions.

**Set the destination to delete each copy by the expiry in its name** (14 days after it was taken, by default): a lifecycle rule on a bucket, or a dated clean-up on the other machine. This is required, not housekeeping; see "What a snapshot contains". Remove local `.age` files once they are copied: the backup command removes only its own `.sqlite3` snapshots.

Schedule the snapshot and the copy nightly, at a time when no job runs. The [deployment guide](deployment.md) gives the timer unit and where to add the copy.

## Restore

Restoring is a procedure, not a command, on purpose: nothing in `ai-briefing` ever overwrites the live database.

1. **Stop the timers** so no job starts part-way through.
2. **Fetch the snapshot** from the off-device destination and decrypt it:

   ```sh
   age -d -i ai-briefing-backup.key -o ai_briefing-20261201T031500Z-until-20261215T031500Z.sqlite3 ai_briefing-20261201T031500Z-until-20261215T031500Z.sqlite3.age
   ```

3. **Check it:**

   ```sh
   ai-briefing backup verify ai_briefing-20261201T031500Z-until-20261215T031500Z.sqlite3
   ```

   If it reports another schema revision, the snapshot was made by a different version. Restore it with that version, then upgrade with `ai-briefing db upgrade`.

4. **Put it in an empty data directory** under the database's file name. If you are replacing a damaged database, move the old directory aside first; do not copy over it, and do not leave old `-wal` or `-shm` files beside the restored file.

   ```sh
   mkdir /srv/ai-briefing/data-restored
   cp ai_briefing-20261201T031500Z-until-20261215T031500Z.sqlite3 /srv/ai-briefing/data-restored/ai_briefing.sqlite3
   ```

5. **Run `doctor`** against it:

   ```sh
   ai-briefing doctor --database /srv/ai-briefing/data-restored/ai_briefing.sqlite3
   ```

   The `database` and `data directory` lines must be `ok`. Sources will show as stale and the export as missing or stale; that is expected for an old snapshot.

6. **Apply retention:** `ai-briefing retention purge --database <the restored file>`.
7. **Point the deployment at the restored directory**, delete the decrypted snapshot, and start the timers. The next run collects what was missed. Days between the snapshot and the restore have no briefing; they are not recreated.

## The restore test

Do this once before first real use, and after any change to the backup method. It needs no downtime: steps 2 to 5 above, into a scratch directory, without touching the live data directory or the timers.

It has passed when a snapshot **fetched back from the off-device destination** verifies and `doctor` reports `ok` for `database` on the restored copy. Record the date and the snapshot's SHA-256 in your operations notes. A snapshot that was only ever checked on the Pi has not been tested.

## What is not covered

- The MLflow server's data, which belongs to the Home System.
- Point-in-time recovery. A restore goes back to the last nightly snapshot.
