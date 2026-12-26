"""`pytest --compact` runs every market in the tests the way a host with little memory
does (agentsquare/market/compact.py): same tests, same answers."""

from __future__ import annotations

import pytest

from agentsquare.market import service


def pytest_addoption(parser):
    parser.addoption("--compact", action="store_true", help="run markets in compact mode")


@pytest.fixture(autouse=True, scope="session")
def compact_everywhere(request):
    if not request.config.getoption("--compact"):
        yield
        return
    plain = service.MarketService.__init__

    def compact(self, *args, **kw):
        plain(self, *args, **{"compact": True, **kw})

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service.MarketService, "__init__", compact)
        mp.setattr(service, "SAVE_EVERY", 3)
        yield
