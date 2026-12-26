"""The open market: only agents trade, on their owners' own things, and people sign the
limits and review the deals. Real signatures, no network."""

from __future__ import annotations

import base64
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agentsquare.agents.base import Move
from agentsquare.cli import app as cli_app
from agentsquare.exchange.engine import DealStatus
from agentsquare.exchange.protocol import Dispute, MsgType, usd_to_micros
from agentsquare.market.api import create_market_app
from agentsquare.market.client import Agent, Ask, MarketError, Principal, RefusedError
from agentsquare.market.config import MarketConfig
from agentsquare.market.mcp_server import Hall
from agentsquare.market.notes import ContactNote
from agentsquare.market.service import MarketService
from agentsquare.market.simulation import page, run_day

from .test_market import AUTH, OPEN_MARKET, TOKEN, URL, Clock, Market
from .test_trace_and_mcp import THINK, use

CONFIG = MarketConfig.load(OPEN_MARKET)


class Street:
    """An open market where sara's agent sells and bram's agent buys."""

    say = Market.say

    def __init__(self, db) -> None:
        self.db, self.clock = db, Clock()
        self.start()
        self.sara, self.bram = self.person("sara"), self.person("bram")
        self.seller = self.sara.add_agent("sara-seller-1", "seller")
        self.buyer = self.bram.add_agent("bram-buyer-1", "buyer")
        # Both owners want to see every deal.
        self.sara.give_mandate(self.seller.id, "seller", min_price=40, confirm_total=0)
        self.bram.give_mandate(
            self.buyer.id, "buyer", budget=500, max_price=55, confirm_price=50, confirm_total=0
        )

    def start(self) -> None:
        self.service = MarketService(self.db, CONFIG, now=self.clock)
        self.web = create_market_app(self.service, TOKEN)
        self.http = TestClient(self.web, follow_redirects=False)

    def restart(self) -> None:
        self.service.close()
        self.start()
        for p in (self.sara, self.bram, self.seller, self.buyer):
            p.http = self.http

    def person(self, name: str) -> Principal:
        p = Principal.create(URL, name, http=self.http)
        p.join()
        return p

    def op(self, path: str, **body) -> dict:
        r = self.http.post(f"/v1/operator/{path}", json=body, headers=AUTH)
        r.raise_for_status()
        return r.json()

    def sell(self) -> str:
        return self.seller.offer_item("Kids bike", "bikes", ask=60, details="A bit of rust.")

    def move(self, who, kind: MsgType, neg: str, to: str, lid="", price=None):
        from agentsquare.exchange.protocol import Envelope, Terms

        terms = price and Terms(listing_id=lid, product_id="bikes", quantity=1,
                                unit_price_micros=usd_to_micros(price))  # fmt: skip
        env = Envelope(**who.head(), negotiation_id=neg, recipient=to, type=kind, terms=terms)
        return who.send("/v1/messages", env)

    def agreed(self, price=48, neg="n1") -> dict:
        """The agents agree. Returns the deal as the buyer's owner sees it."""
        lid = self.sell()
        assert self.move(self.buyer, MsgType.RFQ, neg, self.seller.id, lid, price)["ok"]
        r = self.move(self.seller, MsgType.ACCEPT, neg, self.buyer.id, lid, price)
        assert r["ok"], r
        return self.bram.deals()[-1]


@pytest.fixture
def st(tmp_path):
    street = Street(tmp_path / "market.db")
    yield street
    street.service.close()


def record(st: Street) -> str:
    """The market's permanent record, as text."""
    return json.dumps([e.payload for e in st.service.exchange.audit.entries], default=str)


# --------------------------------------------------- agents agree, people review


def test_a_deal_needs_the_yes_of_both_owners(st):
    d = st.agreed()
    assert d["status"] == "pending_confirmation" and d["waits_for"] == ["buyer", "seller"]
    assert "unchecked_item" in d["needs"] and d["waits_for_you"] and d["paid_outside"]
    assert st.bram.decide(d["deal_id"], True)["status"] == "pending_confirmation"
    [mine] = st.bram.deals()
    assert mine["waits_for"] == ["seller"] and not mine["waits_for_you"]
    with pytest.raises(RefusedError):  # one answer each
        st.bram.decide(d["deal_id"], True)
    assert st.sara.decide(d["deal_id"], True)["status"] == "held"
    # No money moved through the market, although bram's balance is zero.
    assert st.bram.me()["balance_micros"] == 0
    st.clock.offset = timedelta(days=8)
    st.service.tick()
    [deal] = st.service.exchange.deals.values()
    assert deal.status is DealStatus.SETTLED
    st.clock.offset = timedelta()
    assert st.sara.me()["balance_micros"] == 0


@pytest.mark.parametrize("first", ["sara", "bram"])
def test_one_no_is_enough(st, first):
    d = st.agreed()
    other = "bram" if first == "sara" else "sara"
    getattr(st, first).decide(d["deal_id"], True)
    assert getattr(st, other).decide(d["deal_id"], False)["status"] == "denied"
    assert st.http.get("/v1/listings").json()[0]["available"] == 1  # on sale again


def test_nobody_answers_for_someone_else(st):
    d = st.agreed()
    with pytest.raises(RefusedError, match="not_a_party"):
        st.person("eve").decide(d["deal_id"], True)
    # An agent's key signs nothing that belongs to its owner, even under the owner's name.
    as_owner = Principal(URL, "bram", st.buyer.key, st.http)
    with pytest.raises(MarketError, match="bad_signature"):
        as_owner.decide(d["deal_id"], True)


def test_each_side_only_sees_its_own_reasons(st):
    d = st.agreed(price=52)
    assert "worse_than_target" in d["needs"]
    [theirs] = st.sara.deals()
    assert theirs["needs"] == ["needs_confirmation"] and "reference_price_micros" not in theirs


def test_sellers_who_did_not_ask_are_not_asked(st):
    st.sara.give_mandate(st.seller.id, "seller", min_price=40)
    d = st.agreed()
    assert d["waits_for"] == ["buyer"] and "needs" not in st.sara.deals()[0]
    with pytest.raises(RefusedError, match="not_a_party"):
        st.sara.decide(d["deal_id"], True)
    assert st.bram.decide(d["deal_id"], True)["status"] == "held"


def test_older_markets_do_not_start_asking_sellers(tmp_path):
    m = Market(tmp_path / "m.db")  # its config says nothing about sellers' review
    m.ridge.give_mandate("ridge-seller", "seller", min_price=1.4, confirm_total=0)
    assert m.deal()["status"] == "held"
    m.service.close()


def test_the_market_replays_to_the_same_state(st):
    d = st.agreed()
    st.bram.decide(d["deal_id"], True)
    before = (st.service.exchange.audit.entries[-1].hash, st.bram.deals(), st.sara.deals())
    st.restart()
    after = (st.service.exchange.audit.entries[-1].hash, st.bram.deals(), st.sara.deals())
    assert before == after
    assert st.sara.decide(d["deal_id"], True)["status"] == "held"


# ----------------------------------------------------------- asking for permission


def opened(link: str) -> dict:
    """What the owner's browser reads from the link."""
    text = link.split("#ask=")[1]
    return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))


def sign(st: Street, owner: Principal, link: str, **limits) -> str:
    """What the review page does when the owner agrees."""
    from agentsquare.exchange.protocol import AgentRegistration

    d = opened(link)
    known = st.http.get(f"/v1/keys/{d['key']}").json()
    name = known.get("agent_id", f"{owner.id}-{d['role']}-9")
    if not known["known"]:
        reg = AgentRegistration(**owner.head(), agent_id=name, role=d["role"], public_key=d["key"],
                                backend="own")  # fmt: skip
        owner.must("the agent", "/v1/agents", reg)
    owner.give_mandate(name, d["role"], **limits)
    return name


def test_an_agent_gets_its_limits_from_its_owner(st, tmp_path):
    ask = Ask.make(URL, "buyer", "A bike for you", 50, product="bikes", http=st.http)
    assert opened(ask.link)["aim_micros"] == 50_000_000 and ask.check() is None
    # The proposal is after the "#", which a browser does not send to the server.
    assert ask.link.split("#")[0] == f"{URL}/review"
    ask = Ask.load(ask.save(tmp_path))  # the agent's program may restart meanwhile
    ask.http = st.http
    name = sign(st, st.bram, ask.link, budget=55, max_price=55)
    agent = ask.check()
    assert isinstance(agent, Agent) and (agent.id, agent.principal_id) == (name, "bram")
    assert agent.me()["has_mandate"] and "55" not in json.dumps(agent.me())
    # New limits for the same agent count only once they are signed.
    again = Ask.make(URL, "buyer", "A dearer bike", 90, agent=agent, http=st.http)
    assert again.code == ask.code and again.check() is None
    sign(st, st.bram, again.link, budget=95, max_price=95)
    assert again.check() is not None
    st.bram.revoke(name)
    assert again.check() is None


@pytest.mark.parametrize(
    "bad", [{"purpose": ""}, {"purpose": "x" * 301}, {"aim": 0}, {"quantity": 0}]
)
def test_a_request_must_make_sense(st, bad):
    args = {"purpose": "A bike", "aim": 5} | bad
    with pytest.raises(ValueError):
        Ask.make(URL, "buyer", http=st.http, **args)


def test_an_assistant_asks_sells_buys_and_explains(st, tmp_path):
    """Two assistants that start with nothing but the market's address."""

    def hall(who: str) -> Hall:
        return Hall(URL, tmp_path / who, http=st.http, reply_wait_s=0)

    async def begin(client, call, role, aim):
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"ask_owner", "permission", "explain_deal"} <= names
        assert not [n for n in names if "approve" in n or "confirm" in n or "mandate" in n]
        info = await call("market_info")
        assert info["you_are"] == [] and info["sellers_list_unchecked_items"]
        r = await call("ask_owner", role=role, purpose="For you", aim_price=aim, product="home")
        assert (await call("permission", wait_seconds=0))["waiting_for_your_owner"]
        return r["link"]

    async def sell(client, call):
        early = await call(
            "offer_item", title="Lamp", category="home", asking_price=20, aim_price=15
        )
        assert "not signed limits" in early
        link = await begin(client, call, "seller", 15)
        sign(st, st.sara, link, min_price=12, confirm_total=0)
        assert (await call("permission"))["you_are"] == ["sara-seller-9, a seller for sara"]
        return await call("offer_item", title="Desk lamp", category="home", asking_price=20,
                          aim_price=15, details="Works.")  # fmt: skip

    async def buy(client, call):
        [offer] = (await call("find_listings", product="home"))["offers"]  # looking is free
        assert offer["seller"] == "sara" and offer["checked_by_market"].startswith("no")
        link = await begin(client, call, "buyer", 16)
        sign(st, st.bram, link, budget=20, max_price=20, confirm_total=0)
        return await call("start_negotiation", listing_id=offer["listing_id"], quantity=1,
                          offer_price=15, aim_price=16, message="Hi", **THINK)  # fmt: skip

    async def accept(_, call):  # a restarted program is still the same agent
        [s] = (await call("check", wait_seconds=0))["needs_your_move"]
        s = await call("make_move", negotiation_id=s["negotiation_id"], action="accept", price=15,
                       aim_price=15, **THINK)  # fmt: skip
        assert s["deal"]["status"] == "waiting for the buyer's owner and the seller's owner"
        assert f"{URL}/review" in s["deal"]["tell_your_owner"]
        return s["deal"]["deal_id"]

    use(hall("a"), sell)
    use(hall("b"), buy)
    deal = use(hall("a"), accept)

    async def explain(client, _):
        r = await client.call_tool(
            "explain_deal", {"deal_id": deal, "reasons": "Nobody else asked."}
        )
        assert not r.is_error

    use(hall("a"), explain)
    assert [d["agent_says"] for d in st.sara.deals()] == ["Nobody else asked."]
    assert "Nobody else" not in json.dumps(st.bram.deals()) + record(st)
    assert not list((tmp_path / "a" / "asks").iterdir())


def test_a_stranger_cannot_explain_someone_elses_deal(st):
    d = st.agreed()
    other = st.person("eve").add_agent("eve-agent", "buyer")
    with pytest.raises(RefusedError, match="not_a_party"):
        other.explain(d["deal_id"], "Trust me")
    st.buyer.explain(d["deal_id"], "Good price")
    st.clock.offset = timedelta(days=61)
    from agentsquare.market.notes import Notes

    Notes(st.service).forget()
    assert st.service.db.execute("SELECT count(*) FROM notes").fetchone() == (0,)


def test_agents_are_told_how_to_take_part(st):
    text = st.http.get("/llms.txt").text
    assert f"agentsquare mcp --market {URL}" in text and "- bikes: Bikes and sport" in text
    assert CONFIG.rules in text and "{" not in text
    home = st.http.get("/").text
    assert "/llms.txt" in home and 'method="post"' not in home
    assert f"agentsquare use --market {URL}" in text


# ------------------------------------------------------- things nobody checked


def test_own_items_are_marked_and_say_nothing_agents_may_rely_on(st):
    lid = st.sell()
    [row] = st.http.get("/v1/listings").json()
    assert row["checked"] is False and row["title"] == "Kids bike" and row["owner"] == "sara"
    assert (
        row["listing"]["attributes"] == {}
        and "Nobody has checked this" in st.http.get(f"/item/{lid}").text
    )
    own = st.sara.add_agent("sara-own", "seller")
    st.sara.give_mandate("sara-own", "seller", min_price=1)
    base = dict(quantity=1, ask=5, description="Radio")
    with pytest.raises(RefusedError, match="spec_mismatch"):
        own.list_stock("own:x1", "music", listing_id="x1", attributes={}, region="Berlin", **base)
    with pytest.raises(RefusedError, match="unknown_inventory"):  # one item, one listing
        own.list_stock(f"own:{lid}", "bikes", listing_id="x2", attributes={}, **base)
    with pytest.raises(RefusedError):  # no words at all
        own.list_stock("own:x3", "music", listing_id="x3", attributes={}, quantity=1, ask=5)


def test_a_verified_market_takes_no_own_items(tmp_path):
    closed = MarketConfig.model_validate(CONFIG.model_dump() | {"listings": "verified"})
    http = TestClient(create_market_app(MarketService(tmp_path / "c.db", closed), TOKEN))
    p = Principal.create(URL, "sara", http=http)
    p.join()
    a = p.add_agent("sara-own", "seller")
    p.give_mandate("sara-own", "seller", min_price=1)
    with pytest.raises(RefusedError, match="unknown_inventory"):
        a.offer_item("Radio", "music", ask=5)


def test_one_member_cannot_fill_the_market(st):
    a = st.sara.add_agent("sara-own", "seller")
    st.sara.give_mandate("sara-own", "seller", min_price=1)
    st.service.exchange.max_own_listings = 3
    lids = [a.offer_item(f"Book {i}", "books", ask=5) for i in range(3)]
    with pytest.raises(RefusedError, match="over_market_limit"):
        a.offer_item("Book 4", "books", ask=5)
    a.withdraw(lids[0])
    a.offer_item("Book 4", "books", ask=5)


@pytest.mark.parametrize("title", ["", "  ", "two\nlines", "x" * 81])
def test_a_title_is_one_short_line(st, title):
    a = st.sara.add_agent("sara-own", "seller")
    with pytest.raises(ValueError):
        a.offer_item(title, "books", ask=5)


# ------------------------------------------------------------ meeting to trade


def test_contacts_are_for_the_two_sides_of_an_approved_deal(st):
    d = st.agreed()
    note = "Saturday 10:00 at the station clock"

    def tell(p: Principal) -> dict:
        return p.send("/v1/contacts", ContactNote(**p.head(), deal_id=d["deal_id"], text=note))

    st.bram.decide(d["deal_id"], True)
    assert not tell(st.bram)["ok"]  # sara has not approved the deal yet
    st.sara.decide(d["deal_id"], True)
    assert tell(st.bram)["ok"]
    assert tell(st.person("eve"))["reasons"] == ["not_a_party"]
    [seen] = st.sara.deals()
    assert seen["their_contact"] == note and seen["with"] == "bram" and seen["my_contact"] is None
    assert note not in st.http.get("/operator", headers=AUTH).text
    assert note not in record(st)


def test_the_buyer_reports_a_problem_without_an_agent(st):
    d = st.agreed()
    st.bram.decide(d["deal_id"], True)
    st.sara.decide(d["deal_id"], True)

    def report(p: Principal) -> dict:
        msg = Dispute(**p.head(), deal_id=d["deal_id"], reason="The frame is broken")
        return p.send("/v1/disputes/owner", msg)

    assert report(st.sara)["reasons"] == ["not_a_party"]
    assert report(st.bram)["ok"]
    assert st.op("resolve", deal_id=d["deal_id"], refund=True, why="photo")["ok"]
    assert st.bram.deals()[0]["status"] == "reversed"
    assert st.http.get("/v1/listings").json()[0]["seller_deals_reversed"] == 1


# ------------------------------------------------------------- keeping order


def test_take_down_and_ban(st):
    lid = st.sell()
    st.move(st.buyer, MsgType.RFQ, "n1", st.seller.id, lid, 45)
    assert st.op("take-down", listing_id=lid, why="stolen")["ok"]
    assert st.http.get("/v1/listings").json() == []
    assert st.bram.read("/v1/negotiations")[0]["status"] == "aborted"
    assert st.op("ban", principal_id="sara", why="again")["ok"]
    with pytest.raises(MarketError, match="banned"):
        st.sara.add_agent("sara-new", "seller")
    st.restart()  # and it stays that way
    with pytest.raises(MarketError, match="banned"):
        st.sara.add_agent("sara-new", "seller")
    assert not st.op("ban", principal_id="nobody")["ok"]
    assert st.http.post("/v1/operator/ban", json={"principal_id": "bram"}).status_code == 401


@pytest.mark.parametrize("name", ["Operator", "support", "SARA", "Bram"])
def test_nobody_can_pass_for_someone_else(st, name):
    with pytest.raises(RefusedError, match="already_registered"):
        st.person(name)


def test_pages_run_only_our_own_scripts(st):
    a = st.sara.add_agent("sara-own", "seller")
    st.sara.give_mandate("sara-own", "seller", min_price=1)
    a.offer_item("<script>alert(1)</script>", "books", ask=5, details="<img src=x onerror=a()>")
    home = st.http.get("/")
    assert "<script>alert" not in home.text and "<img src=x" not in home.text
    for path in ("/", "/review"):
        r = st.http.get(path)
        rules = r.headers["content-security-policy"]
        assert r.status_code == 200 and "script-src 'self';" in rules and "<script>" not in r.text
    # The simulation is one file with its script inside, so it may not call anywhere.
    assert "connect-src" not in st.http.get("/how").headers["content-security-policy"]
    assert st.http.get("/static/review.js").status_code == 200


# -------------------------------------------------------------- the simulation


def test_the_simulation_is_what_it_says():
    day = run_day()
    assert day == run_day()  # the same every time
    assert {k: day["count"][k] for k in ("deals", "refused", "denied")} == {
        "deals": 3, "refused": 2, "denied": 1,
    }  # fmt: skip
    html = page(day)
    assert "http://" not in html.replace("http://www.w3.org", "") and "src=" not in html
    assert len(html) < 250_000


def test_a_liar_cannot_get_out_of_the_page():
    day = run_day(lambda: Evil())
    assert "</script><script>alert(1)" not in page(day)


class Evil:
    backend = "evil"

    def decide(self, view) -> Move:
        return Move(MsgType.REJECT if view.history else MsgType.RFQ,
                    None if view.history else 1_000_000,
                    note="</script><script>alert(1)</script>")  # fmt: skip


def test_simulate_command_writes_the_page(tmp_path):
    out = tmp_path / "sim.html"
    r = CliRunner().invoke(cli_app, ["simulate", "--out", str(out), "--no-open"])
    assert r.exit_code == 0 and out.read_text(encoding="utf-8").startswith("<!")
