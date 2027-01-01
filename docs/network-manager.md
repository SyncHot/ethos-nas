# Network — LAN / Wi-Fi uplink choice

App: **Network** (`frontend/static/apps/network.js`, registry id `network`)
Backend: `backend/routers/network.py` → `backend/services/network_manager_service.py`
Root helper: `deploy/ethos-network` → `/usr/local/bin/ethos-network` (installed by
`setup_scripts/setup_service.sh`, declared in `deploy/provision.json`)

## User experience

The Network app now uses a shared shell with a 218 px rail containing five sections:
- **Overview** — throughput chart, top talkers, connection summary (gateway, DNS, active uplink tags) and EthOS servers.
- **Interfaces** — interface table with filter/sort, connection mode (LAN/Wi-Fi prefer) controls.
- **Wi-Fi** — Wi-Fi networks scan/connect (admin), read-only state for users.
- **Advanced** — bonds, VLANs, static routes, QoS bandwidth limits.
- **Remote & Power** — DDNS updater (admin) and Wake-on-LAN (read-only for users).

Each section renders only its own content, lazy-loads data on entry and stops pollers when left. The rail is collapsible on mobile.

The Network app keeps the existing Throughput, Interfaces and Connection cards and adds two panels:

- **Connection mode** — shows the active uplink (`LAN · <iface>` or `Wi-Fi · <ssid>`), the preferred
  mode and the wired/Wi-Fi state. Administrators get:
  - **Stay on LAN** — confirms that wired LAN is connected first, then disconnects Wi-Fi and disables
    autoconnect on EthOS Wi-Fi profiles. If wired LAN is down, the request is refused with `409` and
    Wi-Fi is left untouched.
  - **Use Wi-Fi: <ssid>** — re-activates the last connected (saved) EthOS Wi-Fi profile. Disabled until
    one exists.
  - LAN remains connected as a fallback while Wi-Fi is preferred: the helper never tears down the
    wired interface, and the Wi-Fi profile gets `ipv4.route-metric=50` / `autoconnect-priority=100`.

- **Wi-Fi networks** — scans nearby networks (`nmcli device wifi list --rescan yes`), shows signal,
  security label (`Open` / `WPA2` / `WPA3`), `Connected` / `Saved` badges. Administrators can:
  - **Connect** to an open network directly;
  - connect to a saved network with its stored profile (empty password → keyfile reuse);
  - connect to a new secured network through a password modal (`type=password`, validated 8–63 chars
    or a 64-digit hex key). The password is never stored by the UI and is sent only once in the POST
    body.
  - If a saved profile's password is rejected (`400`), the UI opens the password modal with a retry
    note so the user can enter a new password.
  - **Scan** refreshes immediately; failures show an inline error with **Retry**. Loading, empty and
    unavailable states are explicit.

- **EthOS servers** — discovers other EthOS boxes on the LAN through mDNS (`_ethos._tcp`, browsed
  with `avahi-browse --resolve --terminate`). Each peer shows its hostname, a clickable
  `http://<host>:<port>` link, the advertised `version` TXT record and a **This server** badge on
  the local box (matched by hostname/IP). **Refresh** re-browses immediately; results are cached
  ~8 s server-side. Loading, empty and unavailable states are explicit — when `avahi-browse` or the
  Avahi daemon is missing the card shows the reason instead of raw errors. Read-only for every
  logged-in user.

  **mDNS limitation:** multicast (5353/udp) is link-local — discovery never crosses VLANs or
  routers, and publishing the `_ethos._tcp` service itself is an OS-image concern (tracked in
  `ethos-os-release`). The UI states this in the empty/unavailable hints.

Non-admin users see read-only state: no action buttons, no admin scan request. Polling refreshes the
connectivity card every 10 s. The UI is English, matching the rest of the app.

### Unsupported hosts

If NetworkManager or `nmcli` is missing (for example the current EthOS OS image, which uses
`systemd-networkd`), the API returns `available: false` with a reason and the UI shows a clear
message instead of fake controls. The existing read-only endpoints (`/api/network/interfaces`,
`/api/network/status`, `/api/network/stats/history`) are unchanged and keep working.

## Architecture and file map

| Path | Role |
| --- | --- |
| `deploy/ethos-network` | argument-free root helper; JSON only from stdin (≤ 16 KiB), root-only, exact keys per action |
| `deploy/provision.json` | registers the helper + narrow `NOPASSWD: /usr/local/bin/ethos-network` rule |
| `setup_scripts/setup_service.sh` | installs/removes `/usr/local/bin/ethos-network` and builds `/etc/sudoers.d/ethos-nas` |
| `backend/services/network_manager_service.py` | helper calls via `sudo -n` (or direct path in tests), validation, preferences, scan cache, notifications |
| `backend/routers/network.py` | `GET /api/network/connectivity`, `GET /api/network/wifi/networks`, `POST /api/network/wifi/connect`, `POST /api/network/uplink`, `GET /api/network/peers` |
| `backend/services/peer_discovery_service.py` | `avahi-browse _ethos._tcp` runner + parser, self-filtering, ~8 s cache, graceful `available:false` fallback |
| `frontend/static/apps/network.js` | Connection mode + Wi-Fi networks panels, password modal, EthOS servers card, read-only/unavailable states |
| `tests/test_network_helper.py` | offline helper tests (mocked `nmcli`, keyfile mode, rollback, validation, no secrets in argv/response) |
| `tests/test_network_manager.py` | offline service/API tests (preferences, scan cache, role checks, error mapping, no password in logs) |
| `tests/test_network_ui.py` | mocked-API Playwright tests (admin, non-admin, unavailable, peers card states, mobile 390×844) |
| `tests/test_peer_discovery.py` | offline parser/service/API tests for `_ethos._tcp` discovery (mocked `avahi-browse`, cache, fallbacks, auth) |

## API

All `/api/network/*` endpoints require authentication (JWT Bearer). Mutating endpoints and scanning
require an **admin** (`403 {"detail": "Admin access required"}` for non-admin). Errors use the usual
`{"detail": "..."}` shape.

| Method | Path | Body / query | Returns |
| --- | --- | --- | --- |
| `GET` | `/api/network/interfaces` | — | `{interfaces:[{name,status,speed_mbps,ipv4,mac,bytes_sent,bytes_recv,bytes_sent_human,bytes_recv_human,packets_sent,packets_recv,errors_in,errors_out,drops_in,drops_out,kind,virtual}], total}` |
| `GET` | `/api/network/connectivity` | — | `{available, backend, reason, preferred, active_uplink, wired, wifi, last_ssid}` |
| `GET` | `/api/network/peers?refresh=1` | — (read-only for any logged-in user) | `{available, reason, peers:[{hostname, address, port, url, version, self}], scanned_at, cached}` |
| `GET` | `/api/network/wifi/networks?refresh=1` | admin | `{available, backend, reason, networks:[{ssid, signal, security, security_label, connected, saved}], scanned_at, cached}` |
| `POST` | `/api/network/wifi/connect` | admin; `{ssid, password?, security}` (`security` ∈ `open`, `wpa-psk`, `sae`) | fresh connectivity payload; `400` validation/auth failure, `409` mutation in progress |
| `POST` | `/api/network/uplink` | admin; `{mode: "lan"}` or `{mode:"wifi", ssid?}` | fresh connectivity payload; `409` when LAN is down or SSID is not saved |
| `GET` | `/api/network/interfaces/{name}/config` | — | `{interface, available, config:{dhcp,address,gateway,dns,mtu}, pending_confirm}` |
| `PUT` | `/api/network/interfaces/{name}/config` | admin; `{dhcp,address?,gateway?,dns?,mtu?}` | `{interface,available,config,pending_confirm}`; `400` validation, `409` concurrent mutation, `503` unavailable |
| `POST` | `/api/network/config/confirm` | admin | `{ok, confirmed}` |

Status mapping from the helper/service: validation or auth failure → `400`; state conflict / busy
mutation → `409`; helper/NetworkManager failure → `502`; helper unavailable → `503`; helper timeout
→ `504`.

Scan results are cached in-process for 10 s (`ETHOS_NETWORK_SCAN_CACHE_SECONDS`), capped at 40
networks, sorted connected-first then by signal. No BSSID or password fields are returned. Preferences
are stored in `<DATA_DIR>/network_prefs.json` (JSON store v1: `{preferred: "lan"|"wifi", last_ssid}`).
Mutations are serialised with a non-blocking lock (the second concurrent request gets `409`).

Peer discovery (`/api/network/peers`) shells out to `avahi-browse --resolve --terminate
_ethos._tcp` (6 s timeout, worker thread) and parses the resolved records: hostname (`.local`
stripped), first IPv4 address, port and the `version` TXT record. The local server is flagged
`self` by matching hostname/IP. Results are cached in-process for 8 s (`refresh=1` bypasses the
cache). A missing `avahi-browse`, a dead Avahi daemon or a timeout never fails the request — the
payload degrades to `{available: false, reason}` with an empty peer list. mDNS is link-local only:
peers on other VLANs/subnets are invisible by design.

## Root helper contract

`/usr/local/bin/ethos-network` takes **no arguments** and reads exactly one JSON request from stdin
(max 16 KiB). It refuses to run unless effective UID is 0 and rejects unknown/extra keys. Actions:

- `status` — availability, wired/Wi-Fi device state, active connections, saved SSIDs (no secrets).
- `scan_wifi` — `nmcli` terse parsing with escaping, deduplicated by SSID (best signal/connected
  preferred), security mapped to `open`, `wpa-psk`, `sae` or `unsupported` (WEP/802.1X).
- `connect_wifi` — validates SSID (1–32 UTF-8 bytes, no control characters) and password (8–63 chars
  or 64 hex); writes `/etc/NetworkManager/system-connections/ethos-wifi-<sha256(ssid)[:12]>.nmconnection`
  atomically with mode `0600 root:root`. The `psk=` line exists **only** in the keyfile — never in
  argv, environment, stdout or error details. Existing profiles are saved in memory so a failed
  `nmcli con up` restores the previous keyfile and previous active Wi-Fi. On success the profile gets
  `autoconnect=true`, `autoconnect-priority=100`, `ipv4.route-metric=50`; other `ethos-wifi-*`
  profiles get `autoconnect=false`. The wired LAN is never disconnected.
- `prefer_uplink` — `mode=lan` requires an active wired connection (otherwise `lan_unavailable`, no
  Wi-Fi teardown), then disconnects ONLY Wi-Fi and disables autoconnect on `ethos-wifi-*` profiles;
  `mode=wifi` activates the saved `ethos-wifi-*` profile without touching LAN.
- `get_interface_config` — reads systemd-networkd config for a given interface (managed file
  `10-ethos-managed-<iface>.network` or fallback search). Returns `{ok, available, backend, config}`
  with DHCP/static address/gateway/DNS/MTU. Requires `networkctl` availability.
- `set_interface_config` — validates interface name, IPv4 CIDR, gateway in subnet, DNS (max 3 IPv4),
  MTU 576–9000, writes `10-ethos-managed-<iface>.network` atomically mode `0600 root:root`, runs
  `networkctl reload`/`reconfigure <iface>`. Returns `{ok, pending_confirm}`. Auto-rollback after T
  seconds without confirmation is handled by the service layer.
- `confirm_interface_config` — acknowledges a pending change, cancels rollback timer.

Error details never include `nmcli` output verbatim if it could contain a secret; responses use
`{ok:false, error_code, detail}`. Mutations are serialised with a lock.

Error details never include `nmcli` output verbatim if it could contain a secret; responses use
`{ok:false, error_code, detail}`. Mutations are serialised with a lock.

## Security notes

- The helper is invoked as `sudo -n /usr/local/bin/ethos-network` with the JSON payload on stdin, so
  secrets never appear in the process arguments, sudoers line, environment or logs.
- `setup_scripts/setup_service.sh` validates the consolidated sudoers file with `visudo -cf`; the
  rule is argument-free and limited to this single helper.
- API responses and logs never include the Wi-Fi password, BSSID or raw `nmcli` secrets. The service
  logs only the SSID/mode and action outcome. Notification Center events (`source="network"`) are
  emitted for connect/uplink changes without password data.
- `network_prefs.json` contains only the preferred mode and last SSID; deleting it falls back to the
  LAN preference. EthOS keyfiles can be removed without affecting wired LAN.

## Bandwidth limits (QoS)

The Network app now exposes a **Bandwidth limits** card under Interfaces/Advanced.
- Admins can set an egress limit per physical interface (1–10000 Mbit) via `PUT /api/network/qos/{iface}`.
- Limits are persisted in `<DATA_DIR>/network_qos.json` and re-applied on service start.
- The root helper `deploy/ethos-network` implements `qos_list` (`tc qdisc show dev <if>`) and `qos_set` (`tc qdisc replace dev <if> root tbf ...` / delete).
- Non-admin users see read-only state.
- API: `GET /api/network/qos` (auth), `PUT /api/network/qos/{iface}` and `DELETE /api/network/qos/{iface}` (admin).

## Top talkers (traffic accounting)

The Network app now shows a **Top talkers** panel in the Overview section, powered by the existing traffic accounting service (`backend/services/traffic_accounting_service.py`).
- The panel displays top 5 devices (IP/MAC, RX/TX totals) and top 5 shares (SMB/NFS) aggregated over the selected window: 1 h (`minutes=60`), 24 h (`minutes=1440`) or 7 dni (`minutes=10080`).
- Data source is `GET /api/network/traffic/devices?minutes=...` (read-only for any authenticated user). The router limit for `minutes` was raised to 10080.
- States: loading skeleton, empty "collecting samples" when no samples exist yet, error with Retry button.
- The panel is read-only for all logged-in users; no admin check is applied.
- Traffic accounting samples are stored in `<DATA_DIR>/traffic_accounting.json` with ~7-day retention (interval 5 min, `_MAX_SAMPLES=2016`).

## Environment and tests

- `ETHOS_NETWORK_HELPER` / `ETHOS_NETWORK_VIA_SUDO` allow tests to point at a fixture helper and run it
  directly; production uses `/usr/local/bin/ethos-network` via `sudo -n`.
- `ETHOS_NETWORK_HELPER_TIMEOUT` is the helper timeout in seconds (default `100`, minimum `5`).
- `ETHOS_DATA_DIR` controls where `network_prefs.json` lives.
- Run:
  - `.venv/bin/python tests/test_network_helper.py`
  - `.venv/bin/python tests/test_network_manager.py`
  - `.venv/bin/python tests/test_network_ui.py`
  - `bash -n setup_scripts/setup_service.sh`
  - `.venv/bin/python tests/test_provision_helper.py`

## Rollback / recovery

- Choosing Wi-Fi never disconnects LAN; if a Wi-Fi connect fails, the old keyfile and previous
  active Wi-Fi are restored and backend preferences are not changed.
- `Stay on LAN` requires an active LAN first; a Wi-Fi-only host that loses connectivity can be
  recovered from the console with `nmcli con up <ethos-wifi-profile>`.
- Removing `/etc/NetworkManager/system-connections/ethos-wifi-*.nmconnection` and
  `<DATA_DIR>/network_prefs.json` resets Wi-Fi selection without touching wired LAN.
- Trigger rollback if provisioning fails, `visudo` missing, or `/api/network/interfaces` regresses;
  check `GET /api/network/status` and `GET /api/network/connectivity` after deploy.
