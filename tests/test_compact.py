"""Hosts that restart often: a start from a saved state must give the same market."""

from __future__ import annotations

import json

import pytest

from agentsquare.exchange.protocol import MsgType
from agentsquare.market import compact, service
from agentsquare.market.api import create_market_app
from agentsquare.market.service import JournalError, MarketService

from .test_market import TOKEN
from .test_neighbourhood import CONFIG, Street


class SmallStreet(Street):
    def start(self) -> None:
        from fastapi.testclient import TestClient

        self.service = MarketService(self.db, CONFIG, now=self.clock, compact=True)
        self.web = create_market_app(self.service, TOKEN)
        self.http = TestClient(self.web, follow_redirects=False)


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SAVE_EVERY", 4)
    street = SmallStreet(tmp_path / "market.db")
    yield street
    street.service.close()


def picture(svc: MarketService) -> str:
    """Everything the exchange knows, except how long ago it was asked."""
    ex = svc.exchange
    keep = {k: v for k, v in vars(ex).items() if k not in ("clock", "audit")}
    return repr((keep, len(ex.audit), ex.audit.head, svc.config, svc.stock, svc._now, svc.version))


def full(st: Street) -> MarketService:
    """The same database, read the slow way: every command again, from the first."""
    return MarketService(st.db, CONFIG, now=st.clock)


def test_a_saved_state_gives_the_same_market_as_the_whole_journal(st):
    for i, price in enumerate((48, 45, 52)):
        d = st.agreed(price, neg=f"n{i}")
        st.bram.decide(d["deal_id"], True)
        whole = full(st)
        assert st.service.saved_at > 0
        before = picture(st.service)
        st.restart()
        assert picture(st.service) == before
        assert picture(whole) == before
        assert [e.hash for e in whole.exchange.audit.entries] == [
            e.hash for e in st.service.exchange.audit.entries
        ]
        whole.close()
    # And it goes on trading.
    assert st.sara.decide(st.sara.deals()[-1]["deal_id"], True)["ok"]


def test_a_start_replays_only_what_came_after(st, monkeypatch):
    st.agreed()
    seen = []
    apply = MarketService._apply
    monkeypatch.setattr(
        MarketService, "_apply", lambda self, k, b: (seen.append(k), apply(self, k, b))[1]
    )
    st.restart()
    assert len(seen) == st.service.version - st.service.saved_at < 4


def test_new_code_or_a_damaged_save_means_the_whole_journal(st, monkeypatch):
    st.agreed()
    before = picture(st.service)
    st.service.db.execute("UPDATE checkpoint SET data = x'00' WHERE part = 0")
    st.restart()
    assert picture(st.service) == before
    monkeypatch.setattr(compact, "code_mark", lambda: "newer")
    assert st.service.saved.load() is None
    st.restart()
    assert picture(st.service) == before


def test_an_edited_journal_is_still_noticed(st, monkeypatch):
    st.agreed()
    st.service.db.execute("UPDATE journal SET body = replace(body, '4', '5') WHERE kind='message'")
    monkeypatch.setattr(compact, "code_mark", lambda: "newer")  # as after any update
    with pytest.raises((JournalError, ValueError)):
        st.restart()


def test_a_journal_that_lost_its_end_is_not_covered_up(st):
    st.agreed()
    saved = st.service.saved_at
    st.service.db.execute("DELETE FROM journal WHERE seq >= ?", (saved,))
    st.restart()  # the save no longer fits, so it does not count
    assert st.service.version == saved - 1


def test_an_edited_audit_row_shows_at_the_operators_desk(st):
    st.agreed()
    log = st.service.exchange.audit
    assert log.verify() == (True, None)
    st.service.db.execute("UPDATE audit SET actor = 'mallory' WHERE seq = 3")
    st.restart()
    assert st.service.exchange.audit.verify() == (False, 3)


def test_a_long_journal_is_read_in_parts(st):
    st.agreed()
    before = picture(st.service)
    st.service.db.execute("DELETE FROM checkpoint")
    st.service.close()
    svc = MarketService(st.db, CONFIG, now=st.clock, compact=True, at_once=5)
    assert not svc.ready and svc.version == 5
    with pytest.raises(JournalError):
        svc.run("tick", {})
    turns = 1
    while not svc.catch_up():
        turns += 1
    assert turns >= 2 and picture(svc) == before
    # A host that stops it half way does not begin again.
    svc.db.execute("DELETE FROM checkpoint")
    svc.close()
    svc = MarketService(st.db, CONFIG, now=st.clock, compact=True, at_once=5)
    svc.close()
    svc = MarketService(st.db, CONFIG, now=st.clock, compact=True, at_once=5)
    assert svc.version == 10
    svc.close()
    st.start()


def test_a_command_that_fails_half_way_leaves_nothing(st, monkeypatch):
    st.agreed()
    before, rows = picture(st.service), len(st.service.exchange.audit.entries)
    db = st.service.db

    class Full:
        def execute(self, q, *a):
            if q.startswith("INSERT INTO journal"):
                raise OSError("disk full")
            return db.execute(q, *a)

    st.service.db = Full()
    with pytest.raises(OSError):
        st.service.run("halt", {"halted": True, "why": ""})
    st.service.db = db
    assert picture(st.service) == before
    assert len(st.service.exchange.audit.entries) == rows


def test_what_the_operator_sees_is_the_same_both_ways(st):
    lid = st.sell()
    st.move(st.buyer, MsgType.RFQ, "n1", st.seller.id, lid, 900)
    st.move(st.buyer, MsgType.RFQ, "n1", st.seller.id, lid, 45)
    st.move(st.buyer, MsgType.ACCEPT, "n1", st.seller.id, lid, 45)
    whole = full(st)
    a, b = st.service.exchange.audit, whole.exchange.audit
    assert a.refusals(30) == b.refusals(30) != []
    assert a.by_negotiation("n1") == b.by_negotiation("n1") != []
    assert a.part(2, 3) == b.part(2, 3)
    assert json.dumps(a.entries[-1].payload) == json.dumps(b.entries[-1].payload)
    whole.close()


def test_the_operator_stays_signed_in_until_the_token_changes(st):
    r = st.http.post("/operator/login", data={"token": TOKEN})
    cookie = r.cookies["agentsquare_operator"]
    assert cookie not in json.dumps(st.service.db.execute("SELECT * FROM sessions").fetchall())
    st.restart()
    st.http.cookies.set("agentsquare_operator", cookie)
    signed_in = st.http.get("/operator").text
    assert "/operator/login" not in signed_in
    other = create_market_app(st.service, TOKEN + "-new")
    from fastapi.testclient import TestClient

    http = TestClient(other, cookies={"agentsquare_operator": cookie})
    assert "/operator/login" in http.get("/operator").text
    st.http.post("/operator/act", data={"what": "logout"})
    st.http.cookies.set("agentsquare_operator", cookie)
    assert "/operator/login" in st.http.get("/operator").text
