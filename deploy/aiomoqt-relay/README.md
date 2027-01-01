# aiomoqt-relay

`aiomoqt-relay.marzresearch.net` runs aiomoqt-relay, its
dashboard, and the G5 Broadcast and G5 Player test pages. The relay is open, with no auth.

| Service | Container | What it does |
|---|---|---|
| `relay` | `aiomoqt-relay` | `moq_interop_relay` on UDP 4443, raw QUIC and WebTransport, drafts 22/20/18/16, `--watchdog 30`, pauses a track upstream once no viewer has watched it for 60 s (`--pause-after`), writes `status/` and `relay-logs/` |
| `web` | `relay-web` | nginx on 80/443: landing page, `/g5-broadcast/`, `/g5-player/`, `/relay/` dashboard, `/relay/platform/` and `/relay/logs/`, `/api/` and `/private/api/` from `dashboard-api`, `/private/`, `/stats/`, `/status/{status,platform}.json` (password) |
| `goaccess` | `relay-goaccess` | updates the visitor reports in `stats/` every 5 minutes from new lines in `logs/`; no network |
| `peers` | `relay-peers` | `peers.py`: samples `status/status.json` every 5 s into `peers/peers.db` (IPs, roles, namespaces and tracks published or subscribed; 90 days of detail, daily totals kept, updated every minute); no network |
| `dashboard-api` | `relay-dashboard-api` | `dashboard_api.py`: the pages' data from `status/` and `peers/peers.db`, read-only, on a unix socket nginx proxies (see "dashboard-api"); no network |

Host: `ssh ubuntu@aiomoqt-relay.marzresearch.net` (OCI, Ubuntu 24.04 aarch64,
Docker with Compose v2). The subnet's security list opens UDP 4433-4443 and TCP 80/443; the host's
own iptables (`/etc/iptables/rules.v4`) must also accept TCP 443, UDP 4443 and, from each moq-fabric
node that dials this relay, UDP 4442. The certificate
comes from apt certbot with dns-cloudflare (`/etc/cloudflare/credentials.ini`, 0600). Its deploy
hooks in `/etc/letsencrypt/renewal-hooks/deploy/` restart `aiomoqt-relay` and reload `relay-web` by
name.

The host is also the perf and release-gate box. UDP 4443 belongs to the public relay. A test relay
on 5443 or up is reachable only from the host. One that takes load from another host needs a port
in the security list's range, such as 4441, plus its own INPUT ACCEPT and the NOTRACK rules under
"Host tuning". Before a bench that needs a quiet box, `docker stop aiomoqt-relay`, and start it
again after.

## Layout on the host

Everything lives in `~/aiomoqt-relay`; run every `docker compose` command from there.

```
compose.yml, nginx.conf, relay.toml
                          this directory
site/index.html           landing page (site/ here)
site/relay/, site/private/
                          dashboard, platform, log viewer, private index, peers and
                          moq-fabric pages (site/ here)
site/assets, site/g5-broadcast, site/g5-player, site/VERSION
                          moq-playa examples/dist
status/                   status.json and platform.json, written by the relay, read-only to nginx;
                          sessions.json, which nginx must not serve (session UIDs, what each
                          session watches)
relay-logs/               relay.log (10 MB, 4 rotations) and crash.log, written by the relay,
                          read-only to nginx
cores/                    relay core files
fabric/                   links to the certificate, and the fabric node's sequence numbers
otlp/                     env (0600) and ca.pem for the OTLP events, mode 0711, not in the repo
logs/                     nginx access log, rotated daily with 14 kept, read by GoAccess
goaccess-db/              GoAccess databases (14 days) and each report's read position
relay-swap.sh, relay-rollback.sh
                          make an image the relay, and undo that (deploy/aiomoqt-relay here)
rollback/                 per swap: the image it replaced (also tagged aiomoqt:rollback),
                          relay.toml and compose.yml; rollback/last is the newest
stats/                    GoAccess reports: index.html (visitors), crawlers.html
peers.py, peers/          the peer log collector and its SQLite database
dashboard_api.py          the pages' data service
stats.htpasswd            the password for /private/, /stats/, /relay/logs/ and /status/
build/                    relay image build context
```

## First-time setup

For a new host only: the first command replaces `compose.yml` and `relay.toml`. A running relay is
updated as under "Updating the host".

Create `stats.htpasswd` before the first `up`. If it is missing, Docker creates a directory in its
place and `/stats/` fails.

```sh
tar -C deploy/aiomoqt-relay -cf - compose.yml nginx.conf relay.toml peers.py dashboard_api.py relay-swap.sh relay-rollback.sh site | ssh ubuntu@aiomoqt-relay.marzresearch.net 'mkdir -p ~/aiomoqt-relay && tar -C ~/aiomoqt-relay -xf -'
ssh -t ubuntu@aiomoqt-relay.marzresearch.net
cd ~/aiomoqt-relay && mkdir -p status relay-logs cores logs stats peers goaccess-db fabric
# The relay, GoAccess and the peer log run with no capabilities, so root must own what they write.
sudo chown root:ubuntu status relay-logs cores stats peers goaccess-db fabric && sudo chmod 2775 status relay-logs cores stats peers goaccess-db fabric
# The fabric node keeps its sequence numbers beside the certificate, whose own folder is read-only.
ln -s /etc/letsencrypt/live/aiomoqt-relay.marzresearch.net/{fullchain,privkey}.pem fabric/
printf 'moqadmin:%s\n' "$(openssl passwd -6)" > stats.htpasswd    # prompts for the password
sudo apt-get install -y logrotate    # minimal images lack it
sudo tee /etc/logrotate.d/aiomoqt-relay >/dev/null <<'ROT'
/home/ubuntu/aiomoqt-relay/logs/access.log {
    su root ubuntu
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
ROT
docker compose up -d
```

Certificate and firewall, once:

```sh
sudo apt-get install -y certbot python3-certbot-dns-cloudflare
sudo certbot certonly --dns-cloudflare --dns-cloudflare-credentials /etc/cloudflare/credentials.ini -d aiomoqt-relay.marzresearch.net
sudo iptables -I INPUT 5 -p tcp --dport 443 -j ACCEPT
sudo iptables -I INPUT 5 -p udp --dport 4443 -j ACCEPT
sudo iptables -I INPUT 5 -p udp -s <node address> --dport 4442 -j ACCEPT    # per fabric node that dials in
```

Add the same rules to `/etc/iptables/rules.v4` by hand, as under "Host tuning". The relay takes any
fabric node that reaches `peer-port`, so never open 4442 to everyone.

## Updating the host

`compose.yml` and `relay.toml` here are the live settings, except the fabric addresses: `peer` is only
in the host's `relay.toml`. A settings change goes into this directory in the same change as on the
host. Edit the host's file in place and run `docker compose restart relay` (`relay.toml`) or
`docker compose up -d` (`compose.yml`); don't copy `relay.toml` over, which would drop `peer`. A host
without the `fabric/` folder needs it first, with its links, as in the first-time setup.

Pages, `nginx.conf` and scripts are copied. `compare-live.sh` shows how the host differs from this
directory:

```sh
deploy/aiomoqt-relay/compare-live.sh    # run before and after
tar -C deploy/aiomoqt-relay -cf - nginx.conf peers.py dashboard_api.py relay-swap.sh relay-rollback.sh site | ssh ubuntu@aiomoqt-relay.marzresearch.net 'tar -C ~/aiomoqt-relay -xf -'
ssh ubuntu@aiomoqt-relay.marzresearch.net 'cd ~/aiomoqt-relay && docker compose restart web peers dashboard-api'
```

## Host tuning

Settings for any relay host (kernel buffers, NIC queues and qdisc, MTU, SR-IOV) are in
moq-test-harness's [HOST-TUNING.md](https://github.com/gmarzot/moq-test-harness/blob/main/HOST-TUNING.md). What follows is specific to this deployment.

The relay's picoquic worker threads are the bottleneck under fan-out, mostly per-packet kernel work,
so the host keeps other work from competing with them:

- **No connection tracking for the relay's port**, in the iptables `raw` table. The `INPUT` rule for
  UDP 4443 still admits the untracked packets. `/etc/iptables/rules.v4` holds curated Docker chains,
  so add the two rules to its `*raw` table by hand; `netfilter-persistent save` would capture
  transient container rules.

  ```sh
  sudo iptables -t raw -I PREROUTING -p udp --dport 4443 -j NOTRACK
  sudo iptables -t raw -I OUTPUT -p udp --sport 4443 -j NOTRACK
  sudo sh -c 'iptables-restore --test < /etc/iptables/rules.v4'    # after editing the file
  ```

- **The relay outranks everything else for CPU.** It runs its loop and three workers on all four CPUs
  (`cpuset: "0,1,2,3"`) at the top CPU weight (`cpu_shares: 262144`, cgroup `cpu.weight` 10000).
  GoAccess, the peer log and dashboard-api stay on CPU 0 at low weights, and SSH sessions (samplers,
  analysis, apt) run in `user.slice` at weight 10, so admin work gets only what the relay leaves.
  `host/relay-irq-affinity.sh` pins the NIC's queue interrupts to CPU 0, and
  `host/relay-irq-affinity.service` runs it at boot (irqbalance is off).

  ```sh
  sudo install -m 755 host/relay-irq-affinity.sh /usr/local/sbin/
  sudo install -m 644 host/relay-irq-affinity.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now relay-irq-affinity.service
  sudo systemctl set-property user.slice CPUWeight=10
  docker update --cpu-shares 262144 aiomoqt-relay    # applies the weight without a restart
  ```

## Bans

`host/relay-ban` keeps ban and allow entries in `access/access.toml`, the file the relay reads when
`relay.toml` sets `access-file`. Allow entries exempt an address from bans and from the relay's
limits. `--firewall` also drops the source's packets in the kernel, all but SSH, for floods. The
rule that checks the kernel set sits in the `raw` table only while a firewall ban exists. A
transient timer runs `relay-ban sync` at each expiry, and `relay-ban.service` runs it at boot.
`rules.v4` doesn't mention the set. relay-ban refuses a ban that covers an allow entry, this host,
a peer relay or a connected SSH client, or one wider than /16 without `--force`.

```sh
sudo apt-get install -y ipset
sudo install -m 755 host/relay-ban /usr/local/sbin/
sudo install -m 644 host/relay-ban.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now relay-ban.service

sudo relay-ban allow 192.0.2.10 --why "office"
sudo relay-ban add 198.51.100.0/24 --for 1d --why "reconnect loop" --firewall
sudo relay-ban del 198.51.100.0/24
relay-ban list
```

## Relay image

The relay runs aiomoqt from a checkout, usually the dev branch, built on the host from the repo's
`Dockerfile`, which installs the aiopquic it requires from PyPI. The build context has no `.git`, so
pass the version explicitly. Run `python -m setuptools_scm` in the checkout to get it.

```sh
tar --exclude=.git --exclude=certs -cf - . | ssh ubuntu@aiomoqt-relay.marzresearch.net 'rm -rf ~/aiomoqt-relay/build && mkdir -p ~/aiomoqt-relay/build && tar -C ~/aiomoqt-relay/build -xf -'
ssh ubuntu@aiomoqt-relay.marzresearch.net 'docker build --build-arg VERSION=<pep440> -t aiomoqt:<sha> ~/aiomoqt-relay/build'
```

To run an aiopquic build that is not on PyPI, layer its wheel on top. The cp312 aarch64 wheel comes
from aiopquic's `wheels-dry-run.yml` artifacts (`gh run download -R gmarzot/aiopquic`). A
`pip install git+…` of aiopquic cannot build, because its picoquic is prebuilt by `build.sh`.

```dockerfile
FROM aiomoqt:<sha>
COPY aiopquic-*.whl /tmp/
RUN pip install --no-cache-dir --no-deps --force-reinstall /tmp/aiopquic-*.whl && rm /tmp/aiopquic-*.whl
```

To run on our own Python build, make it once, then pass it as the base image and layer the wheel
for that Python. `compose.yml` needs 3.13 or later: with the default 3.12 image, remove `PYTHONMALLOC`.
`Dockerfile.python` builds CPython with clang 19 (tail-call interpreter, PGO, thin
LTO, no shared libpython), tuned for this host's Neoverse N1 cores. It takes all cores for
about 12 minutes, so build it with the relay idle.

```sh
ssh ubuntu@aiomoqt-relay.marzresearch.net 'docker build -t aiomoqt-python:3.14.10 -' < deploy/aiomoqt-relay/Dockerfile.python
ssh ubuntu@aiomoqt-relay.marzresearch.net 'docker build --build-arg PYTHON_IMAGE=aiomoqt-python:3.14.10 --build-arg VERSION=<pep440> -t aiomoqt:<sha>-py314 ~/aiomoqt-relay/build'
```

Then, in `~/aiomoqt-relay`, `./relay-swap.sh aiomoqt:<sha> [HHMMSS]` makes it the relay, at that
UTC time if one is given. It checks the image starts, records the live image, `relay.toml` and
`compose.yml` in `rollback/`, re-tags `aiomoqt:dev`, restarts the relay, and probes raw QUIC and
WebTransport until both connect (about 5 s, 2 s of it the drain).

`./relay-rollback.sh` puts back what the last swap recorded and restarts the relay the same way.
`./relay-rollback.sh --check` changes nothing: it shows the recorded image, that it starts, and
how the config differs. Run it after each swap.

## G5 pages

The pages are built from the fork gmarzot/moq-playa, branch `gmarzot-g5-dev`, which is forked from
openmoq/moq-playa:

```sh
pnpm -r build      # in the moq-playa checkout
tar -C examples/dist -cf - assets g5-broadcast g5-player | ssh ubuntu@aiomoqt-relay.marzresearch.net 'tar -C ~/aiomoqt-relay/site -xf -'
```

## Relay settings

`relay.toml` holds the relay's flags, mounted read-only and read with `--config`. Its keys are the
long flag names (`cache-bytes = 2147483648`, `catalog-probe = true`, lists for repeatable flags);
an unknown key is ignored with a WARNING naming it at startup, and a wrong type stops the relay
with an error naming it. Flags added to the
compose `command:` override the file. Port, certificate and transports stay in the `MOQT_*`
environment. After editing the host's file, run `docker compose restart relay`.

New subscribers are not refused for load. `max-subscribers = N` sets a fixed limit, not set here,
and `guard = "observe"` only logs and counts what the per-address limits would refuse (`on`
enforces them; `relay-ban`, under Bans, writes the `access-file`). Per-session caps bound each
session's requests. `status.json` reports `totals.admission` and `totals.queue_ms`, the median and
p90 viewer backlog in time at the track's rate.

`max-queue-age`, 5000 ms by default, keeps a viewer that close to live, counting what its QUIC
streams still hold. A viewer with no delivery timeout loses nothing: once its oldest unsent live
object is that old, its subscription ends with PUBLISH_DONE TOO_FAR_BEHIND, and a player may subscribe again at
the live edge (`sub_media --on-done resubscribe` does). A viewer with a delivery timeout is shed instead:
past its deadline (its OBJECT_DELIVERY_TIMEOUT, else `max-queue-age`) the relay drops whole groups, their
streams reset, and the viewer sees a freeze of up to one group. `status.json` reports shed data as
`shed_bytes`; the dashboard shows it on the Drops tile.

`workers = 3` runs three picoquic worker threads beside the event loop (Host tuning gives them the
CPUs), `gc-freeze = 10` freezes the heap every 10 s so full GC passes stay short, and
`stall-trace = 100` logs the loop's Python stack for any stall over 100 ms.

## nginx config

`nginx.conf` is bind-mounted as a single file. Replacing it gives it a new inode, and
`nginx -s reload` still reads the old one. After copying it, run `docker compose restart web`.

## Relay logs

`/private/` links the visitor reports and the relay logs. `/relay/logs/` tails the relay's
`--log-dir` behind the same password. `relay.log` rotates itself at 10 MB and keeps four old
files. `crash.log` holds only the runs that ended badly: a run's `RELAY: start` line stays there
with the faulthandler dump of a native crash or watchdog stall, or alone when the run was killed.
A run that exits cleanly takes its line back out, and the next start logs a WARNING in `relay.log`
when the run before it did not. It is not rotated, so trim it by hand if it grows.

In the log viewer, Shift- or Ctrl-click on "Load earlier" loads the whole selected file (up to
200,000 records). The counters count the restarts, errors, warnings and crash dumps shown; each click
steps to an earlier one. Level "warnings and errors" or "errors" shows only those lines.

Log level: the switch in the log viewer's toolbar turns DEBUG on or off (its POST body is
`{"debug": true}` or `{"debug": false}`) and logs `RELAY: debug logging on/off`; `docker kill -s USR1 aiomoqt-relay` steps INFO, DEBUG, TRACE, INFO and logs `RELAY: log
level <LEVEL>`. The switch reaches the relay's `--control` socket (`status/control.sock`) through
`/private/debug`, which needs the password and, for POST, an `X-Relay-Control: 1` header. Never
send SIGUSR2: it stops the relay.

Fanout: the switch beside it turns `--fanout` on or off in the running relay through
`/private/fanout`, the same way (`{"fanout": true}` or `false`), and logs `RELAY: fanout on` or `RELAY: fanout off, N fanouts
ended`. Off moves every subscriber back to its own send lane at once; on applies from each subgroup
that starts afterwards. A restart goes back to `fanout` in `relay.toml` (default off).

Drain: the control beside them moves every client off the relay without a restart, through
`/private/drain`, the same way. Give the relay to go to and a time limit; clients that connect
meanwhile are sent there too. Without a destination clients are told to leave and refused until the
drain ends. "Cancel drain" takes clients again; those that left do not come back by themselves.
The moq-fabric links and the upstream sessions stay up. Everything that is an ordinary client
leaves: publishers, viewers, the analytics sidecar, and another relay's `--upstream`.
On the host:

```sh
curl --unix-socket status/control.sock -X POST http://relay/drain -d '{"destination": "moqt://relay-b.example:4433", "timeout_ms": 30000}'
curl --unix-socket status/control.sock http://relay/drain
curl --unix-socket status/control.sock -X DELETE http://relay/drain
```

## dashboard-api

`dashboard_api.py` serves what the pages draw, so they no longer fetch whole status files. It is
Python's standard library only, on the unix socket `/run/dashboard-api/api.sock` in the
`dashboard-api` volume, which nginx proxies. It reads `status/status.json`, `status/platform.json`
and `peers/peers.db` (read-only) and parses each once per change; the Clients views are rebuilt at
most once a minute, with `peers.py`'s chart code.

| Route | What |
|---|---|
| `/api/relay` | header, gauges, tiles and namespaces; `?since=T` adds the samples after T |
| `/api/tracks` | track rows, `?ns`, `?sort`, `?limit`, `?offset`; `?since=T` adds their samples |
| `/api/platform` | host and relay-process detail; `?since=T` adds the samples after T |
| `/api/relay/stream` | server-sent events every 2 s: the relay view and the tracks of `?ns`, with their last samples |
| `/private/api/clients`, `/private/api/namespaces` | the Clients tables, `?q`, `?sort`, `?limit`, `?offset` |
| `/private/api/days`, `/private/api/charts?range=short\|long` | the Clients tiles, days table and charts |
| `/private/api/sessions/live` | live sessions with their addresses |

Public routes carry no client addresses, session IDs or moq-fabric peers. Routes under
`/private/api/` and the raw `/status/` files need the private password. If the service is down,
the pages say so and the relay is unaffected. To try the pages against copies of the files:

```sh
python3 deploy/aiomoqt-relay/dashboard_api.py --port 8791 --static deploy/aiomoqt-relay/site \
    --status-dir DIR --peers-db DIR/peers.db    # then http://127.0.0.1:8791/relay/
```

## moq-fabric page

`/private/fabric/` shows the relay's fabric node: its links with round-trip time, uptime and traffic
both ways, the relays it knows, the tracks it takes from or serves to the fabric, announcements
(published here, live, withdrawing, unreachable), subscriptions, the last 100 closed links and the
event log. It polls `GET /moq-fabric` and `GET /moq-fabric/events` on the control socket every 5 s
through `/private/moq-fabric`, behind the same password and read-only: nginx passes GET only, and
`/moq-fabric/peer` is not reachable. The public dashboard folds namespaces that only the fabric feeds
into one "via moq-fabric" line.

## OTLP events

The relay sends an event for each session and request, and each subscription's counters every 5 s,
to the analytics stack as OTLP (`otlp` keys in `relay.toml`, [docs/otlp.md](../../docs/otlp.md)): no
log lines, full client addresses and session UIDs, so only to a private collector. `otlp/env`, mode
0600, holds `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS` (the stack's key),
`OTEL_EXPORTER_OTLP_CERTIFICATE=/otlp/ca.pem`, and the relay's client certificate, which the collector
requires: `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE=/otlp/client.pem` and
`OTEL_EXPORTER_OTLP_CLIENT_KEY=/otlp/client.key`. `otlp/ca.pem` is the stack's CA, which needs a
`keyUsage` extension (Python 3.13 and later check strictly). `otlp` is mode 0711, so the relay, which
runs as root without capabilities, reads `ca.pem` and `client.pem` (mode 0644) but not `env`;
`client.key` is owned by root, mode 0400. The relay does not start if only one of the pair is set or
either fails to load. Without `otlp/env` the records go to `http://localhost:4318` and are dropped.
The landing page's "Data we record" says what is recorded; keep it in step.

## Core dumps

The relay runs with no core size limit and `./cores` mounted at `/cores`. Ubuntu pipes cores to
apport, which drops container crashes, so point the kernel at the mount (runtime only; reboot or an
apport restart resets it):

```sh
sudo sysctl -w kernel.core_pattern=/cores/core.%e.%p.%t
sudo install -d -m 1777 /cores    # cores of processes outside containers
```

The path resolves inside the crashing process's mount namespace. Cores are not rotated; keep the
image that produced one (`docker image ls aiomoqt`) for `gdb`, and delete them by hand.

## Checks, run on the host

```sh
curl -s https://aiomoqt-relay.marzresearch.net/api/relay | python3 -c 'import json,sys,time; s=json.load(sys.stdin); print(round(time.time()-s["generated"]), "s old,", s["totals"]["sessions"], "sessions")'
docker run --rm --network host --entrypoint python aiomoqt:dev -c 'import asyncio; from aiomoqt.tools import moq_interop_relay as r; print(asyncio.run(r._self_probe("127.0.0.1", 4443, True, 18, 8.0)))'
curl -s -o /dev/null -w '%{http_code}\n' https://aiomoqt-relay.marzresearch.net/stats/    # 401 without the password
curl -s -o /dev/null -w '%{http_code}\n' https://aiomoqt-relay.marzresearch.net/private/peers/    # 401 without the password
curl -s -o /dev/null -w '%{http_code}\n' https://aiomoqt-relay.marzresearch.net/private/moq-fabric    # 401 too
curl -s -o /dev/null -w '%{http_code}\n' https://aiomoqt-relay.marzresearch.net/relay/logs/files/relay.log    # 401 too
curl -s -o /dev/null -w '%{http_code}\n' https://aiomoqt-relay.marzresearch.net/status/status.json    # 401 too
curl -s -o /dev/null -w '%{http_code}\n' https://aiomoqt-relay.marzresearch.net/private/api/days    # 401 too
```

`docker logs aiomoqt-relay` shows a watchdog probe under `aiomoqt-watchdog/…` every 30 s. That is
expected, and the dashboard leaves it out.

## Taking it down

`docker compose down` stops everything; `docker stop aiomoqt-relay` stops just the relay.

On SIGTERM the relay drains: it refuses new sessions, sends every session GOAWAY with an empty
New Session URI (reconnect to the same address), waits up to 2 s (`--drain-timeout`) for them
to leave, then exits. `stop_grace_period: 15s` gives the drain room before Docker kills it.
`--goaway-uri URL` points peers at another relay instead, and the wait defaults to 5 s.
pub_media `--reconnect` redials at once on GOAWAY.
