"""Regenerate docs/root_cause_rules.md from the rule files (the YAML is the source of truth).

    python scripts/export_rules_doc.py
"""
from __future__ import annotations

from pathlib import Path

from denial_agent.rootcause.docgen import render

if __name__ == "__main__":
    target = Path(__file__).resolve().parents[1] / "docs" / "root_cause_rules.md"
    target.write_bytes(render().encode("utf-8"))
    print("wrote", target)
