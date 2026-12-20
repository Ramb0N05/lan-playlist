# AGENTS.md — lan-playlist

Conventions and instructions for agentic work on this repository. One statement per ID; IDs are stable.

## Language (L-01)
L-01: Code identifiers, comments, README, and terminal output are English (NFR-009); UI texts are German with real umlauts (NFR-010).

## Spec (S-01..S-03)
S-01: The original specification is versioned at `spec/v1.md`; the current delta spec is `spec/new.md`. On conflicts, the spec wins for domain questions.
S-02: Git workflow: commit directly to `main`, granular commits per change, commit messages name the implemented ANF-/NFR-IDs.
S-03: Tests never call the real Spotify API; every Spotify call in tests and CI is mocked. Exception (block 12): open-meteo and the JPL ephemeris (de421.bsp) may be called for real ONLY in the dedicated CI integration job (.github/workflows/integration.yml); all local unit tests mock them.

## Versioning (V-01..V-05)
V-01: Each component (backend, daemon, frontend) has exactly one `VERSION` file in its directory; all version info is read only from there.
V-02: At most ONE version bump per component per turn, regardless of level.
V-03: Patch = fixes only, intended behavior unchanged; Minor = intended behavior changes; Major = breaking changes/restructuring — always ask in chat first, never bump automatically.
V-04: Explicit pin/jump/downgrade on request: always ask for justification and document it (pin: until lifted; jump/downgrade: permanently).
V-05: Backend sends its version with every response (X-App-Version header); frontend shows its own and the backend version in the nav.

## Structure (R-01..R-02)
R-01: Repository layout follows spec section 21 (`backend/`, `daemon/`, `frontend/`, `spec/`, workflows in `.github/workflows/`).
R-02: One Docker container via `docker-compose.yml`; SQLite in a volume; LAN-only, no reverse proxy, no public exposure.
R-03: The daemon heartbeat (ANF-107) carries `log`/`log_ack` (MOD-130) and, in waveform mode `daemon` (D-470..D-473), `waveform_samples`/`waveform_ack` plus the `waveform_record_requested` request - see the README daemon section.
R-04: The README contains no project notes and no references to notes - no pointers to `spec/`, `calibration_report.md`, internal IDs (ANF-/NFR-/D-/MOD-) as explanation, and no "see section X" cross-references. It is written for people unfamiliar with the project: they should understand which functions the program provides and be able to follow the installation step by step. The change history lives only in `spec/new.md`.

## CI (C-01..C-03)
C-01: All automated tests run in GitHub Actions; after each push, check workflow results and fix until green.
C-02: Workflows: `ci` (pytest backend+daemon with mocks, vite build), `container` (docker build + compose + smoke), `ui-tests` (Chromium DOM checks, screenshot per case as artifact), `windows-daemon` (daemon Windows paths + PyInstaller exe).
C-03: Agent CI polling protocol (adaptive, no blind waits). Every job records `started`/`finished` epoch seconds and writes one JSON line per job to `$GITHUB_STEP_SUMMARY` and to the artifact `ci-timing-<job>` (file `ci-timing/ci-timing-<job>.json`, retention 30 days): `{"workflow","job","conclusion","duration_sec","started_at","finished_at"}`.
  1. List runs: `gh run list --repo Ramb0N05/lan-playlist --branch main --limit 20 --json databaseId,name,status,conclusion,createdAt,updatedAt`
  2. Job durations: `gh run view <run-id> --json jobs --jq '.jobs[] | {name, conclusion, startedAt, finishedAt}'`; alternatively download the `ci-timing-*` artifacts and read `ci-timing.json`.
  3. Expected duration per job = median of (finishedAt - startedAt) over the last 10 completed runs of that job; fallbacks: ci 360 s, container 600 s, integration 300 s, windows 600 s.
  4. Adaptive polling: elapsed = now - startedAt of the run; expected = expected duration; remaining = expected - elapsed; poll interval = clamp(remaining / 4, 5 s, 30 s) while remaining > 0, then every 10 s. Never fixed blind waits. Example: with expected 360 s do not wait 9 minutes straight; poll wider early and tighter near the expected finish.
  5. Hard limit: 2 * expected + 600 s. If the run is still `running` at the hard limit, run `gh run rerun <run-id>` exactly once, keep polling, then report to the user. Documented negative example: an agent waited 290 s, the job was still running, then waited a blind 240 s more; the job finished after ~340 s - about 200 s wasted.
  6. C-01 stays: after every push, poll until all affected workflows have conclusion `success` or the hard limit is reached.

## Secrets (X-01)
X-01: No secrets in the repo; `.env` is gitignored, `.env.example` holds placeholders only (NFR-011).

## Plugins (PLG)
Plugin system requirements live in `spec/new.md` under the PLG-ANF-001..PLG-ANF-011 ID series; the conventions below are binding for all plugin code.

- PLG-C-01 (manifest schema): every plugin package is a zip with a mandatory `plugin.toml` manifest. `[plugin]` keys: `id` (unique, kebab-case), `name`, `version` (semver), `kind` (`python`|`javascript`|`config`|`theme`), `targets` (subset of `backend`|`daemon`|`frontend`), optional `signature` (`ed25519:<hex>`), `restart_required` (default false). Plus `[[modules]]` (target, entry, hooks), `[config_defaults]`, `[ui]` (flag, color, icon, priority; `icon` is a file path relative to the package, e.g. `icons/zaag.svg`). The per-plugin config keys `ui_color` (hex string) and `ui_icon` (inline SVG string) override the `[ui]` color/icon server-side. JavaScript plugins are frontend bundles only (DEC-2): backend and daemon receive only python, config and theme plugins.
- PLG-C-02 (signature policy): optional detached ed25519 signature in `signature.asc` over the SHA-256 of the zip content without `signature.asc`. If `signing_pubkey` is configured, only signed packages load unless `allow_unsigned = true` AND an admin approves in the admin tab; without a configured key the admin upload is the trust anchor (LAN-only). Pinning via `pin_version` in `state.json`; downgrades only with documented justification (analog V-04).
- PLG-C-03 (hook list): backend hooks `router`, `middleware`, `scheduler.job`, `event`, `service.override`, `db.migrate`, `admin.ui`; daemon hooks `listener.command`, `heartbeat.field` (byte-limited, max 16 KB per field), `analysis.detector`, `capture.stage`, `config.keys`; the daemon `plugin_control` command additionally accepts action `config` (stores a per-plugin config override in the daemon state.json, read lazily by the analysis config provider). Frontend hooks via the `admin.ui` descriptor plus JS bundle: `admin.tab`, `route`, `feature.flag`, `theme`, `component.override`. Analysis endpoints are an internal Python API inside the daemon process only, never an HTTP bridge on the listener (DEC-3).
- PLG-C-04 (S-02 suspended for the plugin-system run): during the phased plugin-system implementation (PHS-0..PHS-7), S-02 is suspended: changes land on `plugin-system/phs-<n>-*` branches, one push per phase, one PR per phase against `main`, merged only after green CI. Direct-to-main commits resume after the run. Commit messages name the PLG-ANF-ID they implement.
