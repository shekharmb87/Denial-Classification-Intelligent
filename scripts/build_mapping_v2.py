"""One-off helper: derive a v2 mapping workbook from the original, adding roll-up columns.

    python scripts/build_mapping_v2.py [original.xlsx] [--out v2.xlsx] [--force]

The ORIGINAL IS NEVER MODIFIED. The output is a normal workbook you own and edit; upload it under
Admin > Denial categories. This script only records the first-draft decisions in one reviewable place:

* Category Group: a 16-way roll-up of the detailed "Primary Denial Category" values (draft; edit freely).
* Is Denial: N for CARCs 1, 2, 3, 24 and 45 (as instructed by the RCM SME); Y for everything else.
* Generic CARC: Y for CARC 16 and A1 (so a RARC can refine them); N otherwise.
* Group Code / RARC / RARC Priority: added empty. Add rows to categorise a CARC by RARC.

It refuses to overwrite an existing output file unless --force is given (so your edits are safe).
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections import OrderedDict
from copy import copy
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

NON_DENIAL_CARCS = {"1", "2", "3", "24", "45"}
GENERIC_CARCS = {"16", "A1"}

# group -> detailed categories (exactly the 60 values present in the original workbook)
GROUPS = OrderedDict([
    ("Patient Responsibility", ["Patient Financial Responsibility"]),
    ("Contractual Adjustment", ["Contractual / Capitation", "Contractual / Pricing"]),
    ("Eligibility", ["Eligibility / Coverage", "Eligibility / Member Data"]),
    ("Coordination of Benefits", ["Coordination of Benefits", "COB / Prior Payer", "Payer / COB Routing"]),
    ("Authorization", ["Authorization / Referral", "Authorization / Provider", "Network / Referral"]),
    ("Provider Credentialing", [
        "Provider Data / Credentialing", "Provider Data / Enrollment", "Provider Eligibility / Credentialing",
        "Provider Eligibility / Enrollment", "Provider Eligibility / Rendering", "Provider Eligibility / Specialty",
        "Contracting / Provider Enrollment", "Laboratory / CLIA"]),
    ("Billing & Claim Data", ["Registration / Billing", "Claim Information / Related Claim",
                              "Provider Data / Claim Data"]),
    ("Coding", [
        "Coding / Billing", "Coding / CPT-HCPCS", "Coding / Diagnosis", "Coding / E&M",
        "Coding / Institutional Billing", "Coding / Modifier", "Coding / Qualifying Service",
        "Coding / Revenue Code", "Clinical / Coding", "Clinical / Diagnosis-Based Pricing"]),
    ("Bundling", ["Bundling / Coding", "Bundling / Inclusive", "Bundling / NCCI"]),
    ("Medical Necessity", [
        "Medical Necessity", "Medical Necessity / Length of Stay", "Medical Necessity / Level of Care",
        "Medical Necessity / Utilization", "Clinical / Medical Necessity", "Medical Policy / Experimental",
        "Medical Review / Audit", "Clinical Quality / HAC"]),
    ("Documentation", ["Documentation / Attachment", "Documentation / Medical Records",
                       "Documentation / Patient Information", "Documentation / Provider Records"]),
    ("Timely Filing", ["Timely Filing"]),
    ("Duplicate", ["Duplicate", "Duplicate / Prior Payment"]),
    ("Coverage & Benefits", ["Coverage / Benefit Exclusion", "Coverage / Diagnosis Exclusion",
                             "Coverage / Program Criteria", "Coverage / Program Limits", "Benefit Limits",
                             "Contractual / Managed Care"]),
    ("Network", ["Network / Out-of-Network"]),
    ("Appeals & Other", ["Appeals / Administrative", "Appeals / Timely Filing", "General / Unspecified Denial"]),
])
GROUP_OF = {cat: group for group, cats in GROUPS.items() for cat in cats}
assert len(GROUPS) == 16 and len(GROUP_OF) == sum(len(v) for v in GROUPS.values()), "duplicate category in GROUPS"

NEW_COLUMNS = ["Category Group", "Is Denial", "Generic CARC", "Group Code", "RARC", "RARC Priority"]
WIDTHS = [26, 11, 13, 12, 10, 14]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", nargs="?", default="X12_CARC_Denial_Category_Mapping.xlsx")
    parser.add_argument("--out", default=None)
    parser.add_argument("--force", action="store_true", help="overwrite the output if it already exists")
    args = parser.parse_args()

    src = Path(args.source)
    out = Path(args.out) if args.out else src.with_name(src.stem + "_v2.xlsx")
    if out.resolve() == src.resolve():
        print("Refusing to overwrite the original workbook.")
        return 1
    if out.exists() and not args.force:
        print("{} already exists; it may contain your edits. Use --force to overwrite.".format(out))
        return 1

    wb = openpyxl.load_workbook(src)
    ws = wb["CARC Mapping"]
    header = [c.value for c in ws[1]]
    col = {name: i + 1 for i, name in enumerate(header)}
    for needed in ("CARC", "Primary Denial Category"):
        if needed not in col:
            print("Missing column {!r} in {}".format(needed, src))
            return 1
    first_new = ws.max_column + 1
    style_src = ws.cell(row=1, column=ws.max_column)

    for offset, (name, width) in enumerate(zip(NEW_COLUMNS, WIDTHS)):
        cell = ws.cell(row=1, column=first_new + offset, value=name)
        cell.font, cell.fill, cell.border = copy(style_src.font), copy(style_src.fill), copy(style_src.border)
        cell.alignment = copy(style_src.alignment)
        ws.column_dimensions[get_column_letter(first_new + offset)].width = width

    unknown = set()
    n_rows = ws.max_row
    for r in range(2, n_rows + 1):
        carc = str(ws.cell(row=r, column=col["CARC"]).value).strip()
        cat = str(ws.cell(row=r, column=col["Primary Denial Category"]).value).strip()
        if cat not in GROUP_OF:
            unknown.add(cat)
        ws.cell(row=r, column=first_new, value=GROUP_OF.get(cat, ""))
        ws.cell(row=r, column=first_new + 1, value="N" if carc in NON_DENIAL_CARCS else "Y")
        ws.cell(row=r, column=first_new + 2, value="Y" if carc in GENERIC_CARCS else "N")
    if unknown:
        print("These categories have no group assigned: {}".format(sorted(unknown)))
        return 1

    last = n_rows + 300   # room for extra RARC rows
    for letter_offset in (1, 2):
        dv = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
        letter = get_column_letter(first_new + letter_offset)
        dv.add("{0}2:{0}{1}".format(letter, last))
        ws.add_data_validation(dv)
    ws.freeze_panes = ws.freeze_panes or "B2"

    # ---- Read Me: record what changed and how to use the new columns ---------------------------
    rm = wb["Read Me"]
    today = dt.date.today().isoformat()
    for item, details in [
        ("Version 2 ({})".format(today),
         "Columns I-N added to 'CARC Mapping'. Columns A-H are unchanged from the original workbook."),
        ("Category Group", "A 16-way roll-up of 'Primary Denial Category' used for analytics. First draft prepared "
                           "for RCM SME review; analyst-derived, not an X12 taxonomy. Edit column I freely."),
        ("Is Denial", "N = adjustment that is not a denial to work (CARCs 1, 2, 3, 24, 45, per the RCM SME). "
                      "Y = treat as a denial. Blank = unknown."),
        ("Generic CARC", "Y = the CARC is too generic to categorise on its own (CARC 16, A1). When a line has a "
                         "RARC but no CARC+RARC rule, the app flags it as 'needs a RARC rule'."),
        ("CARC + RARC rules", "To categorise by RARC, add a row with the same CARC and ONE RARC code in column M "
                              "(optionally Group Code in L), then fill the category, Category Group and Is Denial for that "
                              "combination. RARC rows always take precedence over the plain CARC row. If a line can "
                              "carry several RARCs that map differently, give the rows a RARC Priority (1 wins); "
                              "otherwise the line is flagged Ambiguous."),
    ]:
        rm.append([item, details])
    for row in rm.iter_rows(min_row=rm.max_row - 4, max_row=rm.max_row):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    # ---- Group Summary sheet ---------------------------------------------------------------------
    summary = wb.create_sheet("Group Summary")
    summary.append(["Category Group", "Detailed categories", "CARC count", "Non-denial CARCs", "Example CARCs"])
    per_group = {g: [] for g in GROUPS}
    for r in range(2, n_rows + 1):
        carc = str(ws.cell(row=r, column=col["CARC"]).value).strip()
        per_group[ws.cell(row=r, column=first_new).value].append(carc)
    for group, cats in GROUPS.items():
        codes = per_group[group]
        summary.append([group, len(cats), len(codes), ", ".join(c for c in codes if c in NON_DENIAL_CARCS),
                        ", ".join(codes[:8])])
    for c, w in zip("ABCDE", (26, 20, 12, 18, 60)):
        summary.column_dimensions[c].width = w
    for cell in summary[1]:
        cell.font = copy(ws.cell(row=1, column=1).font)
        cell.fill = copy(ws.cell(row=1, column=1).fill)

    wb.save(out)
    print("Wrote {} ({} CARC rows, {} groups). Original left untouched.".format(out, n_rows - 1, len(GROUPS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
