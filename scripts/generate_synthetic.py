"""Write synthetic denial files into data/synthetic/.

    python scripts/generate_synthetic.py [--invoices 300] [--seed 7]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from denial_agent import config, synthetic


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invoices", type=int, default=300)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    out = config.DATA_DIR / "synthetic"
    out.mkdir(parents=True, exist_ok=True)

    clean, truth = synthetic.generate(args.invoices, args.seed)
    messy, manifest = synthetic.make_messy(clean, args.seed + 4)

    clean.to_csv(out / "denials_clean.csv", index=False)
    clean.to_excel(out / "denials_clean.xlsx", index=False)
    messy.to_csv(out / "denials_messy.csv", index=False)
    truth.to_csv(out / "truth.csv", index=False)
    synthetic.payer_rules_sample().to_csv(out / "payer_rules_sample.csv", index=False)
    synthetic.enrollment_sample(clean).to_csv(out / "provider_enrollment_sample.csv", index=False)
    (out / "messy_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print("Wrote {} rows / {} invoices (clean) and {} rows (messy) to {}".format(
        len(clean), clean["invoice_number"].nunique(), len(messy), Path(out)))


if __name__ == "__main__":
    main()
