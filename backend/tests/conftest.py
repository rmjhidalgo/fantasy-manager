import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

# Use a throwaway data folder so tests never touch real data. Must run before `app` is imported.
os.environ["FM_DATA_DIR"] = tempfile.mkdtemp(prefix="fm_test_")
os.environ["FM_NO_BACKGROUND"] = "1"  # no NBA downloads or folder watching during tests

from app.db import Base, engine, init_db  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"

# The made-up data and the saved Yahoo pages are from week 6 (Nov 23-29, 2026). Code that asks for "now"
# (this week, games left, data age...) sees this moment, so the tests don't depend on the real date.
TEST_NOW = datetime(2026, 11, 26, 14, 0)  # UTC: Thu 11/26, 09:00 US Eastern


class _TestClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return TEST_NOW.replace(tzinfo=UTC).astimezone(tz) if tz else TEST_NOW


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    import app.main  # noqa: F401  (loads the app's modules)

    for name, module in list(sys.modules.items()):
        if (name == "app" or name.startswith("app.")) and getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", _TestClock)
    yield


def fixture(name_part: str) -> Path:
    """Find a saved Yahoo page in tests/fixtures by its exact name or part of its name."""
    if (FIXTURES / name_part).is_file():
        return FIXTURES / name_part
    matches = sorted(p for p in FIXTURES.glob("*") if name_part in p.name)
    if not matches:
        pytest.skip(f"fixture '{name_part}' not present (saved pages are private and not in git)")
    return matches[0]


def taken_pages() -> list[Path]:
    pages = sorted(FIXTURES.glob("Player List(Taken*"))
    if not pages:
        pytest.skip("taken-player fixtures not present")
    return pages


@pytest.fixture
def fresh_db():
    from app.importer import service

    init_db()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    del service
