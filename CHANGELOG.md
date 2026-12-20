# Changelog

All notable changes to unhoard are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Add a line under "Unreleased" in the same change that makes it;
[RELEASING.md](RELEASING.md) says how a release turns that section into a version.

## [Unreleased]

## [0.1.6] - 2026-12-20

### Fixed
- Extract the actual failure reason (`result`, `errors`, `error`, `message`, `subtype`) from non-zero agent CLI JSON
  and JSON-lines envelopes instead of truncating raw stdout at 300 characters inside leading usage/session metadata.

## [0.1.5] - 2026-12-13

### Fixed
- Release the SQLite writer lock before fetching the first bookmark page during sync so concurrent readers/writers are not blocked during X API requests.
- Create SQLite database, WAL, and SHM files with private `0600` permissions before WAL initialization.
- Fail closed on invalid Tailscale identity configuration instead of falling back to open access.
- Prevent auto-launch on the `print` target from silently marking top cards accepted or corrupting enrich JSON output.
- Preserve Omnigent sessions when first-message delivery is uncertain instead of deleting potentially live sessions.
- Prevent partial X API responses from advancing the incremental sync checkpoint.
- Claim pending bookmarks atomically before running paid enrichment passes so concurrent enrichers cannot double-spend.
- Sync no longer gets stuck reading `max_items` posts with `truncated=true` on every run after you un-bookmark
  the newest post it last saw: it now remembers the newest 20 ids of the last complete run and stops at one of them
  once the next post confirms it is still in place, so a re-bookmarked older post never hides newer ones.
- If a task starts but its reference cannot be saved on the card (for example, the database is locked), Go
  retries briefly, then reports the started session or process instead of saying the card is back in the queue.
  Auto-launch records this as an error and launches nothing more in that run, instead of stopping `unhoard enrich`.
- Automatic launch no longer ignores `auto_launch_max_running` when Omnigent's session list fails, times out or
  returns a malformed reply: nothing is started and the run reports `skipped: "capacity_unavailable"`.
- `unhoard enrich --limit 0` now processes no bookmarks, and negative limits are rejected.
- Only the TOML boolean `true` enables automatic launching in configuration. `status` now reports the same setting.

## [0.1.4] - 2026-12-04

### Added
- Opt-in automatic task launch after enrichment (`[launch] auto_launch = true`, `auto_launch_priorities`,
  `auto_launch_max_per_run`, `auto_launch_max_running`, plus `unhoard enrich --auto-launch` / `--no-auto-launch`),
  with a concurrency check against running Omnigent sessions so hosts are never overloaded.

### Fixed
- Both enrichment prompts now state explicit character bounds, and slightly over-length prose fields (`summary`,
  `why_saved`, `link_summary`, `title`, `brief`) are trimmed cleanly on a word boundary instead of failing the
  bookmark (extreme runaway payloads over 2x the limit are still rejected).
- `unhoard enrich --retry-errors` now processes fresh `pending` bookmarks before retrying older `error` rows.

## [0.1.3] - 2026-11-26

### Fixed
- When sending the first message to a newly created Omnigent session fails (for example during a brief server
  restart), `unhoard` now retries the cleanup `DELETE` request instead of giving up immediately, and reports the
  created session id in the error message if the empty session still cannot be deleted.

## [0.1.2] - 2026-10-21

### Fixed
- Go starts the agent in Omnigent. The session was created without a host, so it never ran, and the brief sat in
  its history without starting a turn. Go now binds the session to a host and sends the brief as its first message,
  as the Omnigent app does. If that message cannot be sent, the empty session is deleted and the card goes back to
  the queue.
- On macOS, `unhoard setup` and `context discover` no longer list the notes folder twice (`~/notes` and `~/Notes` are
  one folder there).
- Two unhoard processes starting at the same moment (for example the page and a scheduled sync) no longer fail
  with "database is locked" while the database is set up.

### Changed
- Without `[omnigent] host_id`, Go uses the one online Omnigent host, or with several the one named like this
  machine. `workspace` defaults to `~/unhoard-tasks` when that host is this machine. Set both to choose another
  machine or folder.
- The card page can now also be served by a reverse proxy under a path such as `/bookmarks/` (it uses relative
  URLs; the proxy must send `/bookmarks` on to `/bookmarks/`). Opening it directly works as before.

## [0.1.1] - 2026-10-19

### Added
- An Agent Skill (`npx skills add vicennial/unhoard`) and an `AGENTS.md`, so coding agents can install and run it.
- A README comparison with other X bookmark tools, and a FAQ.

### Changed
- Better package keywords, classifiers and project links on PyPI.

## [0.1.0] - 2026-10-19

First release: your agent turns saved X bookmarks into a short queue of tasks, and Go starts one.
- `unhoard sync` reads your bookmarks through the official X API (OAuth 2.0 login in the browser, no scraping).
- `unhoard enrich` has your own agent CLI write why you saved each post and a task it could do.
- The card page shows a few cards a day with Go, Later and Skip. Go starts a session in Omnigent, pipes the brief to a
  command you choose, or shows it.
- `uvx unhoard try` shows the page with fictional sample cards and touches none of your data.

[Unreleased]: https://github.com/vicennial/unhoard/compare/v0.1.6...HEAD
[0.1.6]: https://github.com/vicennial/unhoard/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/vicennial/unhoard/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/vicennial/unhoard/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/vicennial/unhoard/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/vicennial/unhoard/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/vicennial/unhoard/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/vicennial/unhoard/releases/tag/v0.1.0
