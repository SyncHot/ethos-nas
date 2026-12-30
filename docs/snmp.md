# SNMP

SNMP agent support for external monitoring (parity with DSM/QTS/TOS).

## Scope

- UI configuration of net-snmp via `/api/snmp/config`
- Community strings, view restrictions, trap targets
- Export core metrics (load/disk/services) via extend scripts
- Optional traps for critical events

## Configuration

Config is stored in `<DATA_DIR>/snmp_config.json`.

Fields:
- `enabled`: bool
- `community_strings`: list of `{name, ro}`
- `view_restrictions`: list of `{name, oid, type}`
- `trap_targets`: list of `{host, port, community}`

## API

- `GET /api/snmp/config`
- `POST /api/snmp/config`
- `POST /api/snmp/apply`
- `GET /api/snmp/probe`

## Guard

Config validation is performed on update. Helper `/usr/local/bin/ethos-snmp-config` is required to apply changes to the system snmpd. The UI disables apply when helper is missing.

## QA

snmpwalk from host must return system + ethos MIB on QA VM.
Auth enforced with wrong community string.
Logs must stay clean during UI flows.