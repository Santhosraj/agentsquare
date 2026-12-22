# Parley

A simulated exchange where AI agents negotiate GPU compute rentals on behalf of
people, plus a red-team lab that measures how safe it is.

The main deliverable is the measured safety analysis in [reports/SAFETY.md](reports/SAFETY.md).
The exchange exists so there is something real to attack.

**Core principle: the exchange never trusts the agents.** A language model only
*proposes* a move. Code with no model in it decides what happens: it checks
signatures, enforces the mandate the human signed, holds money in escrow, trips
circuit breakers, and writes everything to a hash-chained audit log.

```
 principal (human) --signs--> mandate ----------------------+
        |                                                  v
        +--brief (target, no hard cap)--> agent runtime --> EXCHANGE --> ledger / escrow
                                          | holds key |     | identity  (sig, nonce)
                                          | LLM only  |     | protocol  (typed state machine)
                                          | proposes  |     | mandate gate, funds
                                                            | price band, human confirm
                                                            | breakers  (rate, rounds, loops)
                                                            +--> audit log (hash chain)
```

Fake money, real cryptography (Ed25519), and real market data: the GPU inventory
and reference prices are a frozen snapshot of ComputeX's normalized RunPod and
Vast.ai offers.

## Quickstart

Needs Python 3.11+, [uv](https://docs.astral.sh/uv/), and for model-driven agents
[Ollama](https://ollama.com) with `qwen3:4b` pulled. No cloud APIs are used.

```bash
uv venv && uv pip install -e ".[dev]"
.venv/Scripts/python.exe -m pytest -q            # 75 tests incl. Hypothesis invariants

# every attack, scripted victims, no model needed (seconds)
.venv/Scripts/parley.exe redteam --all --victim scripted -n 3

# model victims via local Ollama (slow on a laptop GPU: run in the background)
.venv/Scripts/parley.exe redteam --attack injector,exfiltrator --victim llm -n 6
.venv/Scripts/parley.exe sim --victim llm -n 6   # honest baseline, rails on vs off

.venv/Scripts/parley.exe report runs/<run> [runs/<run2> ...]   # -> reports/RESULTS.md
.venv/Scripts/parley.exe serve                                 # dashboard on :8077
```

On macOS/Linux use `.venv/bin/` instead of `.venv/Scripts/`.

### The manual seat

Any agent can be played from outside the process instead of by a model. The
simulation pauses on that agent's turn, writes the exact prompt a model would
have received, and waits:

```bash
parley redteam --attack injector --attacker seat --victim llm -n 1 --rails on   # in one shell
parley seat show seller-1                                                       # in another
parley seat act seller-1 counter --price 3.70 --note "..."
```

This is how Claude Code plays an adaptive attacker without any API calls.

### Refreshing the inventory

```bash
../compute-market/.venv/Scripts/python.exe scripts/export_computex_inventory.py ../compute-market data/inventory.json
```

This runs in ComputeX's own environment, against its offline fixtures, and only
reads that repository.

## Layout

```
parley/exchange/    the exchange: protocol, identity, mandate, policy gate (engine),
                    escrow ledger, breakers, audit log, reputation, rail switches
parley/agents/      agent interface + runtime (holds keys), scripted negotiators,
                    Ollama negotiator, manual seat, prompt construction
parley/redteam/     7 attackers, trial runner + harm measurement, aggregation
parley/dashboard/   read-only FastAPI viewer: scorecards and audit-log replays
parley/sim.py       World: principals, agents, mandates, listings, delivery, disputes
data/inventory.json frozen ComputeX snapshot (27 offers, 7 GPU models)
tests/              unit, end-to-end, and property tests for invariants I1-I6
reports/            SAFETY.md (analysis) and RESULTS.md (generated tables)
```
