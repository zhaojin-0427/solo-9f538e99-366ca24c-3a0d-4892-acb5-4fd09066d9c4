"""Shared fixtures for the check-in service tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db  # noqa: E402


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "checkin.db"
    db.init_db(path)
    return path


@pytest.fixture()
def conn(db_path: Path):
    connection = db.connect(db_path)
    try:
        yield connection
    finally:
        connection.close()
