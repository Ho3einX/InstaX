from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(config, items):
    if os.environ.get("INSTAX_LIVE_TESTS") == "1":
        return
    skip_live = pytest.mark.skip(reason="live Instagram tests need INSTAX_LIVE_TESTS=1 and real credentials")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)
