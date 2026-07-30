"""churnbot — automatic repair of downstream Lean projects after dependency bumps.

Every edit churnbot makes is backed by a compiler diagnostic, and every round
of edits is re-verified by rebuilding. churnbot never claims success unless
`lake build` agrees.
"""

__version__ = "0.4.0"
