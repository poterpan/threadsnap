import json
from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def fx():
    return load_fixture


@pytest.fixture
def parsed(fx):
    from threadsnap.providers.public_web.parser import parse_scripts

    def _p(name):
        d = fx(name)
        return parse_scripts(d["scripts"], d["source_url"], collected_at="2026-01-01T00:00:00Z")

    return _p
