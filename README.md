# lan-playlist (windKanal)

> **AI notice:** This repository was generated with the assistance of an AI coding agent (Mistral AI, Vibe Code) and reviewed by the repository owner.

Self-hosted LAN playlist management for a multi-day LAN party: guests submit Spotify songs under a per-day time budget, a dedicated playback PC plays the shared playlist 24/7 via its own Spotify Premium account, and an admin monitors and controls everything.

Components:

- `backend/` - FastAPI backend (REST API, SQLite, scheduler, Spotify Web API client), serves the built frontend
- `frontend/` - React/TypeScript SPA (shadcn/ui + Tailwind, TanStack Query, recharts)
- `daemon/` - small Python daemon running on the playback PC (process supervision, OS-level media control, HTTP listener)

See the sections below for setup. Operates LAN-only by design (NFR-001, NFR-002); do not expose it to the internet.

## Quick start

```bash
cp .env.example .env   # fill in values
 docker compose up --build
```

See [Setup](#setup) for the full step-by-step guide.

## Setup

(TBD - completed in implementation step 9: environment, Docker Compose, first admin, Spotify app + both accounts, daemon install, device token.)

## Playback PC checklist (ANF-111)

(TBD)

## Pre-event checklist (NFR-015)

(TBD)

## Development

(TBD)

## License

0BSD - see [LICENSE](LICENSE).
