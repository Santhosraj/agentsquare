"""Things to practise on, and copies of a whole market. Real signatures, no network."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agentsquare.agents.haggler import Haggler
from agentsquare.cli import app as cli_app
from agentsquare.market import backup
from agentsquare.market.api import create_market_app
from agentsquare.market.backup import BackupError, Remote, fetch, send
from agentsquare.market.client import Principal, RefusedError
from agentsquare.market.config import MarketConfig
from agentsquare.market.photos import from_file
from agentsquare.market.samples import NOTHING_TO_COLLECT, PHOTOS, SAMPLES
from agentsquare.market.service import MarketService

from .test_market import AUTH, OPEN_MARKET, TOKEN, URL, Clock

PLAIN = MarketConfig.load(OPEN_MARKET)
WITH = PLAIN.model_copy(update={"samples": True})


class Place:
    def __init__(self, db, config=WITH) -> None:
        self.db, self.clock = db, Clock()
        self.start(config)

    def start(self, config=WITH) -> None:
        self.service = MarketService(self.db, config, now=self.clock)
        self.web = create_market_app(self.service, TOKEN)
        self.http = TestClient(self.web, follow_redirects=False)

    def restart(self, config=WITH) -> None:
        self.service.close()
        self.start(config)

    def remote(self, token=TOKEN) -> Remote:
        return Remote(URL, token, self.http)

    def items(self) -> dict[str, dict]:
        return {r["title"]: r for r in self.http.get("/v1/listings").json()}

    def buyer(self, name="bram", limit=300):
        p = Principal.create(URL, name, http=self.http)
        p.join()
        a = p.add_agent(f"{name}-buyer-1", "buyer")
        p.give_mandate(a.id, "buyer", budget=10_000, max_price=limit, confirm_total=0)
        return p, a


@pytest.fixture
def shop(tmp_path):
    p = Place(tmp_path / "market.db")
    yield p
    p.service.close()


def buy(agent, listing, target, quantity=1):
    return agent.negotiate(
        listing, quantity=quantity, target_price=target, policy=Haggler(), timeout_s=20
    )


# ------------------------------------------------------------------- samples


def test_samples_say_what_they_are(shop):
    rows = shop.items()
    assert len(rows) == len(SAMPLES) == 9
    for title, r in rows.items():
        assert title.startswith("Sample: ") and r["sample"] and r["owner"] == "samples"
        assert "does not exist" in r["listing"]["description"]
    photos = [p for r in rows.values() for p in r["photos"]]
    assert len(photos) == len(list(PHOTOS.glob("*.jpg"))) == 6
    assert shop.http.get(photos[0]).content[:2] == b"\xff\xd8"
    page = shop.http.get("/").text
    assert "Sample: Record player" in page and "100 left" not in page
    item = shop.http.get(f"/item/{rows['Sample: Record player']['listing']['listing_id']}").text
    assert "does not exist" in item and "Sold by" not in item
    assert "do not exist" in shop.http.get("/llms.txt").text


def test_a_market_without_samples_has_none(tmp_path):
    p = Place(tmp_path / "market.db", PLAIN)
    assert p.items() == {} and "Sample" not in p.http.get("/llms.txt").text
    assert "samples" not in p.service.exchange.registry.principals
    p.service.close()


def test_a_sample_bargains_at_once_and_never_below_its_least(shop):
    bram, agent = shop.buyer()
    chair = shop.items()["Sample: Kitchen chair"]
    out = buy(agent, chair["listing"]["listing_id"], 18)
    assert out.deal and 14 <= out.deal["terms"]["unit_price_micros"] / 1e6 <= 18
    deal = out.deal["deal_id"]
    assert bram.decide(deal, True)["status"] == "held"
    [mine] = bram.deals()
    assert mine["their_contact"] == NOTHING_TO_COLLECT
    assert "Sample: Kitchen chair" in shop.items()  # the next one can try it, too
    assert not buy(agent, chair["listing"]["listing_id"], 9).deal


def test_a_sample_answers_a_question_once(shop):
    _, agent = shop.buyer()
    lid = shop.items()["Sample: Record player"]["listing"]["listing_id"]
    out = buy(agent, lid, 70)
    for _ in range(3):
        agent.say(out.negotiation_id, "Which speeds does it play?")
    said = agent.read(f"/v1/negotiations/{out.negotiation_id}")["said"]
    assert len([m for m in said if m["by"] != agent.id]) == 1


def test_real_things_come_before_samples(shop):
    sara = Principal.create(URL, "sara", http=shop.http)
    sara.join()
    seller = sara.add_agent("sara-seller-1", "seller")
    sara.give_mandate(seller.id, "seller", min_price=100)
    seller.offer_item("Writing desk", "home", ask=900)
    assert next(iter(shop.items())) == "Writing desk"
    for sort in ("new", "low", "high"):
        page = shop.http.get(f"/?sort={sort}").text
        assert page.index("Writing desk") < page.index("Sample: ")


def test_samples_survive_a_restart_and_can_be_switched_off_and_on(shop):
    before = {r["listing"]["listing_id"] for r in shop.items().values()}
    shop.restart()
    assert {r["listing"]["listing_id"] for r in shop.items().values()} == before
    _, agent = shop.buyer()
    lid = shop.items()["Sample: Red tricycle"]["listing"]["listing_id"]
    assert buy(agent, lid, 30).deal  # its key still works
    shop.restart(PLAIN)
    assert shop.items() == {}
    shop.restart()
    assert len(shop.items()) == 9


def test_what_the_operator_takes_down_stays_down(shop):
    lid = shop.items()["Sample: Sewing machine"]["listing"]["listing_id"]
    body = {"listing_id": lid, "why": ""}
    assert shop.http.post("/v1/operator/take-down", json=body, headers=AUTH).json()["ok"]
    shop.web.state.tend()
    assert len(shop.items()) == 8
    body = {"principal_id": "samples", "why": ""}
    assert shop.http.post("/v1/operator/ban", json=body, headers=AUTH).json()["ok"]
    shop.web.state.tend()
    shop.restart()
    assert shop.items() == {}


def test_a_sold_out_sample_comes_back_and_limits_are_renewed(shop):
    _, agent = shop.buyer(limit=5)
    lid = shop.items()["Sample: Tomato plant in a pot"]["listing"]["listing_id"]
    assert buy(agent, lid, 4, quantity=100).deal
    again = shop.items()["Sample: Tomato plant in a pot"]
    assert again["available"] == 100 and again["listing"]["listing_id"] != lid
    shop.clock.offset = timedelta(days=340)
    shop.web.state.tend()
    m = shop.service.exchange.mandates["samples-chair"]
    assert m.expires_at > shop.clock() + timedelta(days=360)


def test_nobody_can_pass_for_the_samples(tmp_path):
    p = Place(tmp_path / "market.db", PLAIN)
    for name in ("samples", "Samples"):
        with pytest.raises(RefusedError):
            Principal.create(URL, name, http=p.http).join()
    p.service.close()


def test_samples_need_an_open_market_without_money():
    raw = PLAIN.model_dump() | {"samples": True, "payment": "held"}
    with pytest.raises(ValueError, match="samples need"):
        MarketConfig.model_validate(raw)


# -------------------------------------------------------------------- backup


def lively(shop) -> dict:
    """A market where a bit of everything happened."""
    bram, agent = shop.buyer()
    sara = Principal.create(URL, "sara", http=shop.http)
    sara.join()
    seller = sara.add_agent("sara-seller-1", "seller")
    sara.give_mandate(seller.id, "seller", min_price=10)
    mine = seller.offer_item("Desk lamp", "home", ask=20)
    seller.add_photo(mine, from_file(PHOTOS / "camera.jpg"))
    wanted = agent.want("Snow boots, size 30", "clothes", 15)
    seller.answer_wanted(wanted, mine)
    lid = shop.items()["Sample: Record player"]["listing"]["listing_id"]
    out = buy(agent, lid, 70)
    agent.say(out.negotiation_id, "Thank you")
    agent.explain(out.deal["deal_id"], "A fair price.")
    bram.decide(out.deal["deal_id"], True)
    return {"bram": bram, "agent": agent}


def state(shop) -> tuple:
    s = shop.service
    tables = [t for t in backup.TABLES if t != "journal"]
    rows = {t: sorted(map(repr, s.db.execute(f"SELECT * FROM {t}").fetchall())) for t in tables}
    entries = s.db.execute("SELECT * FROM journal ORDER BY seq").fetchall()
    return rows, entries, s.exchange.audit.head


def test_a_backup_is_a_working_market(shop, tmp_path):
    who = lively(shop)
    before = state(shop)
    file = tmp_path / "copies" / "copy.db"
    done = fetch(shop.remote(), file)
    assert done["photos"] == 7 and done["head"] == before[2]
    assert state(shop) == before  # looking changed nothing
    assert [f.name for f in file.parent.iterdir()] == ["copy.db"]
    names = {n for (n,) in sqlite3.connect(file).execute("SELECT name FROM sqlite_master")}
    assert not {n for n in names if n.startswith("new_")}

    other = Place(file)
    assert state(other) == before
    who["bram"].http = other.http
    [deal] = who["bram"].deals()  # the owner's key, and what was agreed
    assert deal["status"] == "held" and deal["their_contact"] == NOTHING_TO_COLLECT
    assert deal["agent_says"] == "A fair price."
    other.service.close()


def test_a_backup_can_be_put_into_an_unused_market(shop, tmp_path, monkeypatch):
    who = lively(shop)
    file = tmp_path / "copy.db"
    fetch(shop.remote(), file)
    before, copy = state(shop), file.read_bytes()
    monkeypatch.setattr(backup, "SEND", 60_000)  # photos arrive one by one
    new = Place(tmp_path / "new.db")  # with samples of its own, which go
    send(new.remote(), file)
    assert state(new) == before and file.read_bytes() == copy
    new.web.state.tend()
    new.restart()
    assert len(new.items()) == 10
    who["agent"].http = new.http
    lid = new.items()["Sample: Kitchen chair"]["listing"]["listing_id"]
    assert buy(who["agent"], lid, 20).deal
    with pytest.raises(BackupError, match="in use"):
        send(new.remote(), file)
    new.service.close()


def test_a_damaged_backup_changes_nothing(shop, tmp_path):
    lively(shop)
    file = tmp_path / "copy.db"
    fetch(shop.remote(), file)
    db = sqlite3.connect(file)
    db.execute("UPDATE journal SET body = replace(body, 'Desk lamp', 'Desk lump')")
    db.commit()
    db.close()
    new = Place(tmp_path / "new.db")
    before = state(new)
    with pytest.raises(BackupError, match="not a copy that can be used"):
        send(new.remote(), file)
    assert state(new) == before
    (tmp_path / "x.db").write_text("hello")
    with pytest.raises(BackupError, match="not a copy"):
        send(new.remote(), tmp_path / "x.db")
    new.service.close()


def test_a_market_survives_a_copy_that_does_not_replay(shop, tmp_path):
    """The client checks first. If one does not, the market must still open."""
    lively(shop)
    new = Place(tmp_path / "new.db")
    vault = backup.Vault(shop.service)
    for t in backup.TABLES:
        rows = vault.rows(t)
        if t == "journal":
            rows[-2][3] = rows[-2][3].replace("a", "b")
        r = new.http.post(
            f"/v1/operator/restore/{t}", json={"rows": rows, "first": True}, headers=AUTH
        )
        assert r.status_code == 200, r.text
    about = vault.about()
    body = {k: about[k] for k in ("code", "entries", "head")}
    r = new.http.post("/v1/operator/restore", json=body, headers=AUTH)
    assert r.status_code == 409 and "damaged" in r.json()["detail"]
    new.restart()
    assert len(new.items()) == 9
    new.service.close()


def test_an_incomplete_restore_is_refused(shop, tmp_path):
    new = Place(tmp_path / "new.db")
    about = backup.Vault(shop.service).about()
    body = {k: about[k] for k in ("code", "entries", "head")}
    r = new.http.post("/v1/operator/restore", json=body, headers=AUTH)
    assert r.status_code == 409 and "never arrived" in r.json()["detail"]
    r = new.http.post("/v1/operator/restore", json=body | {"code": "x"}, headers=AUTH)
    assert "different AgentSquare versions" in r.json()["detail"]
    assert len(new.items()) == 9
    new.service.close()


def test_backups_are_for_the_operator_only(shop, tmp_path):
    for path in ("/v1/operator/backup", "/v1/operator/backup/notes"):
        assert shop.http.get(path).status_code == 401
    body = {"rows": [], "first": True}
    assert shop.http.post("/v1/operator/restore/notes", json=body).status_code == 401
    assert shop.http.get("/v1/operator/backup/sessions", headers=AUTH).status_code == 404
    file = tmp_path / "copy.db"
    with pytest.raises(BackupError, match="token"):
        fetch(shop.remote("some-wrong-operator-token"), file)
    assert not file.exists()


def test_trading_goes_on_during_a_backup(shop, tmp_path):
    lively(shop)
    remote, call, n = shop.remote(), Remote.call, iter(range(100))

    def busy(self, method, path, **kw):
        if path.startswith("/backup/photos"):
            shop.buyer(f"late-{next(n)}")
        return call(self, method, path, **kw)

    remote.call = busy.__get__(remote)
    done = fetch(remote, tmp_path / "copy.db")
    assert done["head"] == shop.service.exchange.audit.head


def test_a_short_outage_does_not_matter(shop, tmp_path, monkeypatch):
    lively(shop)
    monkeypatch.setattr(backup, "WAITS", (0, 0))
    real, n = shop.http.request, iter(range(1000))

    def shaky(*a, **kw):
        bad = (httpx.Response(404, html="<p>Nothing here yet"), httpx.Response(503, text="busy"))
        i = next(n)
        return bad[i % 3] if i % 3 < 2 else real(*a, **kw)

    http = SimpleNamespace(request=shaky)
    done = fetch(Remote(URL, TOKEN, http), tmp_path / "copy.db")
    assert done["head"] == shop.service.exchange.audit.head
    new = Place(tmp_path / "new.db")
    real = new.http.request
    send(Remote(URL, TOKEN, http), tmp_path / "copy.db")
    assert state(new) == state(shop)
    new.service.close()
    nowhere = SimpleNamespace(request=lambda *a, **kw: httpx.Response(404, html="<p>No"))
    with pytest.raises(BackupError, match="there is no market at"):
        fetch(Remote(URL, TOKEN, nowhere), tmp_path / "other.db")


def test_the_commands(shop, tmp_path, monkeypatch):
    monkeypatch.setattr("httpx.Client", lambda **_: shop.http)
    monkeypatch.delenv("AGENTSQUARE_OPERATOR_TOKEN", raising=False)
    (tmp_path / ".dev.vars").write_text(f'OTHER=1\nAGENTSQUARE_OPERATOR_TOKEN="{TOKEN}"\n')
    file, vars_ = tmp_path / "copy.db", str(tmp_path / ".dev.vars")
    args = ["operator", "backup", str(file), "--url", URL, "--token-file", vars_]
    r = CliRunner().invoke(cli_app, args)
    assert r.exit_code == 0 and "Saved and checked" in r.output, r.output
    r = CliRunner().invoke(cli_app, args)
    assert r.exit_code == 1 and "already exists" in r.output
    r = CliRunner().invoke(
        cli_app, ["operator", "restore", str(file), "--url", URL, "--token-file", vars_]
    )
    assert r.exit_code == 0 and "Restored" in r.output, r.output  # only samples are here
