#!/usr/bin/env python3
"""Generate the cn-irc dashboard for the VPS Grafana (grafana.lab.gn.al).

    ./grafana/build-dashboard.py [path/to/cn-root-docker]

Writes grafana/dist/irc.json and, when a cn-root-docker checkout is found
(default: ../cn-root-docker next to this repo), copies it to
tailnet/grafana/provisioning/dashboards/irc.json there (uid: irc; keep it
stable). Grafana picks a changed file up within 30 s. Nothing on kaiser
consumes it.

Where the numbers come from (all on the VPS plane, stack="cn-irc"):
  - job `irc-node`: the node-exporter in the ts-irc namespace. Its network
    counters are that namespace's interfaces only (tailscale0 = everything that
    leaves through the exit node plus the tailnet side of the UI), and its
    textfile collector carries the irc_* metrics written by scripts/probe.sh
    (every 10 minutes, so most panels move in 10-minute steps) and
    scripts/snapshot.sh.
  - job `blackbox-tailnet-http`: probes of https://irc.lab.gn.al/ and
    /api/health through traefik-lab.
  - ALERTS: the alert group cn-irc in cn-root-docker's alerts.yml.
  - Loki: {stack="cn-irc"}.
The LAN side is on the other plane (grafana.kaiser.lan): the LAN probes are in
"service-status", the boot unit and reconciler in "resilience".
Thresholds follow the alert group; change both together.
"""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
PROBES = 'job="blackbox-tailnet-http",instance=~"https://irc\\\\.lab\\\\.gn\\\\.al/.*"'
NET = 'job="irc-node",device="tailscale0"'
HOUR = 3600

GREEN = [{"color": "green", "value": None}]
BLUE = [{"color": "blue", "value": None}]
BAD0 = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
BAD1 = [{"color": "green", "value": None}, {"color": "red", "value": 1}]
IDLE0 = [{"color": "orange", "value": None}, {"color": "green", "value": 1}]


def vmap(**pairs):
    """Value mappings: vmap(**{"0": ("DOWN", "red"), "1": ("UP", "green")})."""
    return [{"type": "value", "options": {k: {"text": t, "color": c} for k, (t, c) in pairs.items()}}]


UPDOWN = vmap(**{"0": ("DOWN", "red"), "1": ("UP", "green")})


def older_than(warn, crit):
    return [{"color": "green", "value": None}, {"color": "orange", "value": warn}, {"color": "red", "value": crit}]


def q(expr, legend=None, ref="A", instant=False):
    t = {"datasource": PROM, "expr": expr, "refId": ref}
    if legend:
        t["legendFormat"] = legend
    if instant:
        t["instant"] = True
    return t


def row(pid, title, y):
    return {"id": pid, "type": "row", "title": title, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def stat(pid, title, targets, x, y, w, h, unit=None, thresholds=None, decimals=None, mappings=None,
         color_mode="value", text_mode="auto", desc=None):
    fc = {"unit": unit} if unit else {}
    if decimals is not None:
        fc["decimals"] = decimals
    fc["thresholds"] = {"mode": "absolute", "steps": thresholds or GREEN}
    if mappings:
        fc["mappings"] = mappings
    panel = {"id": pid, "type": "stat", "title": title, "datasource": PROM, "targets": targets,
             "gridPos": {"x": x, "y": y, "w": w, "h": h},
             "fieldConfig": {"defaults": fc, "overrides": []},
             "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                         "colorMode": color_mode, "graphMode": "none", "textMode": text_mode, "orientation": "auto"}}
    if desc:
        panel["description"] = desc
    return panel


def ts(pid, title, targets, x, y, w, h, unit=None, min_=None, max_=None, stack=False, thresholds=None,
       decimals=None, desc=None, steps=False):
    fc = {"custom": {"lineWidth": 1, "fillOpacity": 10, "showPoints": "never"}}
    if steps:
        fc["custom"]["lineInterpolation"] = "stepAfter"
    if stack:
        fc["custom"]["stacking"] = {"mode": "normal", "group": "A"}
    if unit:
        fc["unit"] = unit
    if decimals is not None:
        fc["decimals"] = decimals
    if min_ is not None:
        fc["min"] = min_
    if max_ is not None:
        fc["max"] = max_
    if thresholds:
        fc["thresholds"] = {"mode": "absolute", "steps": thresholds}
        fc["custom"]["thresholdsStyle"] = {"mode": "line"}
    panel = {"id": pid, "type": "timeseries", "title": title, "datasource": PROM, "targets": targets,
             "gridPos": {"x": x, "y": y, "w": w, "h": h},
             "fieldConfig": {"defaults": fc, "overrides": []},
             "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                         "tooltip": {"mode": "multi", "sort": "desc"}}}
    if desc:
        panel["description"] = desc
    return panel


def logs(pid, title, expr, x, y, w, h):
    return {"id": pid, "type": "logs", "title": title, "datasource": LOKI,
            "targets": [{"datasource": LOKI, "expr": expr, "refId": "A"}],
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                        "dedupStrategy": "none", "enableLogDetails": True, "prettifyLogMessage": False}}


def text(pid, title, md, x, y, w, h):
    return {"id": pid, "type": "text", "title": title, "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "options": {"mode": "markdown", "content": md}}


ABOUT = """\
**Lurker** (web IRC client + bouncer) on kaiser — https://irc.lab.gn.al (LAN: step-ca, tailnet: Let's Encrypt; `irc.kaiser.lan` redirects). Runbook: `cn-irc/README.md`.

| | |
|---|---|
| Stack | `~/cn-irc` on kaiser, project `cn-irc`: `ts-irc` (node `irc`, `tag:vpn-client`), `lurker`, `lurker-engine`, `lurker-previews`, Consul registration, promtail, node-exporter, watchdog, weekly backup |
| Egress | everything leaves through the Mullvad exit node `infra-mullvad` behind a kill-switch; the decoder and the app are additionally fenced by UID inside the namespace |
| Files | DCC/XDCC downloads → `raidnas:/volume1/data/irc/<username>/` (1024:100) |
| Login | Lurker's own accounts (password + passkeys); credentials and retained keys in Kauket `kaiser.cn_irc_env` |
| Data | SQLite in `~/cn-irc/data`; snapshot every 6 h (7 kept); Sunday 06:30 off-site → S3 `irc/` + NAS WebDAV `/irc/` |
| Updates | app and decoder float on `latest` (Watchtower); the engine keeps IRC connected across app updates |

**Alerts** (VPS Prometheus, group `cn-irc`; they reach the alert console like every other alert):

| Alert | Fires when |
|---|---|
| `IrcExitNotMullvad` (critical) | the address the world sees is not a Mullvad exit for 10 min |
| `IrcEgressDown` | the stack cannot reach the internet for 30 min (exit node down) |
| `IrcExitBlocklisted` | ircbl.org or DroneBL list the exit address for 30 min — networks will refuse it |
| `IrcDisconnected` | no IRC connection held for 30 min although there were some in the last 7 days |
| `IrcPreviewsNotContained` | the preview decoder fails its containment self-test for 30 min |
| `IrcDccDirNotNfs` | `/downloads` is not the writable NAS mount for 15 min |
| `IrcSnapshotStale` | no successful SQLite snapshot for 13 h |
| `IrcProbeStale` | the metric probe has not run for 30 min (the alerts above are blind) |
| generic | `PrometheusTargetDown` (sidecar scrape), `TailnetIngressProbeFailed` / `TailnetIngressSlow`, `ConsulServiceCritical`; on kaiser: `BlackboxProbeFailed` (LAN name), `StackRepairLoop` |
"""


def irc():
    p = []
    y = 0

    p.append(row(1, "State", y)); y += 1
    p.append(stat(2, "Lurker", [q("irc_app_up")], 0, y, 3, 4, thresholds=BAD0, mappings=UPDOWN, color_mode="background"))
    p.append(stat(3, "IRC engine", [q("irc_engine_up")], 3, y, 3, 4, thresholds=BAD0, mappings=UPDOWN, color_mode="background",
                  desc="The second container that holds the IRC sockets, so an app update does not disconnect."))
    p.append(stat(4, "Networks connected", [q("irc_engine_held_connections")], 6, y, 3, 4, thresholds=IDLE0, color_mode="background",
                  desc="IRC connections the engine holds. Alert IrcDisconnected: 0 for 30 min after there were some."))
    p.append(stat(5, "Egress", [q("irc_exit_is_mullvad")], 9, y, 3, 4, thresholds=BAD0, color_mode="background",
                  mappings=vmap(**{"0": ("NOT MULLVAD", "red"), "1": ("Mullvad", "green")}),
                  desc="Whether the address the world sees is a Mullvad exit. No data = no egress at all (fail-closed). Alerts IrcExitNotMullvad, IrcEgressDown."))
    p.append(stat(6, "Preview decoder", [q("irc_previews_selftest_ok")], 12, y, 3, 4, thresholds=BAD0, color_mode="background",
                  mappings=vmap(**{"0": ("NOT contained", "red"), "1": ("contained", "green")}),
                  desc="The decoder's own containment self-test: it must not reach Lurker, the engine, Consul or the LAN. Alert IrcPreviewsNotContained."))
    p.append(stat(7, "DCC directory", [q("irc_dcc_dir_ok")], 15, y, 3, 4, thresholds=BAD0, color_mode="background",
                  mappings=vmap(**{"0": ("NOT the NAS", "red"), "1": ("NAS", "green")}),
                  desc="/downloads is the NFS export and writable as 1024:100. Alert IrcDccDirNotNfs."))
    p.append(stat(8, "Tailnet ingress", [q(f"min(probe_success{{{PROBES}}})")], 18, y, 3, 4, thresholds=BAD0, mappings=UPDOWN, color_mode="background",
                  desc="https://irc.lab.gn.al/ and /api/health through traefik-lab. The LAN probes are on grafana.kaiser.lan (service-status)."))
    p.append(stat(9, "Firing alerts", [q('count(ALERTS{alertstate="firing",alertname=~"Irc.*"}) or vector(0)')], 21, y, 3, 4,
                  thresholds=BAD1, color_mode="background", desc="Alerts of the group cn-irc that are firing now (list at the bottom)."))
    y += 4

    p.append(row(10, "Egress — Mullvad exit node, kill-switch", y)); y += 1
    p.append(stat(11, "Exit server and address", [q("irc_exit_info", "{{server}} · {{address}}", instant=True)], 0, y, 8, 4,
                  thresholds=BLUE, text_mode="name",
                  desc="The Mullvad server infra's tunnel points at, as seen from inside this stack. Changing it: cn-infra/README.md."))
    p.append(stat(12, "Blocklists", [q("irc_exit_blocklisted", "{{zone}}")], 8, y, 8, 4,
                  thresholds=[{"color": "orange", "value": None}, {"color": "green", "value": 0}, {"color": "red", "value": 1}],
                  mappings=vmap(**{"-1": ("unknown", "orange"), "0": ("not listed", "green"), "1": ("LISTED", "red")}),
                  color_mode="background",
                  desc="Passive DNS lookups of the exit address in the blocklists IRC networks consult (Undernet: ircbl.org). Alert IrcExitBlocklisted."))
    p.append(stat(13, "Egress check", [q("irc_exit_known")], 16, y, 4, 4, thresholds=BAD0, color_mode="background",
                  mappings=vmap(**{"0": ("no egress", "red"), "1": ("reaches the internet", "green")})))
    p.append(stat(14, "Sidecar scrape", [q('up{job="irc-node"}')], 20, y, 4, 4, thresholds=BAD0, mappings=UPDOWN, color_mode="background",
                  desc="irc.ts.gn.al:9100 from the VPS. Down = the sidecar or the whole stack."))
    y += 4
    p.append(ts(15, "Traffic through the tunnel interface",
                [q(f"rate(node_network_receive_bytes_total{{{NET}}}[5m]) * 8", "in (downloads, IRC, previews, tailnet UI)"),
                 q(f"rate(node_network_transmit_bytes_total{{{NET}}}[5m]) * 8", "out", "B")],
                0, y, 12, 8, unit="bps", min_=0,
                desc="tailscale0 of the ts-irc namespace. The path to the exit node is DERP-relayed: about 15–22 Mbit/s is the ceiling."))
    p.append(ts(16, "Networks connected", [q("irc_engine_held_connections", "held by the engine")], 12, y, 12, 8, min_=0, decimals=0, steps=True))
    y += 8

    p.append(row(20, "Downloads — DCC/XDCC to the NAS", y)); y += 1
    p.append(stat(21, "Files kept", [q("sum(irc_dcc_kept_files) or vector(0)")], 0, y, 4, 4, thresholds=BLUE, decimals=0))
    p.append(stat(22, "Kept on the NAS", [q("sum(irc_dcc_kept_bytes) or vector(0)")], 4, y, 4, 4, unit="bytes", thresholds=BLUE))
    p.append(stat(23, "NAS free", [q("irc_dcc_free_bytes")], 8, y, 4, 4, unit="bytes",
                  thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 50e9}, {"color": "green", "value": 500e9}],
                  desc="Lurker refuses a transfer that would leave less than 1 GB free."))
    p.append(stat(24, "NAS used", [q("1 - irc_dcc_free_bytes / irc_dcc_total_bytes")], 12, y, 4, 4, unit="percentunit", decimals=1,
                  thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 0.85}, {"color": "red", "value": 0.95}]))
    p.append(stat(25, "Lurker version", [q("irc_app_info", "{{version}}", instant=True)], 16, y, 4, 4, thresholds=BLUE, text_mode="name"))
    p.append(stat(26, "Probe age", [q("time() - irc_probe_last_run_timestamp_seconds")], 20, y, 4, 4, unit="s",
                  thresholds=older_than(900, 1800), desc="scripts/probe.sh runs every 10 minutes from root's cron. Alert IrcProbeStale."))
    y += 4
    p.append(ts(27, "Kept per account", [q("irc_dcc_kept_bytes", "{{user}}")], 0, y, 12, 7, unit="bytes", min_=0, steps=True,
                desc="raidnas:/volume1/data/irc/<username>/"))
    p.append(ts(28, "Files per account", [q("irc_dcc_kept_files", "{{user}}")], 12, y, 12, 7, min_=0, decimals=0, steps=True))
    y += 7

    p.append(row(30, "Data and backups", y)); y += 1
    p.append(stat(31, "Last snapshot", [q("time() - irc_snapshot_last_success_timestamp_seconds")], 0, y, 6, 4, unit="s",
                  thresholds=older_than(7 * HOUR, 13 * HOUR),
                  desc="scripts/snapshot.sh, every 6 h; the rollback point for the floating image. Alert IrcSnapshotStale (13 h)."))
    p.append(stat(32, "Snapshot size", [q("irc_snapshot_bytes")], 6, y, 6, 4, unit="bytes", thresholds=BLUE))
    p.append(stat(33, "Database (with WAL)", [q("irc_db_bytes")], 12, y, 6, 4, unit="bytes", thresholds=BLUE))
    p.append(stat(34, "Certificate (tailnet)", [q(f"min(probe_ssl_earliest_cert_expiry{{{PROBES}}}) - time()")], 18, y, 6, 4, unit="s",
                  thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 7 * 86400}, {"color": "green", "value": 21 * 86400}]))
    y += 4
    p.append(ts(35, "Database and snapshot size", [q("irc_db_bytes", "database + WAL"), q("irc_snapshot_bytes", "last snapshot", "B")],
                0, y, 12, 7, unit="bytes", min_=0))
    p.append(ts(36, "Ingress probe duration", [q(f"probe_duration_seconds{{{PROBES}}}", "{{instance}}")], 12, y, 12, 7, unit="s", min_=0,
                thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 5}],
                desc="Through traefik-lab. TailnetIngressSlow fires above 5 s for 10 min."))
    y += 7

    p.append(row(40, "Alerts", y)); y += 1
    p.append(ts(41, "Alerts of this stack over time",
                [q('count by (alertname) (ALERTS{alertstate="firing",alertname=~"Irc.*"})', "{{alertname}}")],
                0, y, 24, 6, min_=0, decimals=0, steps=True,
                desc="Empty is good. The rules are listed under About, below."))
    y += 6

    p.append(row(50, "Logs (VPS Loki)", y)); y += 1
    p.append(logs(51, "Lurker, engine, decoder", '{stack="cn-irc", app=~"lurker|lurker-engine|lurker-previews"}', 0, y, 12, 10))
    p.append(logs(52, "Sidecar, watchdog, registration, backup",
                  '{stack="cn-irc", app=~"ts-irc|ts-irc-watchdog|consul-register|backup"} |~ "(?i)(kill-switch|watchdog|recreat|error|fail|exit node|uploaded|registered)"',
                  12, y, 12, 10))
    y += 10

    p.append(row(60, "About", y)); y += 1
    p.append(text(61, "What is configured", ABOUT, 0, y, 24, 16))
    y += 16

    return {
        "annotations": {"list": []}, "editable": True, "graphTooltip": 1, "links": [],
        "panels": p, "refresh": "1m", "schemaVersion": 39,
        "tags": ["homelab", "cn-irc", "irc"],
        "templating": {"list": []}, "time": {"from": "now-24h", "to": "now"},
        "timezone": "browser", "title": "IRC (cn-irc)", "uid": "irc", "version": 1,
    }


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=False) + "\n")
    print("wrote", path, f"({len(obj['panels'])} panels)")


if __name__ == "__main__":
    dash = irc()
    ids = [x["id"] for x in dash["panels"]]
    assert len(ids) == len(set(ids)), "duplicate panel ids"
    for x in dash["panels"]:
        g = x["gridPos"]
        assert g["x"] + g["w"] <= 24, f"panel {x['id']} overflows the 24-column grid"
    write(ROOT / "dist/irc.json", dash)
    vps = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent.parent / "cn-root-docker"
    target = vps / "tailnet/grafana/provisioning/dashboards"
    if target.is_dir():
        write(target / "irc.json", dash)
    else:
        print(f"note: {target} not found — copy grafana/dist/irc.json there by hand")
