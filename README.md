# Denial Intelligence Agent (MVP)

Analyses denied healthcare claims: validates uploads, classifies CARC/RARC denials, proposes evidence-backed root
causes and next-best actions, prioritises the worklist, and keeps a human in the loop.

**Synthetic data only. Never upload real patient information.** The schema has no patient fields; patient-like
columns and diagnosis codes are dropped on upload and reported.

## Status

| Milestone | State |
|---|---|
| M0 Scaffold, config, synthetic data generator | done |
| M1 Ingestion, validation, DB, login, data-quality pages | done |
| M2 CARC mapping upload + rule-based classification | done |
| M3 Root-cause + action rule engine | next |
| M4 Prioritisation + worklist | |
| M5 Analytics | |
| M6 Claude explanations + executive summary | |
| M7 Review workflow + audit | |
| M8 Hardening + docs | |

## Setup (Windows, Python 3.9+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install pandas openpyxl pyyaml streamlit streamlit-authenticator bcrypt python-dotenv pytest
.\.venv\Scripts\python.exe -m pip install sqlalchemy --no-deps      # see note below
.\.venv\Scripts\python.exe -m pip install -e . --no-deps
```

> SQLAlchemy is installed with `--no-deps` because its optional `greenlet` dependency has no prebuilt wheel for
> Python 3.9 on Windows and needs a C compiler. `greenlet` is only used for async SQLAlchemy, which this app doesn't use.
> On Python 3.10+ a plain `pip install -e .[dev]` works.

## Run

```powershell
# 1. create the first admin (prompts for a password, min 10 characters)
.\.venv\Scripts\python.exe scripts\create_user.py --username alice --name "Alice Admin" --role admin

# 2. (optional) generate synthetic files into data\synthetic\
.\.venv\Scripts\python.exe scripts\generate_synthetic.py

# 3. start the app
.\.venv\Scripts\python.exe -m streamlit run app\main.py
```

Sign in, then:

1. **Admin → Payer rules**: enter your timely-filing / appeal limits (or load
   `data\synthetic\payer_rules_sample.csv`, whose numbers are placeholders).
2. **Admin → Denial categories**: upload your CARC mapping (`X12_CARC_Denial_Category_Mapping_v2.xlsx`),
   review the preview, and activate it. (Headless alternative:
   `python scripts\import_mapping.py X12_CARC_Denial_Category_Mapping_v2.xlsx --user alice`.)
3. **Upload & validate**: load a denials file.
4. **Classification**: run classification on the batch.

Roles: `analyst` (upload), `reviewer` (review; used from M7), `admin` (everything + users, payer rules, audit log).

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

## Denial-category mapping

Use `X12_CARC_Denial_Category_Mapping_v2.xlsx` (your original plus the columns below; the original is untouched).
`scripts\build_mapping_v2.py` recorded the first-draft decisions; after that the workbook is yours to edit.

| Column | Meaning |
|---|---|
| `CARC`, `Primary Denial Category` | required |
| `Subcategory`, `Suggested RCM Action`, `Description`, `Provenance`, `Source`, `Source URL`, `Notes` | optional |
| `Category Group` | the 16-way roll-up used for analytics (blank = use the detailed category) |
| `Is Denial` | `N` = adjustment that is not a denial (CARCs 1, 2, 3, 24, 45); `Y` = a denial; blank = unknown |
| `Generic CARC` | `Y` = a RARC should refine this code (CARC 16, A1) |
| `Group Code`, `RARC`, `RARC Priority` | add a row per CARC + RARC (one RARC per row); `RARC Priority` (1 wins) breaks ties when a line carries several RARCs |

How a line is classified:

- A row with a blank Group Code / RARC applies to any value. The most specific matching row wins
  (CARC+RARC+group > CARC+RARC > CARC+group > CARC), so a RARC rule always beats the generic CARC row.
- Equally specific rows that disagree: the lowest `RARC Priority` wins; with no priority the line is **Ambiguous**.
- A code with no matching row is **Unmapped**, never guessed.
- A generic CARC whose line has a RARC but no rule is still given the generic category and flagged
  **"RARC rule needed"**. The *Needs mapping* tab lists those RARCs with dollars so you can add rules.
- Lines whose row says `Is Denial = N` are reported separately and are not treated as recoverable.
- Every upload is a new version; previous ones are kept. A mapping with errors is never activated.
- A category labels the *code*, not the root cause. "Suggested action" is your file's generic playbook text for the code,
  shown as such, not as evidence about a particular claim.

## Documentation

- [docs/input_schema.md](docs/input_schema.md) — accepted columns (generated from code).
- `data/synthetic/denials_messy.csv` + `messy_manifest.json` — a deliberately broken file and the list of problems
  the validator must find (used by the tests).
- `data/synthetic/truth.csv` — the root-cause scenario planted on every synthetic line (used from M3 for golden tests).

## Design rules (from the brief)

- A CARC/RARC alone never establishes the complete root cause.
- Rule-based classification is kept separate from AI-generated explanations.
- Every recommendation shows its evidence and the information that is missing.
- No payer policy or claim detail is invented; payer limits come from the user.
- Human review is mandatory before any appeal or submission.
