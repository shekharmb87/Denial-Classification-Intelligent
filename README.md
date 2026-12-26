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
| M6 Claude explanations + executive summary | done |
| M7 Review workflow + audit | done |
| M8 Hardening + docs | done |

## Setup (Windows, Python 3.9+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-deps -r requirements-tested.txt   # the exact versions the tests ran on
.\.venv\Scripts\python.exe -m pip install -e . --no-deps
.\.venv\Scripts\python.exe scripts\check_setup.py                                 # tells you what is missing, changes nothing
```

> `--no-deps` is deliberate: `requirements-tested.txt` already lists every package, and it keeps SQLAlchemy from asking for
> `greenlet`, which has no prebuilt wheel for Python 3.9 on Windows and is only used for async SQLAlchemy (not used here).
> On Python 3.10+ a plain `pip install -e ".[dev]"` also works, and picks newer versions that have not been tested.
> `pyproject.toml` states the supported ranges; `requirements-tested.txt` is the known-good set.

**Keep the data out of cloud-synced folders.** The database (`data\*.db`) and the login signing key live in `data\` by default. If this
project sits inside OneDrive, Dropbox or similar, they are copied to that cloud. Point `DENIAL_DB_PATH` (in `.env`) at a local
folder; `check_setup.py` warns when it sees this. See [docs/security.md](docs/security.md).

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

8. **Executive summary** and the **AI** explanation on a line (optional): an admin turns AI on under **Admin > AI**, and an analyst
   then asks for a plain-language explanation of one line or a written summary of the batch.

9. **Review**: a reviewer (or admin) approves, rejects, or asks for more information on each suggested step; an analyst marks a step
   done once a person has completed it outside the tool. **Admin > Audit log** shows everything that happened.

Set your organisation's name under **Admin → Branding**; it appears in the sidebar logo and on the sign-in screen
(until then it shows the placeholder "Your Health System").

Roles: `analyst` (upload, classify, run root-cause analysis), `reviewer` (approves or rejects suggested steps), `admin` (everything + users, payer rules, audit log).
After 5 wrong passwords an account is locked for 15 minutes; an admin can unlock it under **Admin > Users**.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest        # about 660 tests, a few minutes; no network, no real AI calls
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

## AI explanations (M6, optional)

- **Off by default.** Nothing is sent anywhere until an admin switches it on under **Admin > AI**, and an API key is configured:
  put `ANTHROPIC_API_KEY=...` in a `.env` file in the project folder (it is git-ignored), or sign in with `ant auth login`.
  The model is `claude-opus-5-5`; set `DENIAL_AI_MODEL` to change it. (The `anthropic` package is pinned below 1.0 because 1.x
  needs Python 3.10+.)
- **The AI only writes words.** It receives a minimised, de-identified copy of the rule-based results and explains them. It does not
  classify, choose causes, rank, or change a step, and nothing it writes feeds back into any result. Its text is stored in its own
  table, shown in a box labelled *AI-generated*, and flagged as out of date when the analysis or worklist is re-run.
- **What is sent:** for a line, its CARC/RARC and category, procedure code, payer *type*, outstanding balance and the rule engine's
  hypotheses, evidence, missing information and steps. For a summary, totals and top-N tables with payers replaced by placeholders
  (PAYER_01, ...). Each page has a "What would be sent to the model" panel showing the exact text.
- **What is never sent:** invoice, payer-claim, NPI and authorization numbers, exact dates, free-text remarks and notes, real payer
  names, your provider name. Dates are scrubbed from the text, and a final check refuses to send (and says so) if any identifier from
  the batch appears in a request.
- **Guardrails in the instructions:** use only the data given; never state a cause as established; never state payer policy, limits
  or the chance of recovery; never say to submit anything; quote numbers exactly. Any number in the AI text that is not in the data it
  was given is flagged on the page so a person verifies it. A refusal or error leaves everything else untouched.
- Identical requests are answered from the stored text (no second call); *Regenerate* forces a new one. Each generation is in the
  audit log (kind, batch, model, token counts, not the text). Use synthetic data only.

## Review and audit (M7)

- **Nothing is acted on without a person.** Steps that draft an appeal or a corrected claim cannot be marked *done* until a reviewer
  has approved them. Other steps can be marked done by an analyst directly. "Done" means a person completed the work outside
  this tool, which never sends, files or appeals anything.
- **Flow:** pending, then approved / rejected / more information needed; approved steps are marked done with a note; an approval can be
  withdrawn and a rejection reopened (always with a reason). The exact rules are in `src/denial_agent/review/workflow.py`.
- **Four eyes.** By default the person who ran an analysis cannot approve its steps, and approving needs a confirmation that the evidence was
  reviewed. An admin can turn the first rule off for a team of one (**Admin > Review**). Roles are always read from the database.
- **Decisions are permanent.** Each decision is a new record (who, role, when, why, what was out of date at the time) tied to the analysis run
  the reviewer saw. A decision made on a step whose screen is out of date, or on an older analysis, is refused rather than overwritten.
  The decision log can be downloaded.
- **Audit log.** Sign-ins, uploads, classification and analysis runs, worklists, AI generations, settings, user changes, review
  decisions and every CSV or Markdown download (file name and row count, not content) are recorded. Admins can filter by date, user and action,
  search the detail, and export. The database itself refuses to edit or delete audit entries and review decisions (SQLite triggers,
  also added to existing databases); that protects against mistakes and any code path in the app, not against someone who can edit the
  database file.

## Hardening, limits and performance (M8)

**Security and privacy.** [docs/security.md](docs/security.md) lists each control and, as importantly, what it does not cover (plain
HTTP, no MFA, an unencrypted database file, cloud-synced folders). In short: patient-like columns and identifier-shaped text are
removed or refused; 5 wrong passwords lock an account for 15 minutes; uploaded text is always shown as plain text, never as links or
images; downloads are protected against spreadsheet formulas; the audit log records failed sign-ins and every download; and
`python scripts\check_setup.py` checks the machine without changing anything.

**Limits.**

| Limit | Value | What happens past it |
|---|---|---|
| File size | 25 MB | refused with a message |
| Rows per file | 100,000 | refused, and the file is not read in full |
| `.xlsx` once unzipped | 300 MB | refused; save the sheet as CSV |
| Rows drawn in a table | 2,000 | the table says so; the CSV download has every row |
| Wait for a busy database | 15 s | then a plain "database is busy" message |

**Speed.** Measured on a developer laptop (Windows, Python 3.9, SQLite) with a synthetic file of 99,806 lines, the largest the upload
accepts. Your machine and data will differ, but the cost grows in step with the number of lines.

| Step (one-off, when you click it) | 99,806 lines |
|---|---|
| Validate the upload | 18 s |
| Load it into the database | 19 s |
| Classify | 4 s |
| Root-cause analysis | 56 s |
| Build the worklist | 31 s |

| First time a page is opened after something changed | 99,806 lines |
|---|---|
| Worklist / Review / Root cause / Analytics / Classification | about 10 s / 11 s / 5 s / 10 s / 2 s |

After that first open the page reads from a cache that is discarded the moment anything it depends on changes (a re-classification, a
new analysis or worklist, a review decision), so a cached page is never out of date. A typical file of a few thousand lines takes
seconds throughout. For files near the limit, run the one-off steps and expect to wait about three minutes in total.

**Troubleshooting.**

| You see | Why and what to do |
|---|---|
| "No user accounts exist yet" | Create the first admin: `python scripts\create_user.py --username <name> --name "<Name>" --role admin` |
| "Too many failed attempts" | Wait 15 minutes, or ask an admin to unlock you (**Admin > Users**). If every admin is locked, wait, or create another admin with `create_user.py`. |
| "The database is busy or unavailable" | Someone else is saving. Wait a moment and try again. If it persists, check nothing else has the `.db` file open. |
| "File has more than 100,000 rows" | Split the file by month or payer and upload the parts. |
| "The Excel file expands to more than 300 MB" | Save the sheet as CSV and upload that. |
| "Run classification first" / "has not been analysed yet" | The steps go in order: Classification, then Root cause, then Worklist, then Review. |
| Deadlines show "Unknown" | There is no filing or appeal limit for that payer. Add one under **Admin > Payer rules**; the app never guesses. |
| Cause lines say "Insufficient evidence" | The data needed to judge them is missing; the page lists which columns would help. |
| AI says it is unavailable | An admin must switch it on (**Admin > AI**) and a key must be set (`.env` or `ant auth login`). Nothing is sent until then. |
| A table shows only the first 2,000 rows | Use the filters, or download the CSV. |
| `check_setup.py` warns the database is in a synced folder | Move it: set `DENIAL_DB_PATH` in `.env` to a local folder, then restart. |

## Documentation

- [docs/Denial_Intelligence_User_Guide.docx](docs/Denial_Intelligence_User_Guide.docx) — illustrated Word user guide for analysts, reviewers and admins.
- [docs/security.md](docs/security.md) — what is protected, how, what is not, and a checklist before you rely on it.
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
