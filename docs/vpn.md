# VPN — WireGuard endpoint package (`ethos-vpn`)

Status: implemented · core **2.52.0** (`net_admin` capability) · package **ethos-vpn 1.0.0**
(in `~/apps/compose/ethos-packages`)

A WireGuard endpoint on the NAS for phones and laptops away from home. The EthOS core ships only the
policy exception it needs (a namespaced `NET_ADMIN` capability); the VPN itself is a package:
pinned `linuxserver/wireguard` container + a `python:3.12-alpine` control plane + a native window.

## Why a capability was needed

`services/compose_policy.py` rejected `cap_add`, `privileged` and `network_mode: host` for every
package. Kernel WireGuard needs `NET_ADMIN` to create `wg0` and its NAT rules — nothing else. So the
core gained a fifth manifest capability, `net_admin`, with the narrowest possible meaning:

| Allowed with `net_admin` | Still rejected for every package |
|---|---|
| `cap_add: ["NET_ADMIN"]` (that value only) | `privileged`, `network_mode: host`, `pid`/`ipc: host` |
| `sysctls`: `net.ipv4.ip_forward`, `net.ipv4.conf.all.src_valid_mark`, `net.ipv6.conf.all.forwarding` (`"0"`/`"1"`) | `devices:` (except the kvm/dri/nvidia exceptions), `security_opt`, `volumes_from` |
| | every other capability (`NET_RAW`, `SYS_ADMIN`, `ALL`, …) |
| | binds outside `/home`, `/mnt`, `/media`, the package dir and its data dir |

`NET_ADMIN` is granted inside the container's **own network namespace**. The container cannot see or
change the host's interfaces, routes, UFW rules or Caddy — verified by the policy tests
(`tests/test_package_logic.py`, section “Compose policy — net_admin exception”).

## File map

| What | Where |
|---|---|
| Manifest (native UI, loopback 8105) | `ethos-packages/ethos-vpn/manifest.json` |
| Compose (wireguard + control plane) | `ethos-packages/ethos-vpn/docker-compose.yml` |
| Control plane API (stdlib `http.server`) | `ethos-packages/ethos-vpn/server/app.py` |
| Peer store, validation, config rendering | `ethos-packages/ethos-vpn/server/peers.py` |
| X25519 + wg key encoding | `ethos-packages/ethos-vpn/server/keys.py` |
| Watcher: `wg setconf` + status dump | `ethos-packages/ethos-vpn/server/apply-peers` |
| Native window | `ethos-packages/ethos-vpn/frontend/app.js` |
| Package tests (84 checks, no Docker) | `ethos-packages/ethos-vpn/tests/test_vpn.py` |
| Capability gate | `backend/services/compose_policy.py`, `backend/services/package_schema.py` |
| Policy guard tests | `tests/test_package_logic.py` |
| Capability docs | `docs/packages.md` → Capabilities |

## How it works

```
phone ── UDP 51820 ──► [ethos-vpn]  wg0 + NAT (its own netns, cap_add: NET_ADMIN)
                            │  ▲
                  /config/ethos/peers.conf  ·  status.txt
                            ▼  │
                       [ethos-vpn-ui]  python:3.12-alpine, no capability
                            ▲  │ 127.0.0.1:8105
   EthOS window  ◄── /api/packages/ethos-vpn/proxy/ ──┘
```

1. The window (or `curl`) writes a peer: keys are generated on the NAS (`server/keys.py`, RFC 7748
   X25519 — pinned to the RFC vectors in the tests) and the full configuration is rendered into the
   shared volume.
2. The watcher inside the WireGuard container polls that file every 4 s and applies it with
   `wg setconf`, then writes `wg show wg0 dump` back — that is how the window shows handshakes and
   transfer counters without ever holding a capability itself.
3. `wg setconf` replaces the **whole** device config, so the rendered file restates `PrivateKey` and
   `ListenPort` from the container's own key file. A peer file without an `[Interface]` section is
   refused by the watcher (this exact mistake would silently wipe the server key — it was hit and
   fixed during the first end-to-end run).
4. The container gets the server address as `10.8.0.1/32` (the image adds it without a prefix), so
   **no route to `10.8.0.0/24` exists**. Without it, replies un-NAT-ed to the peer's tunnel address
   fall through the default route and the peer "connects" but reaches nothing — measured as 87 KiB
   received / 220 B sent with 0 packets in `FORWARD (* → wg0)`. The watcher therefore re-asserts
   `ip route replace 10.8.0.0/24 dev wg0` every cycle (package 1.0.1), which also heals a container
   restart.
5. The control plane never learns the server private key through the API: it reads it from the shared
   volume, uses it once to render, and never returns or logs it.

### Peer model

`<DATA_DIR>` equivalent inside the package volume: `vpn-data:/data/peers.json` (mode 0600, atomic
write, `{version, settings, peers[]}`). Each record keeps the client private key and preshared key —
the `.conf` has to be downloadable again later — and the API returns `public_view()` instead, which
never contains them.

Per-peer mode:

| Mode | Client `AllowedIPs` | Effect |
|---|---|---|
| `split` (default) | `10.8.0.0/24, <lan_subnet>` | home LAN + NAS only; normal browsing stays local |
| `full` | `0.0.0.0/0` | all IPv4 traffic exits at home (the phone keeps native IPv6 — documented, not tunnelled) |

### API (control plane, loopback 8105, reached through the EthOS package proxy)

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | manifest healthcheck: watcher state, server key, peer count |
| GET | `/api/state` | settings, peers (public view + live counters), usage, server key, watcher |
| GET | `/api/peers/config?id=` | `text/plain` WireGuard config (curl/exports) |
| POST | `/api/peers` | create `{name, mode, dns?, address?, psk}` → returns the config once |
| POST | `/api/peers/update` | rename, switch mode, DNS, address, rotate/remove preshared key |
| POST | `/api/peers/delete` | `{id}` — revokes the key immediately |
| POST | `/api/peers/config` | JSON `{name, filename, config}` — `ctx.proxy()` only returns JSON |
| POST | `/api/settings` | endpoint host/port, LAN subnet, DNS defaults, MTU (`wg_subnet` is read-only) |
| POST | `/api/apply` | re-render and re-apply |
| GET | `/api/logs?limit=` | watcher apply log + last dump |

Only GET/POST; anything else answers 405. Server-side validation: peer names
`^[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}$` and unique, 100 peers max, IPv4-only CIDRs and resolvers,
address must be free inside the tunnel subnet and never the server address.

## Network wiring (operator, all reversible)

| Step | Where | Note |
|---|---|---|
| A record `vpn.myserver.pl` → WAN IP | existing DDNS | the endpoint name in every client config |
| Caddy route `vpn.myserver.pl → host.docker.internal:9000` | Domains app → Routes | so EthOS (with the VPN window) is reachable over HTTPS from abroad; Caddy validates before applying and the 17 existing routes are untouched |
| `allow 51820/udp` | Firewall & Access Control | a Docker-published UDP port is DNAT-ed ahead of UFW anyway; the router forward is the real gate |
| forward `UDP 51820` → NAS | router | the only new inbound port |
| Always-on VPN + block connections without VPN | Android settings | so a failed tunnel never leaks traffic |

**Reaching the NAS itself over the tunnel is host-input traffic, not forwarded traffic.** The peer
leaves `wg0` inside the container and is SNAT-ed to the container's Docker subnet, so `sshd` sees
`SRC=<docker subnet>` (e.g. `192.168.16.0/20`), never `10.8.0.2` and never the LAN. With UFW enabled
and default-deny input, that connection is dropped — the tunnel is healthy (51820/udp is a
Docker-published port, DNAT-ed ahead of UFW) but `ssh myserver.pl` from the phone hangs or is
refused. EthOS allows its own Docker subnets with the `ethos-docker` baseline
(`docs/firewall-access-control.md`); on a core without it the fix is
`ufw allow from <docker subnet> to any port 22 proto tcp`. `vpn.myserver.pl` (443 → Caddy → 9000)
keeps working meanwhile because 443/9000 are open from anywhere and SSH is not. With a **full**
tunnel this also means the traffic to your own public domain hairpins through the router — routing
the peer to the LAN address directly avoids the hairpin but hits the same firewall rule.

Rollback: uninstall the package (containers + `vpn-config`/`vpn-data` volumes, i.e. the server keys),
delete the firewall rule, delete the Domains route. The core change is a normal release and the
updater keeps its 90 s health probe and auto-rollback.

## Verification

```bash
# core
.venv/bin/python tests/test_package_logic.py          # 132 checks, incl. the net_admin matrix
.venv/bin/python run_tests.py --filter package        # package suite (2 pre-existing Playwright
                                                      # UI failures need ETHOS_TEST_PASSWORD/browser)
# package
cd ~/apps/compose/ethos-packages/ethos-vpn && python3 tests/test_vpn.py   # 84 checks
cd ~/apps/compose/ethos-nas && .venv/bin/python scripts/ethos-pack lint --repo ~/apps/compose/ethos-packages
```

End-to-end run on 2026-12-06 (`docker compose -p vpntest up -d`, image
`linuxserver/wireguard:1.0.20260223-r0-ls132`): both containers healthy, peer created through the
API, applied by the watcher in ~4 s, visible in `wg show wg0`, `.conf` downloaded (350 B), peer
deleted and gone from `wg show`, stack removed with `down -v`.

## Status

- [x] Core capability `net_admin` + policy gate + guard tests + docs
- [x] Package manifest, icon, compose (pinned image, caps, limits, healthchecks), README
- [x] Control plane: peers, keys, config rendering, live status, logs
- [x] Watcher: `wg setconf` apply + `wg show` status, interface-section guard
- [x] Native window (shared shell, light + dark, Overview/Peers/Settings/Diagnostics)
- [x] Package tests (84 checks) and `ethos-pack build/lint/sign/verify`
- [x] End-to-end compose run on the NAS host
- [x] DNS: `vpn.myserver.pl` already resolves to the WAN IP (zone wildcard), so ACME HTTP-01 works
- [x] Domains route `vpn.myserver.pl → 172.17.0.1:9000` (`r_8804f640`, preserve_host) — added
      2026-12-06 through the Domains control plane; Caddy issued a Let's Encrypt certificate
      (89 days) and `https://vpn.myserver.pl` answers EthOS (200 on `/`, 401 on `/api/*`)
- [ ] Install on the production NAS (needs the 2.52.0 core restart) — operator
- [ ] UFW `allow 51820/udp` + router UDP 51820 forward — operator (sudo/UI, router)
- [x] SSH from a peer with UFW enabled: `ethos-docker` baseline (core 2.52.3) allows the host's Docker
      subnets, which is where the SNAT-ed peer traffic arrives
- [ ] Phone handshake from mobile data — operator

## Deferred

- QR codes in the window (config download/copy only today).
- IPv6 inside the tunnel (`fd00::/8` addressing) — would need a second address per peer.
- Per-peer bandwidth caps and expiring peers.
- A built-in DDNS updater (still the missing half of `TODO.md` F-07).
