"""The simulated broker: paper accounts, double-entry ledger, orders (OMS), risk checks,
fill engine and positions. See docs/01-how-markets-work.md §7-8 for the real-world model.

Layers (each only talks to the one below it):
    api / engine  →  oms (place, cancel, replace)  →  execution (apply a fill)  →  ledger
                     risk (pre-trade checks)           matching (pure fill rules)
"""
