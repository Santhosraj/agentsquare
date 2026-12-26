# Security policy

AgentHaggler decides whether agents may spend money, so reports are taken seriously.

**Please don't open a public issue.** Use the repository's *Security* tab,
*Report a vulnerability*. Include what an attacker can do, what they need first
(an account, a key, network access), and steps to reproduce it.

Especially welcome:

- a deal that settles outside its signed mandate;
- money created, lost, or moved without a matching deal;
- a forged, replayed or altered message that is accepted;
- one side learning the other side's limits, or an agent's private reasoning;
- a way to make the review page sign something its user did not agree to, or to get the
  key out of the browser;
- the MCP server or the `watch` page giving access to a key, or approving anything;
- a change to the audit log or journal that goes unnoticed.

Getting a *model* to accept a bad offer is expected and is not a vulnerability by
itself: the exchange exists because models can be fooled. It still makes a good
addition to the red-team lab.

AgentHaggler is in early development (0.x). Fixes go into the latest version only.
