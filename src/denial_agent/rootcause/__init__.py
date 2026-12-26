"""Rule-based root-cause hypotheses and next-best actions (no AI).

A CARC/RARC says *what the payer said*; it does not by itself establish *why* the claim failed. This
package turns a classified denial line into hypotheses, each tested against the claim's own attributes:

    supported     the claim data corroborates the cause
    possible      the code points at this cause but nothing in the data confirms or rules it out
    insufficient  a field needed to judge it is not in the data (listed as missing information)
    contradicted  the claim data argues against it

Rules are plain YAML under ``rules/`` so the revenue-cycle SME can read and edit them.
"""
