"""Commands for running a market and for taking part in one."""

from __future__ import annotations

import contextlib
import os
import secrets
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .client import Agent, Ask, MarketError, Principal, load_identity
from .trace import Trace

console = Console()
market_app = typer.Typer(no_args_is_help=True, help="Run a marketplace.")
operator_app = typer.Typer(no_args_is_help=True, help="Operate a running marketplace.")
agent_app = typer.Typer(no_args_is_help=True, help="Your agents on a marketplace.")

KEYS = Path(os.environ.get("AGENTHAGGLER_KEYS", Path.home() / ".agenthaggler" / "keys"))
TRACE = Trace(KEYS.parent / "traces")  # what your agents were thinking: only on this computer
OPEN = Path(__file__).parent / "data" / "neighbourhood.yaml"
STARTER = """\
name: My market
description: What is traded here, in one sentence.
currency: USD
currency_symbol: $
registration: operator      # or "open": anyone may join
deal: {noun: sale, buy_verb: Buy, sell_phrase: Sell this stock}
unit: {quantity: unit}      # add "duration: hour" for rentals and services
safety:
  cooloff_minutes: 60       # money is held this long after a deal, for disputes
  price_band_pct: 25        # further from the reference price: the buyer's human decides
products:
  - {id: widget, name: Widget, attributes: {}, reference_price: 10}
stock:
  # Only what you have checked. Sellers can list nothing else.
  - {key: widget-lot-1, product: widget, seller: acme, quantity: 100}
"""


def fail(message: str) -> typer.Exit:
    console.print(f"[red]{escape(message)}[/red]")
    return typer.Exit(1)


def _identity(name: str, kind: type) -> Any:
    path = KEYS / f"{name}.json"
    if not path.exists():
        raise fail(f"no key for {name!r} in {KEYS}")
    who = load_identity(path)
    if not isinstance(who, kind):
        raise fail(f"{name!r} is not {'an agent' if kind is Agent else 'a person'}")
    if isinstance(who, Agent):
        who.trace = TRACE
    return who


# ------------------------------------------------------------------ the market


@market_app.command("init")
def init(
    folder: Path = typer.Argument(Path("."), help="where to create it"),
    open_: bool = typer.Option(
        False, "--open", help="a neighbourhood market: any agent whose owner signs can list and buy"
    ),
) -> None:
    """Create market.yaml and an operator token."""
    folder.mkdir(parents=True, exist_ok=True)
    cfg, token_file = folder / "market.yaml", folder / "operator.token"
    for f in (cfg, token_file):
        if f.exists():
            raise fail(f"{f} already exists")
    cfg.write_text(OPEN.read_text(encoding="utf-8") if open_ else STARTER, encoding="utf-8")
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32))
    console.print(f"Created {escape(str(cfg))}: describe what you trade there.")
    console.print(f"Created {escape(str(token_file))}: keep it private, it controls the market.")
    console.print("Then run: agenthaggler market serve", highlight=False)


@market_app.command("serve")
def serve(
    config: Path = typer.Option(Path("market.yaml")),
    db: Path = typer.Option(Path("market.db")),
    token_file: Path = typer.Option(Path("operator.token")),
    host: str = typer.Option("127.0.0.1", help="use 0.0.0.0 only behind an HTTPS proxy"),
    port: int = typer.Option(8088),
) -> None:
    """Run the marketplace: API at /v1, web pages at /, /review and /operator."""
    import uvicorn
    from pydantic import ValidationError

    from .api import create_market_app
    from .config import MarketConfig
    from .service import JournalError, MarketService

    token = os.environ.get("AGENTHAGGLER_OPERATOR_TOKEN", "")
    if not token:
        if not token_file.exists():
            raise fail(
                f"no {token_file}: run `agenthaggler market init`, or set AGENTHAGGLER_OPERATOR_TOKEN"
            )
        token = token_file.read_text().strip()
    try:
        cfg = MarketConfig.load(config)
        service = MarketService(db, cfg)
        web = create_market_app(service, token)
    except FileNotFoundError:
        raise fail(f"no {config}: run `agenthaggler market init` first") from None
    except (ValidationError, yaml.YAMLError) as exc:
        raise fail(f"{config} is not valid:\n{exc}") from None
    except (JournalError, ValueError) as exc:
        raise fail(str(exc)) from None
    console.print(f"{escape(cfg.name)} is open at http://{host}:{port}", highlight=False)
    uvicorn.run(web, host=host, port=port, log_level="warning")


def simulate(
    out: Path = typer.Option(None, help="save the page here instead of a temporary file"),
    model: str = typer.Option("", help="let this Ollama model play the honest agents"),
    show: bool = typer.Option(True, "--open/--no-open", help="open it in your browser"),
) -> None:
    """Watch a market day: agents bargain at four stalls, and one seller lies."""
    from .simulation import page, run_day

    if model:
        console.print("The model is negotiating. This can take a few minutes.")
    html = page(run_day((lambda: _policy(model, "")) if model else None))
    path = out or Path(tempfile.gettempdir()) / "agenthaggler-simulation.html"
    path.write_text(html, encoding="utf-8")
    console.print(f"The simulation is at {escape(str(path.resolve()))}", highlight=False)
    if show:
        typer.launch(path.resolve().as_uri())


def demo(
    model: str = typer.Option("", help="let this Ollama model play both agents in part 1"),
    watch: bool = typer.Option(
        False, "--watch", help="show what the agents think, in your browser"
    ),
) -> None:
    """Watch agents trade on a temporary market on this computer."""
    from .demo import run_demo

    make = (lambda: _policy(model, "")) if model else None

    def say(s: str) -> None:
        console.print(s, markup=False, highlight=False)

    if not watch:
        run_demo(say, make)
        return
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        trace = Trace(Path(tmp))
        with _watching(trace, 0) as url:
            say(f"What the agents hear, think and do: {url}\n")
            typer.launch(url)
            run_demo(say, make, trace)
            say(f"\nStill showing it at {url}. Ctrl+C to stop.")
            with contextlib.suppress(KeyboardInterrupt):
                while True:
                    time.sleep(1)


@contextlib.contextmanager
def _watching(trace: Trace, port: int) -> Iterator[str]:
    from .demo import serving
    from .watch import create_watch_app

    with serving(create_watch_app(trace), port) as url:
        yield url


def watch(port: int = typer.Option(8090)) -> None:
    """Read what your agents heard, thought and did. Private to this computer."""
    try:
        with _watching(TRACE, port) as url:
            console.print(f"Your agents' reasoning is at {url}. Ctrl+C to stop.", highlight=False)
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    except RuntimeError as exc:
        raise fail(f"{exc}: is port {port} in use?") from None


def mcp(
    agent: str = typer.Argument("", help="an agent that already has a key here"),
    market: str = typer.Option("", help="or a market's address: the assistant asks its owner"),
    ignore_notes: bool = typer.Option(False, "--ignore-notes", help="hide the other side's text"),
) -> None:
    """Let an AI assistant trade for its owner (an MCP server on stdin/stdout)."""
    # Standard output belongs to the protocol. Anything said to a person goes to stderr.
    if bool(agent) == bool(market):
        typer.echo("name an agent, or pass --market with an address", err=True)
        raise typer.Exit(1)
    path = KEYS / f"{agent}.json"
    who = load_identity(path) if agent and path.exists() else None
    if agent and not isinstance(who, Agent):
        typer.echo(f"no agent called {agent!r} in {KEYS}", err=True)
        raise typer.Exit(1)
    try:
        from .mcp_server import Desk, Hall, create_mcp_server
    except ImportError:
        typer.echo('MCP support is not installed: pip install "agenthaggler[mcp]"', err=True)
        raise typer.Exit(1) from None
    if isinstance(who, Agent):
        who.trace = TRACE
        place = Desk(who, show_notes=not ignore_notes)
    else:
        place = Hall(market, KEYS, TRACE, show_notes=not ignore_notes)
    create_mcp_server(place).run()


# ---------------------------------------------------------------- the operator


def _operate(url: str, path: str, body: dict[str, Any]) -> None:
    token = os.environ.get("AGENTHAGGLER_OPERATOR_TOKEN", "")
    if not token and Path("operator.token").exists():
        token = Path("operator.token").read_text().strip()
    if not token:
        raise fail("set AGENTHAGGLER_OPERATOR_TOKEN, or run this where operator.token is")
    try:
        r = httpx.post(
            f"{url.rstrip('/')}/v1/operator/{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
    except httpx.TransportError as exc:
        raise fail(f"cannot reach {url}: {exc}") from None
    if r.is_error:
        raise fail(f"HTTP {r.status_code}: {r.text[:300]}")
    out = r.json()
    if not out["ok"]:
        raise fail(f"refused: {', '.join(out['reasons'])}")
    console.print("Done.")


Url = typer.Option("http://127.0.0.1:8088", envvar="AGENTHAGGLER_URL", help="the market")


@operator_app.command("add")
def op_add(principal: str, public_key: str, url: str = Url) -> None:
    """Admit a person or organization (when registration is not open)."""
    _operate(url, "principals", {"principal_id": principal, "public_key": public_key})


@operator_app.command("fund")
def op_fund(principal: str, amount: float, url: str = Url) -> None:
    """Credit someone's balance, e.g. after receiving their payment."""
    _operate(url, "fund", {"principal_id": principal, "amount": amount})


@operator_app.command("stock")
def op_stock(
    key: str,
    product: str,
    seller: str = typer.Option(..., help="who has it"),
    quantity: int = typer.Option(...),
    region: str = typer.Option(""),
    url: str = Url,
) -> None:
    """Record stock you have verified, so its owner can list it."""
    body = {"key": key, "product": product, "seller": seller, "quantity": quantity}
    _operate(url, "stock", {**body, "region": region})


@operator_app.command("resolve")
def op_resolve(
    deal: str,
    refund: bool = typer.Option(..., "--refund/--pay-seller"),
    why: str = typer.Option(""),
    url: str = Url,
) -> None:
    """Decide a disputed deal."""
    _operate(url, "resolve", {"deal_id": deal, "refund": refund, "why": why})


@operator_app.command("take-down")
def op_take_down(listing: str, why: str = typer.Option(""), url: str = Url) -> None:
    """Remove a listing that should not be there."""
    _operate(url, "take-down", {"listing_id": listing, "why": why})


@operator_app.command("ban")
def op_ban(principal: str, why: str = typer.Option(""), url: str = Url) -> None:
    """Remove a member for good: their agents stop and their listings go."""
    _operate(url, "ban", {"principal_id": principal, "why": why})


@operator_app.command("halt")
def op_halt(why: str = typer.Option(""), url: str = Url) -> None:
    """Stop all new deals."""
    _operate(url, "halt", {"halted": True, "why": why})


@operator_app.command("resume")
def op_resume(why: str = typer.Option(""), url: str = Url) -> None:
    """Allow deals again."""
    _operate(url, "halt", {"halted": False, "why": why})


# ------------------------------------------------------------- people and agents


def join(url: str, name: str) -> None:
    """Join a market as a person or organization. Creates your key."""
    if (KEYS / f"{name}.json").exists():
        raise fail(f"you already have a key called {name!r} in {KEYS}")
    try:
        me = Principal.create(url, name)
        if me.market()["registration"] != "open":
            me.save(KEYS)
            console.print("This market admits members itself. Send its operator this command:")
            console.print(
                f"  agenthaggler operator add {name} {me.key.public_hex}", highlight=False
            )
            return
        me.join()
        path = me.save(KEYS)
    except (MarketError, ValueError) as exc:
        raise fail(str(exc)) from None
    console.print(f"Joined. Your key is {escape(str(path))}. Back it up and never share it.")


def ask(
    url: str,
    role: str = typer.Option(..., help="buyer | seller"),
    purpose: str = typer.Option(..., "--for", help="what the agent will do, for its owner"),
    aim: float = typer.Option(..., help="the unit price the owner said to aim for"),
    quantity: int = typer.Option(1),
    duration: int = typer.Option(1),
    product: str = typer.Option(""),
    wait: float = typer.Option(600, help="how many seconds to wait for the owner"),
) -> None:
    """For an agent: get a key, and a link where the owner signs its limits."""
    if role not in ("buyer", "seller"):
        raise fail("--role must be buyer or seller")
    try:
        request = Ask.make(url, role, purpose, aim, quantity=quantity, duration=duration,
                           product=product)  # fmt: skip
        typer.echo("Give your owner this link and this code. They sign in their own browser.")
        typer.echo(f"{request.link}\ncode: {request.code}")
        agent = request.wait(wait)
        if agent is None:
            raise fail("no answer in time. Ask again when your owner is there")
        agent.save(KEYS)
    except (MarketError, ValueError) as exc:
        raise fail(str(exc)) from None
    console.print(f"Signed. You are {escape(agent.id)}, a {agent.role.value} for "
                  f"{escape(agent.principal_id)}.")  # fmt: skip


@agent_app.command("add")
def agent_add(owner: str, agent: str, role: str = typer.Option(..., help="buyer | seller")) -> None:
    """Create an agent that acts for you."""
    if role not in ("buyer", "seller"):
        raise fail("--role must be buyer or seller")
    if (KEYS / f"{agent}.json").exists():
        raise fail(f"there is already a key called {agent!r}")
    try:
        _identity(owner, Principal).add_agent(agent, role).save(KEYS)
    except MarketError as exc:
        raise fail(str(exc)) from None
    console.print(f"{escape(agent)} can act for {escape(owner)} once you give it a mandate.")


@agent_app.command("revoke")
def agent_revoke(owner: str, agent: str) -> None:
    """Stop an agent for good, now."""
    try:
        _identity(owner, Principal).revoke(agent)
    except MarketError as exc:
        raise fail(str(exc)) from None
    console.print(f"{escape(agent)} is stopped, and its open negotiations are closed.")


def mandate(
    owner: str,
    agent: str,
    budget: float = typer.Option(None, help="buyer: the most it may spend in all"),
    max_price: float = typer.Option(None, help="buyer: hard limit per unit"),
    min_price: float = typer.Option(None, help="seller: hard limit per unit"),
    confirm_price: float = typer.Option(None, help="buyer: a worse price needs your approval"),
    confirm_total: float = typer.Option(None, help="buyer: a bigger deal needs your approval"),
    product: list[str] = typer.Option([], help="only these products (repeatable)"),
    days: float = typer.Option(7, help="valid this long"),
) -> None:
    """Sign what an agent may agree to. Replaces its earlier mandate."""
    try:
        me = _identity(owner, Principal)
        roles = {a["agent_id"]: a["role"] for a in me.me()["agents"]}
        if agent not in roles:
            raise fail(f"{agent!r} is not one of your agents")
        me.give_mandate(
            agent,
            roles[agent],
            budget=budget,
            max_price=max_price,
            min_price=min_price,
            confirm_price=confirm_price,
            confirm_total=confirm_total,
            products=product or None,
            days=days,
        )
    except (MarketError, ValueError) as exc:
        raise fail(str(exc)) from None
    console.print("Signed. The exchange enforces it from now on.")
    if roles[agent] == "buyer" and confirm_price is None:
        console.print(
            "Tip: with --confirm-price set to your agent's target, a deal at a worse price "
            "waits for you. Without it, a tricked agent can spend up to --max-price."
        )


def _policy(model: str, role: str, think: bool = True) -> Any:
    from ..agents.llm import LLMNegotiator, OllamaClient
    from ..agents.scripted import ScriptedBuyer, ScriptedSeller

    if model:
        # Reasoning first, for the owner's trace. Measured in reports/SAFETY.md.
        return LLMNegotiator(OllamaClient(model=model, max_tokens=600), think=think)
    return ScriptedBuyer() if role == "buyer" else ScriptedSeller()


def _show(view: Any, move: Any, res: dict[str, Any]) -> None:
    m, st, price = view.market, view.standing, move.unit_price_micros
    if move.type.value == "accept" and st and st.terms:
        price = st.terms.unit_price_micros
    at = f" {m.money(price)}/{m.price_per}" if price else ""
    if move.thinking:
        console.print(f"  thinking: {move.thinking}", markup=False, highlight=False, style="dim")
    verb = "bid" if move.type.value == "rfq" else move.type.value
    console.print(f"  you: {verb}{at}  {move.note}", markup=False, highlight=False)
    if not res["ok"]:
        console.print(f"  refused: {', '.join(res['reasons'])}", highlight=False)


NOTES = typer.Option(False, "--ignore-notes", help="never show the model what the other side wrote")
NO_THINKING = typer.Option(
    False, "--no-thinking", help="don't ask the model for its reasoning; a little harder to fool"
)


def buy(
    agent: str,
    product: str = typer.Option(...),
    quantity: int = typer.Option(...),
    target: float = typer.Option(..., help="the unit price your agent aims for"),
    duration: int = typer.Option(1, help="for rentals and services"),
    model: str = typer.Option("", help="an Ollama model; default: simple built-in rules"),
    tries: int = typer.Option(3, help="how many sellers to try, cheapest first"),
    ignore_notes: bool = NOTES,
    no_thinking: bool = NO_THINKING,
) -> None:
    """Send your agent to buy something."""
    try:
        a = _identity(agent, Agent)
        offers = [o for o in a.listings(product) if o["available"] >= quantity]
        if not offers:
            raise fail(f"nobody offers {quantity} of {product!r} right now")
        for o in offers[:tries]:
            console.print(f"Negotiating with {escape(o['listing']['sender'])}")
            out = a.negotiate(
                o,
                quantity=quantity,
                duration=duration,
                target_price=target,
                policy=_policy(model, "buyer", not no_thinking),
                show_notes=not ignore_notes,
                on_move=_show,
            )
            if out.deal:
                money = a.spec().money(out.deal["total_micros"])
                console.print(f"Deal {out.deal['deal_id']}: {money}, {_status(out.deal)}")
                return
            console.print(f"  no deal ({escape(out.close_reason or out.status)})")
    except MarketError as exc:
        raise fail(str(exc)) from None


def sell(
    agent: str,
    stock: str = typer.Option("", help="the stock key the operator verified"),
    title: str = typer.Option("", help="instead of --stock: your own item, in one line"),
    product: str = typer.Option(..., help="the product, or the category of your own item"),
    quantity: int = typer.Option(1),
    ask: float = typer.Option(..., help="the listed unit price"),
    target: float = typer.Option(..., help="the lowest unit price your agent aims for"),
    region: str = typer.Option(""),
    description: str = typer.Option(""),
    model: str = typer.Option("", help="an Ollama model; default: simple built-in rules"),
    ignore_notes: bool = NOTES,
    no_thinking: bool = NO_THINKING,
) -> None:
    """List stock and let your agent answer buyers until you press Ctrl+C."""
    if bool(stock) == bool(title):
        raise fail("pass --stock for verified stock, or --title for something of your own")
    a = _identity(agent, Agent)
    lid = None
    try:
        if title:
            lid = a.offer_item(title, product, ask=ask, details=description, quantity=quantity)
        else:
            lid = a.list_stock(
                stock, product, quantity=quantity, ask=ask, region=region, description=description
            )
        console.print(f"Listed as {lid}. Waiting for buyers; Ctrl+C takes it down.")
        a.serve(
            _policy(model, "seller", not no_thinking),
            target_price=target,
            show_notes=not ignore_notes,
            on_move=_show,
        )
    except KeyboardInterrupt:
        if lid:
            a.withdraw(lid)
            console.print("Listing taken down.")
    except (MarketError, ValueError) as exc:
        raise fail(str(exc)) from None


def _status(d: dict[str, Any]) -> str:
    if d["status"] == "pending_confirmation":
        why = ", ".join(d.get("needs", [])).replace("_", " ")
        who = " and the ".join(f"{s}'s owner" for s in d.get("waits_for", []))
        return f"waiting for the {who}" + (f" ({why})" if why else "")
    held = "agreed: arrange payment and handover" if d["paid_outside"] else "in escrow"
    return {"held": held}.get(d["status"], d["status"])


def deals(name: str = typer.Argument(..., help="you, or one of your agents")) -> None:
    """Your deals, and which ones are waiting for you."""
    try:
        who = _identity(name, object)
        rows, m = who.deals(), who.spec()
    except MarketError as exc:
        raise fail(str(exc)) from None
    if not rows:
        console.print("No deals yet.")
        return
    t = Table("deal", "what", "price", "total", "reference", "with", "status")
    for d in rows:
        x, buying = d["terms"], "reference_price_micros" in d
        ref = d.get("reference_price_micros")
        t.add_row(
            d["deal_id"],
            f"{x['product_id']}, {m.size(x['quantity'], x['duration'])}",
            f"{m.money(x['unit_price_micros'])}/{m.price_per}",
            m.money(d["total_micros"]),
            m.money(ref) if ref else "",
            escape(d["seller"] if buying else d["buyer"]),
            _status(d),
        )
    console.print(t)


def _decide(name: str, deal: str, approve: bool) -> None:
    try:
        me = _identity(name, Principal)
        r = me.decide(deal, approve)
        row = next((d for d in me.deals() if d["deal_id"] == deal), None)
        if row:
            TRACE.owner(me.url, row, name, approve)
    except MarketError as exc:
        raise fail(str(exc)) from None
    console.print(f"{deal}: {r['status']}")


def approve(owner: str, deal: str) -> None:
    """Approve a deal that is waiting for you."""
    _decide(owner, deal, True)


def deny(owner: str, deal: str) -> None:
    """Refuse a deal that is waiting for you. The money comes back."""
    _decide(owner, deal, False)


def dispute(agent: str, deal: str, reason: str) -> None:
    """Say that what arrived is not what was agreed. Freezes the money."""
    try:
        r = _identity(agent, Agent).dispute(deal, reason)
    except MarketError as exc:
        raise fail(str(exc)) from None
    console.print(f"{deal}: {r['status']}. The operator decides.")


def attach(app: typer.Typer) -> None:
    app.add_typer(market_app, name="market")
    app.add_typer(operator_app, name="operator")
    app.add_typer(agent_app, name="agent")
    for f in (
        simulate,
        demo,
        join,
        ask,
        mandate,
        buy,
        sell,
        deals,
        approve,
        deny,
        dispute,
        watch,
        mcp,
    ):
        app.command()(f)
