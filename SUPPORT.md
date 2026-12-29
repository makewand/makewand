# Support Policy

## Supported release line

| Version line | Status | Notes |
| --- | --- | --- |
| `master` (source install, reports `v4.0.0`) | Supported | Has every fix and security protection; the line [SECURITY.md](SECURITY.md#release-status--发布状态) describes |
| `v3.3.x` | Unsupported | Last tagged release (2026-10-25). It still ships the Go TUI, server and engine and the Python pipeline that v4.0.0 removed; fixes made since then are on `master` only. Install from source instead |
| `< v3.3.0` | Unsupported | No backports |

## What support means

- Critical bug fixes
- Security fixes
- Release pipeline reliability fixes

The project is in maintenance mode (since 2026-10-24): no new features, only
correctness, security, recovery and compatibility fixes.

## Upgrade recommendation

Install or update from `master` with `./scripts/install.sh`. It builds into a
versioned directory, switches atomically and keeps the previous install for
rollback.

## End of support

When a new minor line is published (for example `v4.1.x`), previous minor lines
may be marked unsupported.
