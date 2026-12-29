# Immutable / Append-Only Backup Guard

## Overview
Hardlink snapshots are deletable by ransomware. The `protect` flag makes a schedule ransomware-resistant by applying filesystem immutability (`chattr +i`) to each generation and preventing retention prune.

## Configuration
Set `options.protect = true` per schedule (Backup Manager UI → Schedule → Options → Protect). When enabled:
- After each successful backup, the generation directory is made immutable recursively via `chattr -R +i`.
- Retention prune skips deletion of generations for this schedule.
- Manual deletion via the UI is blocked; unlock requires re-auth admin and audit log.

## Unlock Flow
POST `/api/backup/schedules/{id}/generations/{generation}/unlock` removes the immutable flag after admin re-auth and records an audit event `backup_generation_unlock`.

## Acceptance Criteria
- Protected job rejects snapshot deletion on QA VM.
- Unlock flow requires re-auth + audit.
- Documentation and tests exist.