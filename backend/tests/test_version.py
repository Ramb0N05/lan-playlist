"""Version plumbing (V-01): version comes ONLY from backend/VERSION, is sent
in every response header and in the public status payload."""

import os
# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-version.db"

import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-version.db{_suffix}")
    if _p.exists():
        _p.unlink()

from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.version import get_version  # noqa: E402

VERSION_FILE = Path(__file__).resolve().parents[1] / "VERSION"


def test_version_read_only_from_version_file():
    expected = VERSION_FILE.read_text(encoding="utf-8").strip()
    assert get_version() == expected
    assert expected != "0.0.0-unknown"


@pytest.fixture()
def client():
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-version.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    session.close()


def test_every_response_carries_version_header(client):
    expected = VERSION_FILE.read_text(encoding="utf-8").strip()
    for path in ("/api/public/status", "/api/public/stats", "/api/nonexistent-404"):
        r = client.get(path)
        assert r.headers.get("X-App-Version") == expected, path


def test_public_status_exposes_server_version(client):
    expected = VERSION_FILE.read_text(encoding="utf-8").strip()
    r = client.get("/api/public/status")
    assert r.status_code == 200
    assert r.json()["server_version"] == expected
