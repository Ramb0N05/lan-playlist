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

## CI (C-01..C-02)
C-01: All automated tests run in GitHub Actions; after each push, check workflow results and fix until green.
C-02: Workflows: `ci` (pytest backend+daemon with mocks, vite build), `container` (docker build + compose + smoke), `ui-tests` (Chromium DOM checks, screenshot per case as artifact), `windows-daemon` (daemon Windows paths + PyInstaller exe).

## Secrets (X-01)
X-01: No secrets in the repo; `.env` is gitignored, `.env.example` holds placeholders only (NFR-011).
