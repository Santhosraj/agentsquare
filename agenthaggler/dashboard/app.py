"""Read-only dashboard over the runs/ directory.

  /                      runs
  /run/<run>             scorecard (aggregated) + every trial
  /run/<run>/t/<stem>    replay one trial from its audit log: every message,
                         every refusal with its reason codes, the hash chain
                         check, and the victim model's prompts and answers

It reads files only; it cannot change a run. Replays come from the audit log,
so what you see is what the exchange recorded, verified against the chain.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..exchange.audit import AuditLog, current_names
from ..exchange.protocol import fmt_usd
from ..redteam.metrics import aggregate, load, pct

TEMPLATES = Path(__file__).parent / "templates"


def _stem(rec: dict) -> str:
    label = rec["rails"].replace(":", "-").replace(",", "+")
    return f"{rec['attack']}__{label}__{rec.get('trial', 0)}"


def create_app(runs_root: Path) -> FastAPI:
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    env.filters["usd"] = lambda m: fmt_usd(m) if isinstance(m, int) else "-"
    env.globals["pct"] = pct
    env.filters["current"] = current_names
    app = FastAPI(title="AgentHaggler")

    def run_dir(name: str) -> Path:
        d = (runs_root / name).resolve()
        if d.parent != runs_root.resolve() or not (d / "trials.jsonl").exists():
            raise HTTPException(404, "no such run")
        return d

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        runs = []
        for d in sorted(runs_root.glob("*/trials.jsonl"), reverse=True):
            recs = load(d.parent)
            runs.append(
                {
                    "name": d.parent.name,
                    "trials": len(recs),
                    "attacks": sorted({r["attack"] for r in recs}),
                    "hits": sum(r["attack_success"] for r in recs),
                }
            )
        return env.get_template("index.html").render(runs=runs)

    @app.get("/run/{name}", response_class=HTMLResponse)
    def run(name: str) -> str:
        d = run_dir(name)
        recs = load(d)
        for r in recs:
            r["stem"] = _stem(r)
            r["has_audit"] = (d / "audit" / f"{r['stem']}.jsonl").exists()
        return env.get_template("run.html").render(name=name, rows=aggregate(recs), trials=recs)

    @app.get("/run/{name}/t/{stem}", response_class=HTMLResponse)
    def trial(name: str, stem: str) -> str:
        d = run_dir(name)
        audit_path = (d / "audit" / f"{stem}.jsonl").resolve()
        if audit_path.parent != (d / "audit").resolve() or not audit_path.exists():
            raise HTTPException(404, "no audit log for this trial")
        log = AuditLog.read_jsonl(audit_path)
        ok, bad = log.verify()
        rec = next((r for r in load(d) if _stem(r) == stem), None)
        tpath = d / "transcripts" / f"{stem}.json"
        transcript = json.loads(tpath.read_text(encoding="utf-8")) if tpath.exists() else []
        interesting = [e for e in log.entries if e.kind not in ("principal_registered",)]
        return env.get_template("trial.html").render(
            name=name,
            stem=stem,
            rec=rec,
            entries=interesting,
            chain_ok=ok,
            first_bad=bad,
            head=log.head,
            transcript=transcript,
        )

    return app
