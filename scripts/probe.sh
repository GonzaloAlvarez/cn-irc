#!/usr/bin/env bash
# cn-irc/scripts/probe.sh — irc_* textfile metrics for node-exporter (installed
# as a 10-minute cron job by amun-docker from resiliency.yml; fine by hand).
# They feed the alert group `cn-irc` and the dashboard "IRC (cn-irc)" on the
# VPS Grafana (grafana/build-dashboard.py).
#
# Everything is asked from INSIDE the lurker container, as its UID: that is the
# only place the three loopback listeners are reachable from (nothing but :8015
# is published and the kill-switch denies the decoder loopback), and it is the
# egress path that matters. No credentials are used.
#
#   irc_app_up                    Lurker /api/health
#   irc_app_info{version}         the running Lurker version
#   irc_engine_up                 engine /healthz
#   irc_engine_held_connections   IRC connections the engine holds (= networks
#                                 connected). 0 for long = disconnected from
#                                 every network, or an engine the app refuses
#   irc_previews_up               the decoder answers at all
#   irc_previews_selftest_ok      its containment self-test passes (/health 200).
#                                 0 = the kill-switch rules that isolate it
#                                 lapsed; it refuses to serve
#   irc_exit_known                the egress check itself worked (0 = no egress)
#   irc_exit_is_mullvad           the address the world sees is a Mullvad exit.
#                                 0 must never happen: the kill-switch exists
#                                 to make it impossible
#   irc_exit_info{address,server} which address and Mullvad server
#   irc_exit_blocklisted{zone}    1 listed, 0 not listed, -1 the resolver cannot
#                                 see the zone. Passive DNS lookups only — no
#                                 IRC network is contacted
#   irc_dcc_dir_ok                /downloads is really NFS and writable
#   irc_dcc_free_bytes / irc_dcc_total_bytes   the NAS volume behind it
#   irc_dcc_kept_files{user} / irc_dcc_kept_bytes{user}   what each account keeps
#   irc_db_bytes                  SQLite database + WAL
#   irc_probe_last_run_timestamp_seconds
#
# Alerts (cn-root-docker/tailnet/prometheus/alerts.yml, group cn-irc):
# IrcDisconnected, IrcEgressDown, IrcExitNotMullvad, IrcExitBlocklisted,
# IrcPreviewsNotContained, IrcDccDirNotNfs, IrcSnapshotStale, IrcProbeStale.
set -euo pipefail
cd "$(dirname "$0")/.."

P="${CN_IRC_PROJECT:-cn-irc}"
TF="${CN_IRC_TEXTFILE_DIR:-textfile}"
now=$(date +%s)
mkdir -p "$TF"

write() {  # write <<metrics on stdin>> atomically
  cat > "$TF"/.irc_probe.prom.tmp
  mv "$TF"/.irc_probe.prom.tmp "$TF"/irc_probe.prom
  chmod 0644 "$TF"/irc_probe.prom
}

out=""
if docker compose -p "$P" ps --status running --services 2>/dev/null | grep -qx lurker; then
  out="$(docker compose -p "$P" exec -T lurker node - 2>/dev/null <<'JS' || true
const http = require("http"), fs = require("fs"), path = require("path"), dns = require("dns").promises;
const lines = [], seen = new Set();
const esc = (v) => String(v).replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, " ");
const metric = (name, help, value, labels) => {
  if (!seen.has(name)) { seen.add(name); lines.push(`# HELP ${name} ${help}`, `# TYPE ${name} gauge`); }
  const l = labels ? "{" + Object.entries(labels).map(([k, v]) => `${k}="${esc(v)}"`).join(",") + "}" : "";
  lines.push(`${name}${l} ${value}`);
};
const within = (p, ms) => Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error("timeout")), ms))]);
const get = (url) => new Promise((res) => {
  const r = http.get(url, { timeout: 5000 }, (m) => {
    let b = "";
    m.on("data", (d) => (b += d));
    m.on("end", () => res({ status: m.statusCode, body: b }));
  });
  r.on("timeout", () => { r.destroy(); res({ status: 0, body: "" }); });
  r.on("error", () => res({ status: 0, body: "" }));
});
// what one account keeps: files and bytes under its folder (bounded walk)
const usage = (dir) => {
  let files = 0, bytes = 0, budget = 50000;
  const walk = (d, depth) => {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      if (--budget < 0) return;
      const p = path.join(d, e.name);
      if (e.isDirectory()) { if (depth < 4) walk(p, depth + 1); }
      else if (e.isFile()) { files++; try { bytes += fs.statSync(p).size; } catch {} }
    }
  };
  try { walk(dir, 0); } catch {}
  return { files, bytes };
};

(async () => {
  const app = await get("http://127.0.0.1:8015/api/health");
  metric("irc_app_up", "Lurker answers /api/health.", app.status === 200 ? 1 : 0);
  try { metric("irc_app_info", "The running Lurker version.", 1, { version: require("/app/package.json").version }); } catch {}

  const eng = await get("http://127.0.0.1:8016/healthz");
  metric("irc_engine_up", "The IRC engine answers /healthz.", eng.status === 200 ? 1 : 0);
  try {
    const held = Number(JSON.parse(eng.body).held);
    if (Number.isFinite(held)) metric("irc_engine_held_connections", "IRC connections held by the engine.", held);
  } catch {}

  const dec = await get("http://127.0.0.1:8030/health");
  metric("irc_previews_up", "The link-preview decoder answers.", dec.status === 200 || dec.status === 503 ? 1 : 0);
  metric("irc_previews_selftest_ok", "1 while the link-preview decoder's containment self-test passes.", dec.status === 200 ? 1 : 0);

  // egress: the address the world sees, and whether IRC blocklists carry it
  let exit = null;
  try {
    exit = await fetch("https://am.i.mullvad.net/json", { signal: AbortSignal.timeout(10000) }).then((r) => r.json());
  } catch {}
  metric("irc_exit_known", "1 when the egress check reached the internet.", exit && exit.ip ? 1 : 0);
  if (exit && exit.ip) {
    metric("irc_exit_is_mullvad", "1 when the address the world sees is a Mullvad exit.", exit.mullvad_exit_ip ? 1 : 0);
    metric("irc_exit_info", "The address the world sees and the Mullvad server behind it.", 1,
      { address: exit.ip, server: exit.mullvad_exit_ip_hostname || "" });
    if (/^\d+\.\d+\.\d+\.\d+$/.test(exit.ip)) {
      const rev = exit.ip.split(".").reverse().join(".");
      for (const zone of ["rbl.ircbl.org", "dnsbl.dronebl.org"]) {
        let verdict = -1;
        try {
          // every DNSBL publishes a test record; without it an empty answer proves nothing
          await within(dns.resolve4("2.0.0.127." + zone), 6000);
          try { await within(dns.resolve4(rev + "." + zone), 6000); verdict = 1; }
          catch (e) { verdict = e && (e.code === "ENOTFOUND" || e.code === "ENODATA") ? 0 : -1; }
        } catch {}
        metric("irc_exit_blocklisted", "1 the exit address is on this DNS blocklist, 0 it is not, -1 unknown.", verdict, { zone });
      }
    }
  }

  // the DCC directory
  let nfs = 0, writable = 0;
  try {
    const s = fs.statfsSync("/downloads");
    nfs = s.type === 0x6969 ? 1 : 0;
    metric("irc_dcc_free_bytes", "Free space on the volume behind /downloads.", Number(s.bavail) * Number(s.bsize));
    metric("irc_dcc_total_bytes", "Size of the volume behind /downloads.", Number(s.blocks) * Number(s.bsize));
  } catch {}
  try { fs.accessSync("/downloads", fs.constants.W_OK); writable = 1; } catch {}
  metric("irc_dcc_dir_ok", "1 while /downloads is the NFS export and writable for Lurker.", nfs && writable ? 1 : 0);
  try {
    for (const e of fs.readdirSync("/downloads", { withFileTypes: true })) {
      if (!e.isDirectory() || e.name.startsWith(".") || e.name.startsWith("@") || e.name.startsWith("#")) continue;
      const u = usage(path.join("/downloads", e.name));
      metric("irc_dcc_kept_files", "Files an account keeps under /downloads.", u.files, { user: e.name });
      metric("irc_dcc_kept_bytes", "Bytes an account keeps under /downloads.", u.bytes, { user: e.name });
    }
  } catch {}

  let db = 0;
  for (const f of [process.env.DATABASE_PATH, process.env.DATABASE_PATH + "-wal"]) { try { db += fs.statSync(f).size; } catch {} }
  if (db) metric("irc_db_bytes", "SQLite database plus its write-ahead log.", db);

  console.log(lines.join("\n"));
})();
JS
)"
fi

if ! grep -q '^irc_app_up ' <<<"$out"; then
  out=$'# HELP irc_app_up Lurker answers /api/health.\n# TYPE irc_app_up gauge\nirc_app_up 0'
fi
{
  printf '%s\n' "$out"
  echo "# HELP irc_probe_last_run_timestamp_seconds Unix time of the last probe run."
  echo "# TYPE irc_probe_last_run_timestamp_seconds gauge"
  echo "irc_probe_last_run_timestamp_seconds $now"
} | write
