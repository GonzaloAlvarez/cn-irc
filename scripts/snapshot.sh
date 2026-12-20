#!/usr/bin/env bash
# cn-irc/scripts/snapshot.sh — online snapshot of Lurker's SQLite database
# (installed as a 6-hourly cron job by amun-docker from resiliency.yml; also
# fine by hand). It is the rollback point for the floating image and the only
# thing offen ships off-site — never the live database file.
#
# The image carries no `sqlite3` CLI (upstream's documented `.backup` command
# does not exist in it), so the copy is taken with the app's own
# better-sqlite3 from INSIDE the lurker container, as its UID (1024):
#   ./data/snapshots/lurker-<UTC>.db       7 newest kept (SNAPSHOT_KEEP)
#   ./data/snapshots/lurker-<UTC>.version  the app version that wrote it — the
#                                          tag to pin for a rollback, because
#                                          Watchtower --cleanup deletes the
#                                          previous image
#   ./data/offsite/lurker.db (+ .version)  the newest one, for the weekly offen
#                                          archive (one copy off-site, not seven)
# Each snapshot passes PRAGMA integrity_check before it replaces anything.
# Writes irc_snapshot_* to ./textfile for node-exporter (alert IrcSnapshotStale).
set -euo pipefail
cd "$(dirname "$0")/.."

P="${CN_IRC_PROJECT:-cn-irc}"
TF="${CN_IRC_TEXTFILE_DIR:-textfile}"
KEEP="${SNAPSHOT_KEEP:-7}"
log() { printf '%s [snapshot] %s\n' "$(date -Is)" "$*"; logger -t cn-irc-snapshot -- "$*" 2>/dev/null || true; }

if ! docker compose -p "$P" ps --status running --services 2>/dev/null | grep -qx lurker; then
  log "lurker is not running — skipping (the boot unit / reconciler will bring it back)"
  exit 0
fi

ts="$(date -u +%Y%m%dT%H%M%SZ)"
start=$(date +%s)
if out="$(docker compose -p "$P" exec -T -e SNAP_TS="$ts" -e SNAP_KEEP="$KEEP" lurker node - <<'JS'
const D = require("better-sqlite3"), fs = require("fs"), path = require("path");
const dir = "/app/data/snapshots", off = "/app/data/offsite";
const keep = Math.max(1, Number(process.env.SNAP_KEEP) || 7);
const out = path.join(dir, "lurker-" + process.env.SNAP_TS + ".db"), tmp = out + ".tmp";
const version = require("/app/package.json").version;
fs.mkdirSync(dir, { recursive: true });
fs.mkdirSync(off, { recursive: true });
// leftovers of an interrupted run (or of SQLite's -wal/-shm beside a temp copy)
const sweep = () => {
  for (const f of fs.readdirSync(dir)) if (/\.tmp(-wal|-shm)?$/.test(f)) fs.rmSync(path.join(dir, f), { force: true });
};
sweep();
const src = new D(process.env.DATABASE_PATH, { readonly: true, fileMustExist: true });
src.backup(tmp).then(() => {
  src.close();
  // The copy inherits WAL mode; fold it into ONE self-contained file (no
  // -wal/-shm needed to restore it), then check it.
  const chk = new D(tmp);
  chk.pragma("journal_mode = DELETE");
  const ok = chk.pragma("integrity_check", { simple: true });
  chk.close();
  if (ok !== "ok") throw new Error("integrity_check: " + ok);
  fs.renameSync(tmp, out);
  sweep();
  fs.writeFileSync(out.replace(/\.db$/, ".version"), version + "\n");
  const latest = path.join(off, "lurker.db");
  fs.copyFileSync(out, latest + ".tmp");
  fs.renameSync(latest + ".tmp", latest);
  fs.writeFileSync(path.join(off, "lurker.version"), version + "\n");
  const snaps = fs.readdirSync(dir).filter((f) => /^lurker-.*\.db$/.test(f)).sort();
  for (const f of snaps.slice(0, Math.max(0, snaps.length - keep))) {
    fs.rmSync(path.join(dir, f), { force: true });
    fs.rmSync(path.join(dir, f.replace(/\.db$/, ".version")), { force: true });
  }
  console.log(["OK", out, fs.statSync(out).size, version, Math.min(snaps.length, keep)].join(" "));
}).catch((e) => {
  console.error(e);
  try { sweep(); } catch {}
  process.exit(1);
});
JS
)"; then
  end=$(date +%s)
  read -r _ok file bytes version kept <<<"$(grep '^OK ' <<<"$out" | tail -1)"
  mkdir -p "$TF"
  {
    echo "# HELP irc_snapshot_last_success_timestamp_seconds Unix time of the last successful SQLite snapshot."
    echo "# TYPE irc_snapshot_last_success_timestamp_seconds gauge"
    echo "irc_snapshot_last_success_timestamp_seconds $end"
    echo "# HELP irc_snapshot_bytes Size of the last snapshot."
    echo "# TYPE irc_snapshot_bytes gauge"
    echo "irc_snapshot_bytes ${bytes:-0}"
    echo "# HELP irc_snapshot_duration_seconds Duration of the last successful snapshot."
    echo "# TYPE irc_snapshot_duration_seconds gauge"
    echo "irc_snapshot_duration_seconds $((end - start))"
  } > "$TF"/.irc_snapshot.prom.tmp
  mv "$TF"/.irc_snapshot.prom.tmp "$TF"/irc_snapshot.prom
  chmod 0644 "$TF"/irc_snapshot.prom
  log "done in $((end - start))s: ${file:-?} (${bytes:-?} bytes, Lurker ${version:-?}, ${kept:-?} kept)"
else
  log "snapshot FAILED (docker compose -p $P logs lurker; the previous snapshots are untouched)"
  exit 1
fi
