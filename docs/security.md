# Security and privacy

What this app protects, how, and where its protection stops. Written for whoever installs it and for a security reviewer.
Everything stated as a control below has a test in `tests/` (mostly `tests/test_hardening.py`, `tests/test_review.py`,
`tests/test_ai.py`).

**The data rule.** The app is built for synthetic or de-identified data only. The schema has no patient fields; patient-like
columns are dropped on upload and reported. The controls below are a safety net behind that rule, not a licence to upload
real patient information. Nothing here is a HIPAA compliance claim.

## What each control does

### Data minimisation
- Only whitelisted schema columns are stored (`ingestion/schema.py`). Unknown and patient-like columns are dropped and listed in
  the upload report. Diagnosis codes are excluded by policy.
- Free-text cells and typed comments are screened for identifier-shaped text (SSN, phone, email, "Mrs. Name", and labels such as
  MRN / DOB / member ID followed by a value). In an uploaded cell a hit is replaced with `[REDACTED - possible patient identifier]`
  before anything is stored; a review comment with a hit is refused (comments are permanent and exportable). This is a heuristic: it misses things, and it is not de-identification.

### Sign-in and roles
- Passwords are bcrypt-hashed, at least 10 characters. Accounts are created by an admin or by `scripts/create_user.py`; there is no
  self-registration.
- **Lock-out:** 5 wrong passwords in a row lock that account for 15 minutes (it unlocks itself; an admin can unlock early, and a
  password reset also unlocks). The counter is in the database, so a new browser tab does not reset it. Every failure and every
  lock-out is in the audit log. Unknown usernames are not tracked.
- **Roles come from the database on every run**, never from the cookie or the page. A deactivated account is refused on its next click.
  Permissions are checked on each page, and review decisions are checked again inside the service that records them (approving a
  step re-reads the approver's role from the database).
- The login cookie is signed with `AUTH_COOKIE_KEY` (or a random key stored once in `data/.cookie_key`, readable by its owner only
  where the OS supports that) and expires after one day.

### Uploads
- `.csv` and `.xlsx` only; at most 25 MB and 100,000 rows. The row limit is enforced while reading, so an oversized file is refused
  without being read in full. An `.xlsx` is also refused if it is not a real zip or if it would expand beyond 300 MB (a zip bomb
  passes a size limit on the compressed file).
- Nothing is saved until a person confirms the file holds no patient information.

### Output
- Every dynamic value placed in HTML is escaped (`theme.esc`), and its whitespace collapsed so a value cannot end an HTML block.
- Uploaded text shown in Markdown is escaped (`ui_common.md_escape`), so a payer name such as `![x](https://attacker/p.png)` is shown
  as text and never makes a browser fetch an address. AI-written text and rule warnings go through `md_safe`, which neutralises
  links, images and HTML but keeps emphasis. A bare web address is still shown as text and may render as a clickable link; nothing is
  fetched.
- CSV downloads neutralise cells that start with `=`, `+`, `-`, `@`, tab or carriage return (spreadsheet formula injection).
- An unexpected error shows its type only; the traceback (with file paths) stays in the server log (`showErrorDetails = "type"`).

### Audit and review
- Audit entries and review decisions cannot be edited or deleted through the database connection the app uses (SQLite triggers,
  applied to new and existing databases). Sign-ins, failed sign-ins, lock-outs, uploads, runs, setting and user changes, AI
  generations, review decisions and every download (file name and row count, never content) are recorded.
- Nothing is appealed, resubmitted or sent by this tool. Steps that draft an appeal or a corrected claim need a reviewer's approval
  before they can be marked done, and the person who ran the analysis cannot approve it unless an admin turns that off.

### The optional AI layer
- Off until an admin turns it on, and it needs an API key. It writes explanations of rule-based results; it decides nothing.
- A request is built from an allow-list of fields. Invoice, claim, NPI and authorization numbers, exact dates, free text, real payer
  names and the provider name are never included; payers become `PAYER_01`, `PAYER_02`, and dates become `[date]`. A final check
  blocks the request if any identifier from the batch appears in it. Each page shows exactly what would be sent.
- Anything in the AI text that is a number not found in the data it was given is flagged for a person to verify.
- When enabled, requests go to Anthropic's API. Read Anthropic's data-handling terms for your organisation before enabling it.

## What this does not protect against

| Limit | What it means | What to do |
|---|---|---|
| Plain HTTP | Streamlit serves HTTP, so passwords and data cross the network unencrypted unless something else adds TLS. | Run it on `localhost`, or behind a reverse proxy that terminates TLS, on a network you trust. |
| No single sign-on or MFA | Sign-in is username and password only. | Put it behind your organisation's access layer if you need either. |
| Database file is not encrypted | Anyone who can read `data/*.db` can read everything in it, including password hashes. Anyone who can *edit* the file can also remove the audit protections (they are triggers inside it). | Keep the file on an encrypted disk with restricted permissions. Back it up like any sensitive file. |
| **Cloud-synced folders** | If the project or `data/` is inside OneDrive, Dropbox or similar, the database and the cookie signing key are copied to that cloud. `python scripts/check_setup.py` warns about this. | Set `DENIAL_DB_PATH` (and `AUTH_COOKIE_KEY`) so they live outside synced folders. |
| Existing sessions after a password reset | A reset does not sign out someone already signed in; their cookie stays valid until it expires or the account is deactivated. | To end every session at once, change `AUTH_COOKIE_KEY` and restart. |
| Lock-out can be used against an account | Anyone who knows a username can lock it for 15 minutes by guessing wrong passwords. That is the price of stopping guessing. | An admin can unlock under **Admin > Users**; keep usernames out of public view. |
| Identifier screening is a heuristic | It will miss some identifiers and will occasionally refuse harmless text. | The upload confirmation and the "synthetic data only" rule remain the primary control. |
| One process, one SQLite file | Fine for a small team. Many people writing at once will queue (a writer waits up to 15 seconds). | Use a server database before scaling beyond a small team. |
| Dependencies are not scanned | The tested versions are in `requirements-tested.txt`; vulnerabilities in them are not checked by this repository. | Run `pip-audit` (or your organisation's scanner) against that file, and re-run the tests after any upgrade. |

## Before you rely on it: checklist

1. `python scripts/check_setup.py` shows no FAIL, and you have read its warnings.
2. The database and `.env` are outside any cloud-synced folder; `.env` and `data/` are not committed (they are git-ignored).
3. Served over HTTPS (reverse proxy) or only on `localhost`.
4. Every person has their own account (no shared logins), so the audit log says who did what.
5. If the AI layer is on: its API key is in `.env` or `ant auth login`, not in the code, and the data-handling terms have been read.
6. You have looked at **Admin > Audit log** at least once to see what is recorded.

## Reporting a problem

Treat anything that exposes patient information, bypasses the review step, or lets text from an uploaded file act as markup or code as a
security bug. Do not put real patient information in an issue or a test.
