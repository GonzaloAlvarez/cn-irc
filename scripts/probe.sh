#!/usr/bin/env bash
# cn-irc/scripts/probe.sh — irc_* textfile metrics for node-exporter (installed
# as a 10-minute cron job by amun-docker from resiliency.yml; fine by hand).
#
# Asked from INSIDE the lurker container, because that is the only place the
# three loopback listeners are reachable from (the kill-switch denies the
# decoder loopback, and nothing is published except :8015):
#   irc_app_up                    Lurker /api/health
#   irc_engine_up                 engine /healthz
#   irc_engine_held_connections   IRC connections the engine holds (0 for long
#                                 = disconnected from every network, or an
#                                 engine the app refuses after a major bump)
#   irc_previews_selftest_ok      decoder /health is 200, i.e. its containment
#                                 self-test passes. 0 = the kill-switch rules
#                                 that isolate it lapsed and it refuses to
#                                 serve — a recreate does not fix that
#   irc_dcc_dir_ok                /downloads is really NFS and writable for
#                                 the app's UID (a local placeholder would
#                                 silently swallow downloads)
# Alerts (VPS Prometheus, group cn-irc): IrcDisconnected,
# IrcPreviewsNotContained, IrcDccDirNotNfs.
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

if ! docker compose -p "$P" ps --status running --services 2>/dev/null | grep -qx lurker; then
  write <<EOF
# HELP irc_app_up Lurker answers /api/health.
# TYPE irc_app_up gauge
irc_app_up 0
# HELP irc_probe_last_run_timestamp_seconds Unix time of the last probe run.
# TYPE irc_probe_last_run_timestamp_seconds gauge
irc_probe_last_run_timestamp_seconds $now
EOF
  exit 0
fi

out="$(docker compose -p "$P" exec -T lurker node - <<'JS' || true
const http = require("http"), fs = require("fs");
const get = (url) => new Promise((res) => {
  const r = http.get(url, { timeout: 5000 }, (m) => {
    let b = "";
    m.on("data", (d) => (b += d));
    m.on("end", () => res({ status: m.statusCode, body: b }));
  });
  r.on("timeout", () => { r.destroy(); res({ status: 0, body: "" }); });
  r.on("error", () => res({ status: 0, body: "" }));
});
(async () => {
  const app = await get("http://127.0.0.1:8015/api/health");
  const eng = await get("http://127.0.0.1:8016/healthz");
  const dec = await get("http://127.0.0.1:8030/health");
  let held = -1;
  try { held = Number(JSON.parse(eng.body).held); } catch {}
  let nfs = 0, writable = 0;
  try { nfs = fs.statfsSync("/downloads").type === 0x6969 ? 1 : 0; } catch {}
  try { fs.accessSync("/downloads", fs.constants.W_OK); writable = 1; } catch {}
  console.log(["PROBE", app.status === 200 ? 1 : 0, eng.status === 200 ? 1 : 0,
    Number.isFinite(held) ? held : -1, dec.status === 200 ? 1 : 0, nfs && writable ? 1 : 0].join(" "));
})();
JS
)"

read -r tag app eng held dec dcc <<<"$(grep '^PROBE ' <<<"$out" | tail -1)" || true
if [[ "${tag:-}" != "PROBE" ]]; then
  app=0; eng=0; held=-1; dec=0; dcc=0
fi

{
  echo "# HELP irc_app_up Lurker answers /api/health."
  echo "# TYPE irc_app_up gauge"
  echo "irc_app_up $app"
  echo "# HELP irc_engine_up The IRC engine answers /healthz."
  echo "# TYPE irc_engine_up gauge"
  echo "irc_engine_up $eng"
  if [[ "$held" -ge 0 ]]; then
    echo "# HELP irc_engine_held_connections IRC connections held by the engine."
    echo "# TYPE irc_engine_held_connections gauge"
    echo "irc_engine_held_connections $held"
  fi
  echo "# HELP irc_previews_selftest_ok 1 while the link-preview decoder's containment self-test passes."
  echo "# TYPE irc_previews_selftest_ok gauge"
  echo "irc_previews_selftest_ok $dec"
  echo "# HELP irc_dcc_dir_ok 1 while /downloads is the NFS export and writable for Lurker."
  echo "# TYPE irc_dcc_dir_ok gauge"
  echo "irc_dcc_dir_ok $dcc"
  echo "# HELP irc_probe_last_run_timestamp_seconds Unix time of the last probe run."
  echo "# TYPE irc_probe_last_run_timestamp_seconds gauge"
  echo "irc_probe_last_run_timestamp_seconds $now"
} | write
