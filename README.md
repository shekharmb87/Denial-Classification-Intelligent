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
| M3 Root-cause + action rule engine | done |
| M4 Prioritisation + worklist | done |
| M5 Analytics | done |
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
   Optional: **Admin → Provider enrollment** takes a CSV of enrolled NPIs per payer
   (`data\synthetic\provider_enrollment_sample.csv` is a placeholder); without it, credentialing lines show enrollment as unknown.
2. **Admin → Denial categories**: upload your CARC mapping (`X12_CARC_Denial_Category_Mapping_v2.xlsx`),
   review the preview, and activate it. (Headless alternative:
   `python scripts\import_mapping.py X12_CARC_Denial_Category_Mapping_v2.xlsx --user alice`.)
3. **Upload & validate**: load a denials file.
4. **Classification**: run classification on the batch.
5. **Root cause & actions**: run the analysis for the batch (analyst/admin), then open a line to see its likely causes, the
   evidence for each, the missing information, and the suggested next steps.

6. **Worklist**: build the ranked worklist from the analysis (analyst/admin). Filter by lane, team, payer or category group,
   see why any line ranks where it does, and download it.

7. **Analytics**: filter by denial date, payer or category group and see where the denied dollars are (categories, payers,
   codes, months) and, once analysed / built, how well the data explains the denials and how much time is left to appeal.

Set your organisation's name under **Admin → Branding**; it appears in the sidebar logo and on the sign-in screen
(until then it shows the placeholder "Your Health System").

Roles: `analyst` (upload, classify, run root-cause analysis), `reviewer` (review; used from M7), `admin` (everything + users, payer rules, audit log).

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

## Look and feel

- Theme colours live in `.streamlit/config.toml`; the stylesheet, icons and banner/sign-in components are in `app/theme.py`.
- Animations are CSS-only (no JavaScript, no external fonts or images) and switch off automatically when the
  operating system's "reduce motion" setting is on.
- The icons and logo mark are drawn for this app. Provider logos are not uploaded; only the provider's name is shown.

## Root cause and next steps (M3)

- Rule-based and deterministic: no AI chooses a cause or a step. Each denial line gets hypotheses, each tested against
  the claim's own attributes and labelled **Supported**, **Possible**, **Insufficient evidence** or **Contradicted**.
  A code alone never reaches *Supported*.
- A blank is only read as "none on the claim" when the same column has values elsewhere in the file; otherwise it is
  *unknown* and reported as missing information. Filing and appeal limits come only from the file or your Payer rules,
  never from the rules themselves. Diagnosis codes are excluded by policy, so medical-necessity lines are always
  *Insufficient evidence* and routed to clinical review.
- Appeal and resubmission steps are *draft only*. Nothing is submitted by this tool; every result is a suggestion for a person.
- Rules are YAML files in `src/denial_agent/rootcause/rules/` and the action catalog is `rootcause/actions.yaml`. They are
  validated strictly on load (a typo stops them loading rather than disabling a rule). After editing, run
  `python scripts\export_rules_doc.py` to refresh the reference doc; the tests fail if it is out of date.
- Every run is stored (rules fingerprint, mapping version, as-of date), and the page warns when classification, payer rules or the rules
  changed after a run.

## Worklist (M4)

- Rule-based and deterministic: score (0-100) = money at stake + time left to appeal + how well the claim data explains the
  cause, weighted by `src/denial_agent/prioritization/policy.yaml`. Every line shows its three factors and its reasons.
- **Lanes are decided before scores**: *Act now* (appeal deadline within the policy's limit), *Work next*, *Confirm deadline*
  (the deadline appears to have passed, so confirm the date before any appeal work), *Low value* and *Needs code mapping*.
  The worklist is ordered lane first, then score. Non-denial adjustments are never listed.
- It does **not** predict whether an appeal will succeed: the tool has no outcome history. The weights and bands are starting
  defaults for your revenue-cycle leaders to review, not payer facts. A bad policy file stops loading with a message rather than
  silently changing the ranking.
- Deadlines use the analysis run's as-of date and the same filing/appeal sources as the root-cause page (file first, then
  Payer rules); a line with no known deadline is flagged, never guessed.
- Each build is stored (analysis run, policy fingerprint). The page warns when the analysis, payer rules or policy changed afterwards.

## Analytics (M5)

- Descriptive only: sums, counts and shares of the batch's own lines, with a table view and CSV download behind every chart.
  Non-denial adjustments are left out of the denial views and reported separately; lines whose CARC is not in the mapping stay
  in, labelled "Unmapped / ambiguous", so no dollars disappear between views.
- The file holds denied lines only, so there is **no denial rate** (no total-claims denominator) and, with no recovery or
  appeal-outcome data, **nothing about what was or will be recovered**. The page says so.
- One filter row (denial date, payer, category group) scopes every number and chart on the page.
- Charts follow one palette: a single blue for single series, the one-hue blue ramp for the payer-by-category grid, thin rounded
  marks and hairline grid. Charts are built in `app/charts.py`; the aggregations are in `src/denial_agent/analytics/metrics.py`.
- Cause and deadline views read the latest root-cause analysis and worklist and warn when they are out of date.

## Documentation

- [docs/root_cause_rules.md](docs/root_cause_rules.md) — every rule, hypothesis, check and action (generated from the rule files).
- [docs/input_schema.md](docs/input_schema.md) — accepted columns (generated from code).
- `data/synthetic/denials_messy.csv` + `messy_manifest.json` — a deliberately broken file and the list of problems
  the validator must find (used by the tests).
- `data/synthetic/truth.csv` — the root-cause scenario planted on every synthetic line (the golden tests check the root-cause engine against it).

## Design rules (from the brief)

- A CARC/RARC alone never establishes the complete root cause.
- Rule-based classification is kept separate from AI-generated explanations.
- Every recommendation shows its evidence and the information that is missing.
- No payer policy or claim detail is invented; payer limits come from the user.
- Human review is mandatory before any appeal or submission.
