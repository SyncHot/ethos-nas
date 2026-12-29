# Remote Access Wizard

Kreator dostępu zdalnego (DDNS+port / Tailscale / WG) z testem końcowym.

## Overview
Aggregates DDNS, WireGuard package, Tailscale and port reachability into a wizard flow with readiness checks and final test.

## API
- GET /api/remote-access/status
- POST /api/remote-access/refresh
- GET /api/remote-access/readiness?option=wireguard
- POST /api/remote-access/wizard/option
- POST /api/remote-access/test

## UI
Network app → Remote Access Wizard card (admin only). Shows option, DDNS enabled, port open, WireGuard installed, readiness.

## File map
- backend/services/remote_access_service.py
- backend/routers/remote_access.py
- frontend/static/apps/network.js (remote access card)
- tests/test_remote_access_wizard.py

## Status
- [x] Service aggregator created
- [x] Router mounted
- [x] UI card added
- [ ] QA VM gate