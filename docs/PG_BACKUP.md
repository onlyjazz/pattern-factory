# PostgreSQL backup runbook

Daily `pg_dump` of the local development database, written to iCloud Drive.

## What runs

```
# crontab -l
0 12 * * * /Users/dl/bin/db-backup
```

`bin/db-backup` in this repository is the source of truth. `~/bin/db-backup` is
the installed copy. To install an update:

```bash
cp bin/db-backup ~/bin/db-backup && chmod +x ~/bin/db-backup
```

## Where things live

- **Staged dump:** `~/Library/Application Support/pg-backup/`
- **Final backup:** `~/Library/Mobile Documents/com~apple~CloudDocs/PostgreSQL Backups/`
- **Retention manifest:** `~/Library/Application Support/pg-backup/index.txt`
- **Log:** `~/Library/Logs/pg-backup.log`

The script dumps into the staging directory first, verifies the archive, and only
then moves it into iCloud. A failure at any point leaves the staged copy in place,
so a backup is never lost to a failed move.

## The TCC constraint on the iCloud directory

`~/Library/Mobile Documents` is protected by macOS privacy controls (TCC), and
`cron` holds only partial access to it. Measured under cron on 2026-12-10:

```
create: OK                                stat: OK
remove, a file cron itself wrote:         OK
remove, a file another process wrote:     FAILED
list: FAILED   find: FAILED   glob: FAILED   read: FAILED
```

Two rules follow, and both were verified by experiment:

1. **cron cannot enumerate or read the directory.** `find`, `ls`, globbing and
   reading file contents all fail with `Operation not permitted`.
2. **cron can delete files that cron wrote, but not files another process
   wrote.** Retention therefore works for the normal case — every backup is
   written by cron and pruned by a later cron run — but it cannot remove a
   backup written by a manual `./bin/db-backup` run, nor a legacy file from
   before the manifest existed.

Three consequences shaped this script:

1. **The dump is staged elsewhere first.** Anything that needs to read or
   re-check the file happens outside the protected path.
2. **Retention uses a manifest, not `find`.** The script keeps a local list of
   the filenames it has written and prunes them by explicit path, so enumerating
   iCloud is never required.
3. **Unprunable entries are reported, not silently dropped.** Each run logs a
   warning naming the file and leaves it in the manifest, so storage leaked this
   way is visible rather than invisible.

**No Full Disk Access grant is needed for the job to work.** Grant it only if you
want cron to also prune files it did not write — manual-run backups and legacy
files. System Settings → Privacy & Security → Full Disk Access → add
`/usr/sbin/cron`. Note that the grant is broad: it gives cron access to every
protected location, not just this directory, so prefer the manual cleanup below
unless you need it.

## How retention works

`index.txt` lists every backup filename the script has written. On each run it:

1. Walks the manifest.
2. Drops entries whose file is already gone (`already-gone`).
3. `stat`s each remaining path and `rm`s it if older than 14 days (`pruned`).
4. For anything expired that it is not permitted to delete, logs a warning and
   keeps the entry (`unprunable`). See the TCC rules above for why that happens.
5. Rewrites the manifest with what it kept.

The run summary reports all four counts, so a storage leak cannot pass unnoticed:

```
retention: kept 5, pruned 0, already-gone 0, unprunable 0 (window 14d)
```

If the manifest is missing, the script recreates it. From a terminal (which holds
Full Disk Access) it seeds itself from the current directory contents; under cron
it starts empty, so only backups written from then on are tracked.

**Backups written before the manifest existed are not tracked, and a backup
written by a manual run can never be pruned by cron** (see the TCC rules above).
Clean those up by hand from a terminal, which does hold Full Disk Access:

```bash
cd ~/Library/Mobile\ Documents/com~apple~CloudDocs/PostgreSQL\ Backups
ls -l                                      # review first
rm pattern-factory-*.sql.gz                # 20-byte files from the old scheme
rm pattern-factory-3-Wednesday.sql         # leftovers from the old scheme
```

Run the script from cron in normal operation. Running `./bin/db-backup` by hand
works, but produces a backup that cron will later report as unprunable.

## Verifying the job

```bash
crontab -l                                  # schedule is present
tail -20 ~/Library/Logs/pg-backup.log       # most recent run
ls -lt ~/Library/Mobile\ Documents/com~apple~CloudDocs/PostgreSQL\ Backups/
cat ~/Library/Application\ Support/pg-backup/index.txt
```

A healthy run logs, in order:

```
--- backup started ---
pg_dump -d pattern-factory -Fc -f <staged path>
verified archive: <N> bytes
OK: <icloud path> (<N> bytes)
retention: kept <n>, pruned <n>, already-gone <n>, unprunable <n> (window 14d)
--- backup finished ---
```

## Reading failures

Failures are appended to the log and the script exits non-zero. cron also mails
stdout/stderr to `/var/mail/$USER`, which nobody reads — check the log file.

- `pg_dump not found on PATH` — the Homebrew path in the script no longer
  matches the installed PostgreSQL version.
- `PostgreSQL is not accepting connections` — the local server is not running;
  no backup is attempted rather than writing an empty file.
- `pg_restore --list could not read the dump` — the archive is corrupt; the
  staged file is deleted and nothing is moved into iCloud.
- `dump is only <N> bytes` — a suspiciously small dump; the file is refused.
- `could not move the dump into iCloud` — the staged copy is kept and the next
  run retries. Check the iCloud path still exists.
- `cannot delete <file>: cron did not write it` — an expired backup that cron is
  not permitted to remove, because a manual run or the legacy scheme created it.
  Delete it from a terminal, or grant Full Disk Access to `/usr/sbin/cron`. The
  entry stays in the manifest and is retried on the next run.

## Restoring

`bin/db-restore` restores a single table from the most recent backup.

```bash
./bin/db-restore --list
./bin/db-restore -t public.patterns
```

It truncates and reloads in one transaction, so a failed restore rolls back and
leaves the table untouched. It deliberately does **not** use `CASCADE`: if other
tables reference the target, Postgres refuses the truncate and names them rather
than silently emptying them.

## A note on cron and sleep

cron drops a scheduled run when the machine is asleep; it does not defer it. At
12:00 the laptop is usually awake, which is why that time was chosen. If a run is
ever skipped, it is skipped entirely — the log simply has no entry for that day.

A launchd agent with `StartCalendarInterval` would instead fire the missed run on
wake. That is the alternative if midday stops being reliable.
