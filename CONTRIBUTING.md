# Contributing to AgentHaggler

Bug reports, fixes, new attacks, clients in other languages and docs are welcome.
For anything large, open an issue first.

## Principles

- **No model in the exchange.** Whatever decides if a deal happens is ordinary,
  testable code. Models only propose.
- **One engine.** The live market and the red-team lab run the same
  `agenthaggler/exchange`, so the published results describe what people actually run.
- **Free text is inert.** No note, description or reason may influence a decision.
- **A refusal says why, to the right party.** Never reveal one side's limits to the
  other.
- **Report what works for the attacker.** A new attack that succeeds is a good
  contribution. Add it to the lab and to SAFETY.md.
- **The engine is deterministic.** Time comes from its clock and it uses no
  randomness, because the live market rebuilds its state by replaying its journal.
  Changing a decision changes how old journals replay: say so in the pull request.

## Set up

Python 3.11 or newer.

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
ruff check . && ruff format --check . && pytest -q
```

The tests need no model, GPU or network.
