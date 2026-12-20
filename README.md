# cn-irc

[Lurker](https://github.com/amiantos/lurker) — an always-on web IRC client and bouncer — on kaiser.lan at **https://irc.lab.gn.al**, with DCC/XDCC downloads landing on the NAS and every outbound connection leaving through Mullvad.

```
browser ─ traefik-lan (LAN, step-ca) ── 127.0.0.1:8015 ─┐
browser ─ traefik-lab (tailnet, LE) ─ irc.ts.gn.al:8015 ─┴► lurker ─► lurker-engine ─► IRC networks ─┐
                                                            │  └────► DCC peers ───────────────────┤
                                                            └► lurker-previews ─► linked sites ─────┤
                                                                                                   ▼
                              ts-irc (tag:vpn-client) ─ kill-switch ─ exit node infra-mullvad ─► Mullvad
                              DCC files ─► raidnas:/volume1/data/irc/<username>/   (NFS, 1024:100)
```

Design, placement and shared contracts are in [homelab/architecture.md](../homelab/architecture.md); how stacks are built is in [homelab/CLAUDE.md](../homelab/CLAUDE.md). This file is the runbook.

## At a glance

| | |
|---|---|
| URL | https://irc.lab.gn.al — LAN (step-ca) and tailnet (Let's Encrypt); `irc.kaiser.lan` redirects to it |
| Login | Lurker's own accounts. Admin `gonzalo`; password is `LURKER_ADMIN_PASSWORD` in Kauket `kaiser.cn_irc_env` (`kauket get kaiser.cn_irc_env --stdout \| sed -n 's/^LURKER_ADMIN_PASSWORD=//p' \| pbcopy`). No Authentik: Lurker has no SSO (upstream issue #1217) — see *Services* |
| Where | kaiser, `~/cn-irc`, Compose project `cn-irc`; boot unit `docker-compose@cn-irc` (NFS-gated, after cn-paperless) |
| Tailnet node | `irc` (100.64.0.15), `tag:vpn-client`; only :8015 and :9100 reachable, from the VPS |
| Egress | exit node `infra-mullvad` → Mullvad server `us-nyc-wg-003`; kill-switch; fail-closed |
| Files | DCC/XDCC downloads → `raidnas:/volume1/data/irc/<username>/` (`/home/gonzalo/docker/data/nfs/irc/` on kaiser), 1024:100 |
| Data | `./data` (SQLite, uploads, preview cache); snapshot every 6 h; off-site Sunday 06:30 → S3 `irc/` + WebDAV `/irc/` |
| Updates | app and decoder float on `latest` under kaiser's Watchtower; the engine keeps IRC connected across app updates |
| Dashboard | **IRC (cn-irc)** — https://grafana.lab.gn.al/d/irc (`grafana/build-dashboard.py`) |
| Alerts | eight rules in the group `cn-irc` on the VPS Prometheus, plus the generic ones — table under *Observability* |
| Homepages | "IRC (Lurker)" on `home.kaiser.lan` and `home.lab.gn.al`, each with a health check |
| Check it | `scripts/leak-test.sh` (egress, kill-switch, isolation) · `scripts/egress-preflight.py` (exit address vs blocklists) · `test/run.sh` (DCC end to end, isolated) |

## Services

| Service | What it is | Notes |
|---|---|---|
| `mount-precheck` | NFS gate | exits non-zero unless the mount is really `nfs`, `irc/` exists and is owned 1024:100 |
| `ts-irc` | Tailscale sidecar, node `irc`, `tag:vpn-client` | owns the network namespace; `kill-switch/ts-irc-init.sh` runs before tailscaled; exit node `100.64.0.17` (infra-mullvad); publishes `127.0.0.1:8015` |
| `lurker` | the app (`ghcr.io/amiantos/lurker:latest`), UID 1024:100 | web UI, API, DCC download manager; SQLite in `./data` |
| `lurker-engine` | same image, tag `engine-1`, UID 1024:100 | holds the IRC sockets on `127.0.0.1:8016`, so an app update does not disconnect you |
| `lurker-previews` | link-preview decoder, UID 1000:1000 | `127.0.0.1:8030`; reaches the internet and nothing private; self-test on |
| `consul-register` | tailnet route | registers `irc` → `irc.ts.gn.al:8015` in VPS Consul |
| `promtail`, `node-exporter` | logs to the VPS Loki; host + `irc_*` textfile metrics on `:9100` | |
| `ts-irc-watchdog` | recreates the six namespace members after a sidecar restart | |
| `backup` | offen, Sunday 06:30 | ships `./data/offsite` + `./data/uploads` to S3 and WebDAV |

Access: Lurker's own login (password + passkeys). Lurker has no single sign-on — no OIDC, no trusted-header login (upstream issue #1217 is open) — so Authentik cannot replace its login. An Authentik forward-auth gate in front (the Shelfmark/Frigate pattern, with Lurker's login behind it) was put to the operator on 2026-12-20 and declined: own login only, which keeps the phone apps and API tokens working. Revisit when upstream ships SSO. `irc.kaiser.lan` 301s to the canonical name, because passkeys, the Secure cookie and the WebSocket origin check are bound to one origin.

## First install

Steps marked **(op)** touch shared infrastructure; the rest is `git pull && ./setup.sh`.

1. **(op)** Headscale ACL — in `cn-root-docker/headscale/acl.hujson`: `{ "action": "accept", "src": ["tag:infra"], "dst": ["tag:vpn-client:8015"] }`. Validate, then restart:
   ```sh
   ssh hs.gn.al 'docker exec -i cloudnet-headscale-1 headscale policy check -f /dev/stdin' < headscale/acl.hujson
   ssh hs.gn.al 'cd /opt/cloudnet && git pull && docker compose restart headscale'
   ```
2. **(op)** Tailnet key (single use): `headscale preauthkeys create --user 2 --tags tag:vpn-client --expiration 1h` on the VPS. `tag:vpn-client`, not `tag:svc`: only that tag may use the exit node.
3. **(op)** Secrets: fill a copy of `.env.example` (`openssl rand` commands are beside each key), then
   `kauket add kaiser.cn_irc_env ./irc.env --dest /home/gonzalo/cn-irc/.env --mode 0600`.
4. **(op)** NAS tree: `ssh kaiser.lan 'sudo install -d -o 1024 -g 100 /home/gonzalo/docker/data/nfs/irc'`.
5. On kaiser, staged, so no tailnet route exists while the egress is proven and the admin is created:
   ```sh
   git clone https://github.com/GonzaloAlvarez/cn-irc ~/cn-irc && cd ~/cn-irc
   kauket get kaiser.cn_irc_env
   ./setup.sh --staged            # everything except consul-register; creates the admin over loopback
   scripts/leak-test.sh --drill   # kill-switch, decoder isolation, Mullvad egress
   ```
6. **(op)** DNS and LAN ingress: `cn-dnsdhcpd/dns/records.tsv` (`irc.lab.gn.al → 10.1.1.140`, `./seed-dns.sh` on pki); `cn-home` `LAN_HOSTS`, the `irc` routers in `traefik-lan/dynamic.yml.tmpl` and the dynacat entry (`./deploy`).
7. `./setup.sh` (adds the tailnet registration), then `amun docker` (boot unit, reconciler, snapshot and probe crons) and `amun-docker/verify --host kaiser.lan`.
8. In the UI: sign in as `LURKER_ADMIN_USER` (password in Kauket), add a passkey (Settings → Passkeys), add the networks (below), turn on **Link previews** and **Inline media** in Settings → Chat (off per user by default).

The first user of a fresh instance becomes its admin; `scripts/bootstrap.py` creates it from the `.env` credentials while the instance is empty and grants it DCC chat + receive (Admin → DCC). Break-glass when no password or passkey works:

```sh
docker compose -p cn-irc exec lurker npm run --silent recovery-link -- <username>
```

## Networks and accounts

All three are built-in presets (Add network → pick it). A network judges the address this stack leaves from: the exit address of the Mullvad server infra's tunnel points at — `us-nyc-wg-003` (`23.162.8.154`) since 2026-12-20.

| Network | From the current exit (2026-12-20) | Notes |
|---|---|---|
| IRCHighWay (`irc.irchighway.net:6697`) | accepted | the servers present a self-signed certificate: trust it when adding the network |
| Libera.Chat (`irc.libera.chat:6697`) | accepted | from other Mullvad servers tried that day (DataPacket, M247, Tzulo) Libera demanded SASL instead: a NickServ account with a verified e-mail, registered from a non-VPN connection first (for example https://web.libera.chat). Expect that again if the exit changes |
| Undernet (`irc.undernet.org:6667`) | accepted | Undernet rejects any address listed on ircbl.org at registration (`465 … DNSBL listed`). Check the listing passively, below |

```sh
# passive: which address do we leave from, and do the blocklists IRC networks use list it?
docker run --rm -i --network container:cn-irc-ts-irc-1 python:3-alpine python - < scripts/egress-preflight.py
```

**Never test a network with a made-up identity.** The first version of that script registered with a random nick, username and real name and quit at once, which is what a drone looks like. On 2026-12-19/20 Undernet's automation matched those identities and put the *exit address* on ircbl.org (category "regex pattern") each time: first the address the tunnel had always used (`us-nyc-wg-302`, which Undernet accepted until that probe), then two more Mullvad servers during a pretest (`us-nyc-wg-001`, `us-nyc-wg-002`). A listing stays until ircbl.org is asked to remove it. The script is passive now; registering needs `--register <a nick you would really use>` and is one registration, not a sweep. The real test of a network is connecting to it in Lurker.

## Files over DCC

- **Receive**: someone sends you a file → a toast with Accept / Decline; the DCC button at the foot of the buffer list opens the DCC window (waiting, in progress, kept). A cut-off transfer resumes the next time the same file is offered.
- **XDCC bots**: `/msg Bot xdcc send #29`, or queue packs with `/xdcc add <bot> <pack>` (`29`, `#29`, `29-32`); the queue lives on the server and survives restarts. `/dcc` lists transfers. A CRC32 in the file name is checked (`Verified` / `Checksum mismatch`).
- **Where files land**: `/home/gonzalo/docker/data/nfs/irc/<username>/` on kaiser = `raidnas:/volume1/data/irc/<username>/`, owned 1024:100. Deleting a file in Lurker deletes it from the NAS; a file you move away by hand simply disappears from Lurker's list. Lurker refuses a transfer that would leave less than 1 GB free.
- **What cannot work here**: *passive* offers (the default in Halloy and HexDroid; the sender asks you to listen) and sending in active mode — both need an inbound port and Mullvad forwards none. Ask the sender for a normal (active) DCC SEND. Lurker also refuses DCC on a network configured with an app-level proxy.

## Deploy

```sh
cd ~/cn-irc && git pull && ./setup.sh                                   # recreates only what changed
docker compose -p cn-irc up -d --force-recreate --no-deps <service>     # scoped recreate
```

**What disconnects you from IRC** (and interrupts running transfers, which then resume):

- recreating `ts-irc` — a Tailscale image update (it floats, like every sidecar), a change to its compose block, or `scripts/leak-test.sh --drill`;
- recreating `lurker-engine` — a change to `LURKER_ENGINE_SECRET` or to its block, or a new `engine-1` image (rare; named in upstream's release notes);
- `sudo systemctl restart docker-compose@cn-irc` — it is `down` + `up`. Never use it for a routine change.

Recreating `lurker` (every app update) does **not** disconnect: the engine keeps the sockets and replays what arrived meanwhile. It does interrupt DCC transfers, which run in the app process.

After a `git pull` that changes `kill-switch/ts-irc-init.sh`, the new rules apply only when `ts-irc` is recreated.

How the namespace recovers (drilled 2026-12-20):

- **Sidecar recreated** (new container id — an image update, a compose change): the watchdog sees the drift and recreates the six dependents; about 40 seconds until Lurker is healthy again and the Consul check passes.
- **Sidecar restarted in place** (`docker restart`, same id): the watchdog cannot see it. The dependents sit in the old namespace, which has only loopback left — nothing can leave — until the reconciler's next run (at most 5 minutes) finds them `netns-stale` and recreates them. To skip the wait: `sudo /usr/local/lib/amun/reconcile-stack.sh cn-irc ~/cn-irc cn-irc` with the three `RESILIENCE_*` variables from `/etc/cron.d/cn-irc-reconcile`.
- A recreate that lands in the half minute before a reconciler tick (`*/5`) makes the watchdog and the reconciler recreate the dependents at the same moment; one loses a container-name conflict and a service can be left in `Created` (it was promtail). The next reconciler run starts it. Avoid minutes ending in 4 and 9 for planned recreates.

## Health checks first

```sh
docker compose -p cn-irc ps                                   # everything healthy; mount-precheck exited 0
curl -s http://127.0.0.1:8015/api/health                      # {"status":"ok",…}   (on kaiser)
scripts/leak-test.sh                                          # egress + isolation, read-only
docker exec cn-irc-ts-irc-1 tailscale status | grep -i 'exit node'
docker compose -p cn-irc logs --tail=50 lurker lurker-engine lurker-previews ts-irc
cat textfile/irc_probe.prom                                   # what the alerts see
```

## Egress and kill-switch

`kill-switch/ts-irc-init.sh` sets the namespace's OUTPUT policy to DROP before tailscaled starts and then allows, in order: tailscaled's own packets, replies, MagicDNS, and everything else only through `tailscale0`, i.e. the exit node. Two UID-scoped additions: the decoder (UID 1000) may answer Lurker but may not dial loopback or any private range; the app (UID 1024) may not dial tailnet peers. The header of the script explains every rule.

- `scripts/leak-test.sh` proves all of it from inside each container; `--drill` also clears the exit node for about 30 seconds and shows that nothing leaves. (The bridge gateway it probes is `172.30.13.128`, not `.1`: with `ip_range` set Docker takes the gateway from that range.)
- If the drill is interrupted, the exit node stays cleared (it is saved in the sidecar's state, and survives a restart). That is fail-closed, not a leak; restore with
  `docker exec cn-irc-ts-irc-1 tailscale set --exit-node=100.64.0.17 --exit-node-allow-lan-access=true`.
- The sidecar's healthcheck asserts the rules are present; the decoder runs its own containment self-test every ten minutes and answers 503 (previews go blank) while any private target is reachable — metric `irc_previews_selftest_ok`.
- Whole-exit outage drill (also stops torrents and the operator proxy's Mullvad mode): stop `cn-infra-wg-mullvad` on infra and re-run `scripts/leak-test.sh`; section 3 must report no egress.
- What leaves kaiser's bridge from this stack (captured 2026-12-20 across a sidecar recreate, lookups of the IRC hosts and fetches from the app and the decoder): only tailscaled's own packets — Headscale, DERP relays and STUN, WireGuard endpoints. Nothing to port 53/853 (lookups go to MagicDNS and are resolved by the exit node) and no IRC ports. To repeat it: `tcpdump -ni br-<network id> 'src net 172.30.13.0/24 and not dst net 172.30.13.0/24'` from a host-network container (kaiser has no tcpdump).
- **Throughput is about 15–22 Mbit/s (2–3 MB/s)**, measured the same day. The path to the exit node is relayed through a Tailscale DERP server (`relay "nyc"` beside `infra-mullvad` in `tailscale status`): infra's `ts-mullvad` sits behind Mullvad's NAT, so no direct path forms, and infra is a Pi 3B. The torrent sidecar has the same path. That is the ceiling for DCC transfers.

### A network refuses the exit

Blocklists work per address, and a shared VPN address can land on one at any time (through someone else's behaviour, or your own — see *Networks and accounts*). Lurker's network buffer shows what the server answered; `scripts/egress-preflight.py` names the exit address and says whether ircbl.org or DroneBL list it. A listed exit leaves two ways out:

- a removal request at the blocklist (Undernet's refusal carries the link: `https://ircbl.org/lookup?ip=<address>&network=undernet`);
- another Mullvad server. The exit is the one infra's WireGuard tunnel points at, shared with cn-bittorrent and the operator proxy; [cn-infra's README](../cn-infra/README.md) has the switch procedure, including how to learn a candidate's exit address and check it against the blocklists **before** switching and without contacting any IRC network.

## State, backup, restore

| State | Where | Backup |
|---|---|---|
| SQLite (history, settings, users, networks, push keys) | `./data/lurker.db` (+ `-wal`, `-shm`) | `scripts/snapshot.sh` every 6 h → `./data/snapshots` (7 kept, each with the app version beside it) and `./data/offsite`; offen Sunday 06:30 → S3 `cloudnet-lab-storage/irc/` + WebDAV `/irc/` |
| Uploads (only with the *local* uploader) | `./data/uploads` | in the same archive |
| DCC files | NAS `irc/<username>/` | none, by decision: the NAS is the durable copy |
| Preview cache (≤ 2 GiB) | `./data/preview-cache` | none: a cache |
| Tailnet identity | volume `ts_state` | none: re-join with a new key |
| Retained keys | Kauket `kaiser.cn_irc_env` | `SESSION_SECRET` (sessions), `LURKER_SECRET_KEY` (AES key for the IRC passwords stored in SQLite — a restored database cannot use them without it). Never regenerate either |

`./data` is owned by 1024:100 and mode 0750: use `sudo` to look inside.

**Restore** (host rebuilt, or rolling back):

```sh
cd ~/cn-irc && kauket get kaiser.cn_irc_env
docker compose -p cn-irc stop lurker                       # the engine may stay up
sudo install -d -m 0750 -o 1024 -g 100 data
sudo install -m 0640 -o 1024 -g 100 <snapshot>.db data/lurker.db    # from data/snapshots, or db/lurker.db in the offen archive
sudo rm -f data/lurker.db-wal data/lurker.db-shm
docker compose -p cn-irc up -d lurker
```

**Rehearse a restore without touching the live instance** — the copy must have no network, or it would connect to IRC with your nicks and fight the live sessions:

```sh
docker run --rm --network none --user 1024:100 -e HOME=/tmp -e DATABASE_PATH=/data/lurker.db \
  -e LURKER_SECRET_KEY="$(grep ^LURKER_SECRET_KEY= .env | cut -d= -f2-)" \
  -v /tmp/irc-restore:/data ghcr.io/amiantos/lurker:<version from the .version file> \
  node -e 'const D=require("better-sqlite3");const d=new D(process.env.DATABASE_PATH,{readonly:true});console.log(d.pragma("integrity_check",{simple:true}),d.prepare("select count(*) c from users").get())'
```

## Update policy

- `lurker` and `lurker-previews` float on `latest` under kaiser's Watchtower — a deliberate exception to "monitor-only for apps that migrate on boot": upstream ships security fixes only in `latest`, the app reads hostile input, and the engine makes app updates invisible on IRC. Lurker migrates its SQLite schema on boot.
- `lurker-engine` is on `engine-1`, which moves only when a release changes the engine. A release that needs `engine-2` is called out upstream: stop the engine first, then change the tag here. Until then the app would dial IRC itself while the old engine's sessions linger — `IrcDisconnected` is the alert for that.
- **Rollback**: Watchtower deletes the previous image, so the version is recorded beside every snapshot. Pin the tag in `docker-compose.yml` (`ghcr.io/amiantos/lurker:<version>`) with `com.centurylinklabs.watchtower.enable=false` and the unpin condition in a comment, commit, then restore the matching snapshot as above.
- The sidecar floats too. If a network starts throttling the reconnects that causes, pin `tailscale/tailscale` with the same label and an unpin condition.

## Observability

**Dashboard**: "IRC (cn-irc)" on the VPS Grafana, https://grafana.lab.gn.al/d/irc — state at a glance, the exit server and its blocklist status, traffic through the tunnel, what each account keeps on the NAS, snapshots, ingress probes, alert history, logs, and an *About* panel with this configuration summary. Generated by `grafana/build-dashboard.py` into `cn-root-docker/tailnet/grafana/provisioning/dashboards/irc.json` (uid `irc`); Grafana loads a changed file within 30 s. The LAN side is on kaiser's Grafana: LAN probes in *service-status*, boot unit and reconciler in *resilience*.

**Alerts** — VPS Prometheus (`cn-root-docker/tailnet/prometheus/alerts.yml`, group `cn-irc`); they go to the alert console (Keep) like every other alert:

| Alert | Severity | Fires when |
|---|---|---|
| `IrcExitNotMullvad` | critical | the address the world sees is not a Mullvad exit for 10 min — the stack's core promise, watched from the outcome |
| `IrcEgressDown` | warning | Lurker is up but nothing reaches the internet for 30 min (exit node down; the kill-switch is holding) |
| `IrcExitBlocklisted` | warning | ircbl.org or DroneBL list the exit address for 30 min — networks will refuse it |
| `IrcDisconnected` | warning | no IRC connection held for 30 min although there were some in the last 7 days (silent on a fresh instance) |
| `IrcPreviewsNotContained` | warning | the preview decoder fails its containment self-test for 30 min |
| `IrcDccDirNotNfs` | warning | `/downloads` is not the writable NAS mount for 15 min |
| `IrcSnapshotStale` | warning | no successful SQLite snapshot for 13 h |
| `IrcProbeStale` | warning | `scripts/probe.sh` has not run for 30 min (the alerts above are blind) |

Generic alerts that also cover this stack: `PrometheusTargetDown` (the sidecar scrape), `TailnetIngressProbeFailed` and `TailnetIngressSlow` (the tailnet name), `ConsulServiceCritical` (the route's health check); on kaiser `BlackboxProbeFailed` and `CertExpired` (the LAN name) and `StackRepairLoop` (the reconciler repairing the same stack repeatedly).

| Signal | Where |
|---|---|
| Host + `irc_*` metrics | VPS Prometheus job `irc-node` → `irc.ts.gn.al:9100` (node-exporter in the sidecar namespace; its network counters are that namespace's only) |
| `irc_app_up`, `irc_app_info`, `irc_engine_up`, `irc_engine_held_connections`, `irc_previews_up`, `irc_previews_selftest_ok`, `irc_exit_known`, `irc_exit_is_mullvad`, `irc_exit_info`, `irc_exit_blocklisted`, `irc_dcc_dir_ok`, `irc_dcc_free_bytes`, `irc_dcc_kept_files`, `irc_dcc_kept_bytes`, `irc_db_bytes` | `scripts/probe.sh` (root cron, every 10 min) → `./textfile`; asked from inside the `lurker` container, no credentials |
| `irc_snapshot_last_success_timestamp_seconds`, `irc_snapshot_bytes` | `scripts/snapshot.sh` |
| Probes | VPS `blackbox-tailnet-http`: `https://irc.lab.gn.al/api/health` and `/`; kaiser `blackbox-https`: the LAN copy of `/api/health` and the `irc.kaiser.lan` redirect |
| Logs | promtail → VPS Loki, `{stack="cn-irc"}`; kaiser's host-wide promtail also has them under `project="cn-irc"` |

## Verification

- `test/run.sh` on a Linux Docker host: a throwaway, network-isolated project that proves the image runs as 1024:100, receives a DCC SEND end to end (CRC verified, file owned 1024:100), that `bootstrap.py`, `snapshot.sh`, `probe.sh` and `recovery-link` work, and that recreating the app leaves the IRC socket open (the engine). Use it after an upstream release that touches DCC or the engine.
- `scripts/leak-test.sh --drill`: egress identity, kill-switch, decoder and app containment.
- `test/ws-hold.sh` on the operator Mac (LAN + the tailnet proxy): signs in, holds the WebSocket for 11 minutes through kaiser's traefik-lan and through the VPS traefik-lab at once, with a browser-style Origin, and reports whether each survived.
- Ingress: step-ca leaf on the LAN, LE on the tailnet, `irc.kaiser.lan` 301s, the Consul check for `irc` is passing.
- `amun-docker/verify --host kaiser.lan`; `docker restart cn-irc-ts-irc-1` → the watchdog recreates the six dependents and the rules are back.
- Backup: `scripts/snapshot.sh`, then `docker exec cn-irc-backup-1 /usr/bin/backup`; the object in S3 `irc/` and the file on WebDAV `/irc/`; the restore rehearsal above.

## Troubleshooting

- **The page loads but never connects** (WebSocket 403): Lurker compares the browser's Origin with the forwarded Host. `docker compose -p cn-irc logs lurker | grep 'upgrade refused'` shows the two values. The name must be `irc.lab.gn.al` on both Traefiks (`passHostHeader` on the LAN router).
- **Every network is disconnected**: `scripts/leak-test.sh`. No egress → the exit node (`tailscale status` in the sidecar, then infra's `cn-infra-wg-mullvad`). Egress fine → `docker compose -p cn-irc logs lurker-engine`; the app logs whether the engine refused it or is merely unreachable.
- **One network will not connect**: read the server's answer in the network's buffer in Lurker. `465 … DNSBL listed` is the exit address (run `scripts/egress-preflight.py`, then *A network refuses the exit*); a SASL demand is the account (*Networks and accounts*). Do not probe with throwaway identities.
- **Previews are blank**: `irc_previews_selftest_ok` 0 or `curl` of the decoder's `/health` from the `lurker` container answering 503 → the isolation rules lapsed; `docker compose -p cn-irc up -d --force-recreate --no-deps ts-irc` reinstalls them (reconnects IRC) and the watchdog recreates the rest. Otherwise check the two per-user toggles in Settings → Chat.
- **A transfer fails at once**: the DCC window shows the reason. "Passive" offers and offers pointing at private addresses are refused by design; `irc_dcc_dir_ok` 0 means `/downloads` is not the NAS (the stack should not even be running then: check the mount and `mount-precheck`).
- **`setup.sh` dies on the NFS contract**: the mount is a placeholder directory or `irc/` has the wrong owner. Fix the mount first; never create the directory locally.
- **Locked out**: the recovery-link command under *First install*.
