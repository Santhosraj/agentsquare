"""Makes a folder that is ready to go on Cloudflare: python build.py [FOLDER]

FOLDER/              this folder's files
FOLDER/src           plus the parts of the package that a market needs, and market.yaml:
                     yours from this folder, or the neighbourhood example
FOLDER/front/public  the door, and files that Cloudflare serves without waking the market

On Windows, choose a FOLDER on the same drive as your user folder (usually C:), or
Cloudflare's installer cannot find its own Python. The steps after this one are in
docs/HOSTING.md.
"""

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).parent
REPO = HERE.parent.parent
PACKAGE = REPO / "agentsquare"
HEADERS = """/static/*
  X-Content-Type-Options: nosniff
  Cache-Control: public, max-age=3600
/how
  X-Content-Type-Options: nosniff
  Referrer-Policy: same-origin
  Content-Security-Policy: {csp}
"""


def main(out: Path) -> None:
    ours = ("pyproject.toml", "uv.lock", "wrangler.jsonc", "src", "front")
    for name in ours:
        if (HERE / name).is_dir():
            if (out / name).exists():
                shutil.rmtree(out / name)
            shutil.copytree(HERE / name, out / name)
        else:
            out.mkdir(parents=True, exist_ok=True)
            shutil.copy(HERE / name, out / name)
    code, public = out / "src" / "agentsquare", out / "front" / "public"
    skip = shutil.ignore_patterns("__pycache__", "cli.py", "mcp_server.py", "demo.py",
                                  "simulation.py", "watch.py", "trace.py", "*.yaml", "*.json", "*.md")  # fmt: skip
    code.mkdir()
    shutil.copy(PACKAGE / "__init__.py", code)
    for part in ("exchange", "market"):
        shutil.copytree(PACKAGE / part, code / part, ignore=skip)

    (code / "agents").mkdir()
    for name in ("__init__.py", "base.py", "haggler.py"):  # the samples bargain with these
        shutil.copy(PACKAGE / "agents" / name, code / "agents")

    own = HERE / "market.yaml"
    config = own if own.exists() else PACKAGE / "market" / "data" / "neighbourhood.yaml"
    shutil.copy(config, out / "src" / "market.yaml")

    shutil.copytree(PACKAGE / "market" / "static", public / "static")
    shutil.copy(REPO / "docs" / "index.html", public / "how.html")
    csp = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
           "font-src data:; img-src data:; frame-ancestors 'none'; base-uri 'none'")  # fmt: skip
    (public / "_headers").write_text(HEADERS.format(csp=csp), encoding="utf-8", newline="\n")
    (public / "robots.txt").write_text("User-agent: *\nAllow: /\n", encoding="utf-8", newline="\n")
    print(f"{out} is ready, with {config.relative_to(REPO).as_posix()}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else HERE / "build").resolve())
