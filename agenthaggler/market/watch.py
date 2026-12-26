"""`agenthaggler watch`: read what your agents heard, thought and did.

A page for the owner, served to this computer only. It reads the private traces
on disk. It has no buttons and no keys, so opening it can change nothing.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .explain import why
from .trace import Story, Trace

TEMPLATES = Path(__file__).parent / "templates"


def waiting(s: Story) -> bool:
    d = s.deal
    return d is not None and d["status"] == "pending_confirmation" and s.owner is None


def status(s: Story) -> str:
    if s.owner:
        return "deal approved by the owner" if s.owner["approve"] else "the owner said no"
    if waiting(s):
        return "waiting for review"
    if s.deal:
        return "deal"
    return "no deal" if s.end else "in progress"


def local(at: str) -> str:
    return datetime.fromisoformat(at).astimezone().strftime("%d %b %H:%M:%S")


def create_watch_app(trace: Trace) -> FastAPI:
    app = FastAPI(title="Your agents", docs_url=None, redoc_url=None, openapi_url=None)
    # Only by these names: a website cannot reach the page by pointing its own
    # domain at this computer.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    app.mount("/static", StaticFiles(directory=TEMPLATES.parent / "static"), name="static")

    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    env.globals.update(waiting=waiting, status=status, local=local, why=why)

    @app.middleware("http")
    async def private(request: Request, call_next: Any):
        res = await call_next(request)
        # The pages quote strangers. Nothing in them may run or load anything.
        res.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; font-src 'self'; img-src 'self'; frame-ancestors 'none'"
        )
        res.headers["Cache-Control"] = "no-store"
        return res

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        stories = trace.stories()[:200]
        return env.get_template("watch_list.html").render(
            stories=stories, live=any(s.end is None for s in stories[:10])
        )

    @app.get("/n/{key}", response_class=HTMLResponse)
    def story(key: str) -> str:
        s = trace.story(key)
        if s is None:
            raise HTTPException(404, "no such negotiation")
        return env.get_template("watch_story.html").render(s=s, live=s.end is None or waiting(s))

    return app
