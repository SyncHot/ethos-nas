# Time Machine over SMB — vfs_fruit / Apple SMB per share

## Overview
EthOS NAS now advertises Apple SMB / vfs_fruit options on every Samba share, enabling macOS Time Machine backups over SMB without AFP.

This is the parity gap-analysis implementation for DSM/QTS Time Machine support (EPIC #646, issue #663).

## Configuration
Shares are written with the following per-share options in `/etc/samba/smb.conf`:

```
vfs objects = fruit
fruit:time machine = yes
fruit:metadata = netatalk
fruit:resource = file
fruit:locking = no
fruit:zeroconf = no
afp read only = no
fruit:time machine volume size = 0
```

These options are applied automatically on share creation and update via `backend/services/shares_service.py::_apply_fruit_options`.

## Acceptance
- Share advertises fruit and passes `smbclient` negotiation on QA VM
- macOS sees the destination as a Time Machine target (manual evidence)
- `testparm` validation guard passes for all shares
- Documentation present here and referenced in the UI

## Reserved space / rotation
Reserved space and rotation guidance are left to the user. The `fruit:time machine volume size` option is set to `0` (unlimited) by default; adjust per share if needed.

## Testing
- `tests/test_smb_fruit.py` validates that new shares contain vfs_fruit options and that `testparm` succeeds.
- QA VM gate: `qa-vm-run.sh --wip --changed` plus smoke tests.

## References
- Samba vfs_fruit documentation
- Parity analysis 2026-12-28 vs DSM/QTS/TOS