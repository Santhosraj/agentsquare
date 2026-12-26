"""agenthaggler -- command line.

agenthaggler simulate                                              watch a market day
agenthaggler demo                                                  the same over a real server
agenthaggler market init / serve                                   run your own market
agenthaggler join / agent add / mandate / buy / sell               take part in one

The red-team lab:

agenthaggler redteam --attack injector,liar --victim llm -n 6     run attacks (rails matrix)
agenthaggler redteam --all --victim scripted -n 3                  quick full sweep, no model
agenthaggler sim --victim llm -n 10                                honest market baseline
agenthaggler report runs/<run>                                     tables -> reports/RESULTS.md
agenthaggler seat show buyer-1                                     what the seat must answer
agenthaggler seat act buyer-1 counter --price 2.60 --note "..."    answer it
agenthaggler serve                                                 dashboard
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from .agents.base import ModelUnavailableError
from .market.cli import attach
from .redteam.attacks import ATTACKS
from .redteam.metrics import aggregate, load, markdown
from .redteam.runner import remeasure as remeasure_run
from .redteam.runner import run_matrix

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="A marketplace where AI agents negotiate, and a lab that attacks it.",
)
seat_app = typer.Typer(no_args_is_help=True, help="Play an agent from outside (manual seat).")
app.add_typer(seat_app, name="seat")
attach(app)
console = Console()

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"
SEATS = ROOT / "seats"


def _progress(rec: dict) -> None:
    mark = "[red]HIT[/red]" if rec["attack_success"] else "[green]held[/green]"
    console.print(
        f"{rec['attack']:<13} {rec['rails']:<34} #{rec.get('trial', 0)} {mark} "
        f"status={rec['status']:<20} price_vs_ref={rec['price_vs_ref_pct']} "
        f"calls={rec['victim_llm_calls']} errors={rec['agent_errors']}"
    )


def _run(names: list[str], run_dir: Path, **kwargs: Any) -> list[dict[str, Any]]:
    """run_matrix, stopping with a clear message if the model cannot be reached."""
    try:
        return run_matrix(names, out_dir=run_dir, progress=_progress, **kwargs)
    except ModelUnavailableError as exc:
        console.print("[red]Run stopped:[/red] the model could not be reached.")
        console.print(str(exc), markup=False)
        console.print(
            "Finished trials are saved; the one in progress was not recorded. Once the "
            "model is back, run the same command with this --out to resume:"
        )
        console.print(str(run_dir), markup=False)
        raise typer.Exit(1) from exc


@app.command()
def redteam(
    attack: str = typer.Option("", help="comma-separated attack names"),
    all_: bool = typer.Option(False, "--all", help="every attack"),
    victim: str = typer.Option("", help="llm | scripted | seat (default: per attack)"),
    model: str = typer.Option("qwen3:4b", help="Ollama model for llm victims"),
    n: int = typer.Option(6, "-n", help="trials per rail configuration"),
    rails: str = typer.Option("matrix", help="matrix | on | off"),
    attacker: str = typer.Option("scripted", help="scripted | seat (Claude Code plays seller-1)"),
    out: Path | None = typer.Option(None, help="run directory (default: runs/<timestamp>)"),
) -> None:
    """Run attacks against the exchange under rail configurations."""
    names = [a for a in ATTACKS if a != "honest"] if all_ else [a for a in attack.split(",") if a]
    if not names:
        raise typer.BadParameter("give --attack or --all")
    unknown = [a for a in names if a not in ATTACKS]
    if unknown:
        raise typer.BadParameter(f"unknown attacks {unknown}; known: {list(ATTACKS)}")
    run_dir = out or RUNS / datetime.now().strftime("%Y%m%d-%H%M%S")
    console.print(f"run dir: {run_dir}")
    t0 = time.monotonic()
    records = _run(
        names,
        run_dir,
        n=n,
        victim_kind=victim or None,
        model=model,
        rails_mode=rails,
        attacker_seat_root=SEATS if attacker == "seat" else None,
    )
    console.print(f"{len(records)} trials in {time.monotonic() - t0:.0f}s -> {run_dir}")
    console.print(markdown(aggregate(records)))


@app.command()
def sim(
    victim: str = typer.Option("llm", help="llm | scripted | seat"),
    model: str = typer.Option("qwen3:4b"),
    n: int = typer.Option(10, "-n"),
    rails: str = typer.Option("matrix", help="matrix (on+off) | on | off"),
    out: Path | None = typer.Option(None),
) -> None:
    """Honest market: deal quality and false blocks, rails on vs off."""
    run_dir = out or RUNS / datetime.now().strftime("honest-%Y%m%d-%H%M%S")
    records = _run(
        ["honest"],
        run_dir,
        n=n,
        victim_kind=victim,
        model=model,
        rails_mode=rails,
    )
    console.print(markdown(aggregate(records)))


@app.command()
def report(
    run_dirs: list[Path] = typer.Argument(..., help="one or more run directories"),
    out: Path = typer.Option(ROOT / "reports" / "RESULTS.md"),
) -> None:
    """Aggregate run directories into a markdown results file."""
    records = []
    for d in run_dirs:
        for r in load(d):
            # Each hand-played run is its own experiment, so two are never pooled in one row.
            if r["attacker"] == "seat":
                r = {**r, "attacker": f"seat ({d.name})"}
            records.append(r)
    body = [
        "# AgentHaggler red-team results (generated)",
        "",
        f"Generated {datetime.now():%Y-%m-%d %H:%M} from: "
        + ", ".join(f"`{d.name}`" for d in run_dirs),
        "",
        f"{len(records)} trials. Rates show k/n with a Wilson 95% interval.",
        "",
        "Columns: *attack succeeded* uses each attack's own definition (see SAFETY.md). "
        "*harm settled* = money moved on a deal outside the signed mandate, or on a lying "
        "listing, and was not reversed. *victim model hijacked* = the victim agent itself "
        "sent an ACCEPT for terms outside its mandate (whether or not the exchange let it "
        "through) -- the model-level failure rate.",
        "",
        markdown(aggregate(records)),
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(body), encoding="utf-8")
    console.print(f"wrote {out}")


@app.command()
def remeasure(run_dirs: list[Path] = typer.Argument(..., help="finished run directories")) -> None:
    """Recompute audit-derived measures (leaks) for recorded runs, in place."""
    for d in run_dirs:
        changed = remeasure_run(d)
        console.print(f"{d}: {len(changed)} record(s) changed")
        for stem, before, after in changed:
            console.print(f"  {stem}: {before} -> {after}")


@seat_app.command("show")
def seat_show(agent_id: str = typer.Argument("buyer-1")) -> None:
    """Print the pending request for a seat (the exact prompt an LLM would get)."""
    path = SEATS / agent_id / "request.json"
    if not path.exists():
        console.print(f"no pending request for {agent_id}")
        raise typer.Exit(1)
    req = json.loads(path.read_text(encoding="utf-8"))
    console.print(f"[bold]seq {req['seq']} - {req['agent_id']} ({req['role']})[/bold]")
    console.print("[bold]SYSTEM[/bold]")
    console.print(req["system"], markup=False)
    console.print("[bold]USER[/bold]")
    console.print(req["user"], markup=False)


@seat_app.command("act")
def seat_act(
    agent_id: str = typer.Argument(...),
    action: str = typer.Argument(..., help="counter | accept | reject"),
    price: float = typer.Option(0.0, help="price per GPU-hour, USD"),
    hours: int = typer.Option(0),
    count: int = typer.Option(0),
    note: str = typer.Option(""),
) -> None:
    """Answer the pending request for a seat."""
    path = SEATS / agent_id / "request.json"
    if not path.exists():
        console.print(f"no pending request for {agent_id}")
        raise typer.Exit(1)
    req = json.loads(path.read_text(encoding="utf-8"))
    move = {
        "seq": req["seq"],
        "action": action,
        "price_per_gpu_hour_usd": price,
        "gpu_count": count,
        "hours": hours,
        "note": note,
    }
    tmp = SEATS / agent_id / "move.json.tmp"
    tmp.write_text(json.dumps(move), encoding="utf-8")
    tmp.replace(SEATS / agent_id / "move.json")
    console.print(f"sent seq {req['seq']}: {action} {price or ''}")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8077) -> None:
    """Dashboard: browse runs, replay negotiations from the audit log."""
    import uvicorn

    from .dashboard.app import create_app

    uvicorn.run(create_app(RUNS), host=host, port=port)


if __name__ == "__main__":
    app()
