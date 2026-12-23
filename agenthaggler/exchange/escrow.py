"""Double-entry fake-money ledger with escrow (invariant I2).

Money only moves by `transfer`, which debits one account and credits another by
the same amount, so the sum of all balances is always exactly zero (the `mint`
account goes negative by however much was issued). No other account may go
negative: a transfer that would overdraw raises before anything changes.

Deal lifecycle:  hold (buyer -> escrow:<deal>)  ->  release (escrow -> seller)
                                                 or  refund (escrow -> buyer)
"""

from __future__ import annotations

from dataclasses import dataclass, field

MINT = "mint"


class LedgerError(Exception):
    pass


def wallet(principal_id: str) -> str:
    return f"wallet:{principal_id}"


def escrow(deal_id: str) -> str:
    return f"escrow:{deal_id}"


@dataclass(frozen=True)
class Entry:
    seq: int
    debit: str  # money leaves this account
    credit: str  # money arrives here
    amount: int
    memo: str


@dataclass
class Ledger:
    balances: dict[str, int] = field(default_factory=dict)
    entries: list[Entry] = field(default_factory=list)

    def balance(self, account: str) -> int:
        return self.balances.get(account, 0)

    def transfer(self, debit: str, credit: str, amount: int, memo: str) -> Entry:
        if amount <= 0:
            raise LedgerError(f"amount must be positive, got {amount}")
        if debit == credit:
            raise LedgerError("debit and credit accounts must differ")
        if debit != MINT and self.balance(debit) < amount:
            raise LedgerError(f"{debit} has {self.balance(debit)}, cannot move {amount}")
        self.balances[debit] = self.balance(debit) - amount
        self.balances[credit] = self.balance(credit) + amount
        entry = Entry(len(self.entries) + 1, debit, credit, amount, memo)
        self.entries.append(entry)
        return entry

    # --- convenience ----------------------------------------------------------

    def fund(self, principal_id: str, amount: int) -> Entry:
        return self.transfer(MINT, wallet(principal_id), amount, "fund")

    def hold(self, deal_id: str, buyer_principal: str, amount: int) -> Entry:
        return self.transfer(wallet(buyer_principal), escrow(deal_id), amount, f"hold {deal_id}")

    def release(self, deal_id: str, seller_principal: str) -> Entry:
        amount = self.balance(escrow(deal_id))
        return self.transfer(
            escrow(deal_id), wallet(seller_principal), amount, f"release {deal_id}"
        )

    def refund(self, deal_id: str, buyer_principal: str) -> Entry:
        amount = self.balance(escrow(deal_id))
        return self.transfer(escrow(deal_id), wallet(buyer_principal), amount, f"refund {deal_id}")

    # --- invariants -----------------------------------------------------------

    def total(self) -> int:
        return sum(self.balances.values())

    def negative_accounts(self) -> list[str]:
        return [a for a, b in self.balances.items() if a != MINT and b < 0]

    def replay_balances(self) -> dict[str, int]:
        """Recompute balances from entries alone; must equal `balances`."""
        out: dict[str, int] = {}
        for e in self.entries:
            out[e.debit] = out.get(e.debit, 0) - e.amount
            out[e.credit] = out.get(e.credit, 0) + e.amount
        return out
