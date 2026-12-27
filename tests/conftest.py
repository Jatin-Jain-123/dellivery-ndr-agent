import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import clock, db, tms  # noqa: E402
from app.config import settings  # noqa: E402
from evals.fake_tms import FakeTMS  # noqa: E402

MONDAY = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)  # Mon 09:30 IST
SATURDAY = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)  # Sat 09:30 IST


@pytest.fixture
def fake():
    settings.llm_enabled = False
    settings.eval_hooks_enabled = True
    settings.ops_allow_open = True  # tests drive the ops API without a token; auth is tested separately
    settings.ops_token = ""
    settings.opt_out_scope = "phone"
    settings.db_path = ":memory:"
    clock.freeze(MONDAY)
    db.connect(":memory:")
    f = FakeTMS()
    tms.configure_for_tests(f.transport, rpm=0, backoff_base=0.0, max_attempts=8)
    yield f
    clock.freeze(None)
    tms.configure_for_tests(None)


@pytest.fixture
def client(fake):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        db.connect(":memory:")  # lifespan opened settings.db_path; keep tests isolated
        yield c
