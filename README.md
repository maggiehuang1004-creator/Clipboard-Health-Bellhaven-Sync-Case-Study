# bellhaven-sync

Keeps CRM ownership links (which parent company a facility belongs to) in line with
what the operator's own website says it runs today.

Every day it scrapes the Bellhaven Senior Living website, compares each community
with the CRM, and puts the differences into a review queue. A person approves or
rejects each proposed change, with the evidence in front of them. Only an approval
writes to the CRM.

```
website ──scrape──▶ 35 communities ─┐
                                    ├─▶ match + classify ─▶ proposals ─▶ review app ─▶ CRM API
CRM API ──read────▶ accounts,       ┘        (pure logic)    (SQLite)    approve/reject   (writes)
                    contacts
```

Python 3.12+, standard library only. Nothing to install.

## Quick start

```bash
cp .env.example .env          # then put your CRM token in .env
python -m bellhaven_sync run       # scrape, match, fill the review queue (never writes to the CRM)
python -m bellhaven_sync serve     # review app at http://127.0.0.1:8000
python -m unittest discover -s tests -t .
```

`python -m bellhaven_sync run --dry-run` prints what would be proposed without
touching the queue. `python -m bellhaven_sync status` shows the queue and last run.

## How matching works

The CRM and the website write the same facts differently, so everything is compared
in a normalised form: `1250 NW Franklin Street` equals `1250 Northwest Franklin St`,
and `Health Care Center` equals `Healthcare Centre`. The CRM's own search does not
do this (`street=3313 Wilmington Pike` misses `3313 Wilmington Pk`), so the pipeline
reads all accounts and matches locally.

Each website community is compared with every facility account and lands in one of
four tiers:

| Tier | Rule | Used for |
|---|---|---|
| same site | Same normalised street and same city/state | Decisive on its own. A building is a facility, whatever it is called this year. |
| same name | Same town and same name, street not comparable (PO box) or different, and at least one of: phone matches, the website's administrator is a contact, the account is already under Bellhaven | Matches accounts whose billing address is a PO box |
| gray | Same town and a similar name, but a different street and nothing else agrees | Never linked automatically. Shown to the reviewer as a low-confidence alternative |
| look-alike | Similar name in a different town or state | Listed as "ruled out", never linked |

Name similarity ignores the brand ("Bellhaven"), the town and generic words
("Senior", "Care", "Center"). Otherwise every "Bellhaven of X" looks like every
other, and "Maplewood Senior Care Center" looks like "Bellhaven of Maplewood".

Phone, administrator and care type are evidence only. They are shown on every
proposal but the pipeline never proposes changing them.

### When several accounts are the same facility

Old owners leave records behind, so one address can have two or three accounts.
The pipeline picks the record to keep, in this order: already under Bellhaven,
Active, has billing history, has the website's administrator as a contact, phone
matches, most contacts, name already matches, has no parent (nothing to detach
from another operator), then account id. The proposal says which rule decided it.

Everything else at that address is either preserved for billing (see the SOP) or
marked `duplicate_of_account` = the kept record and set Inactive.

## What each classification does

| Finding | Proposal | CRM change on approval |
|---|---|---|
| Confident match | none | none |
| Match, wrong or missing parent | Re-parent | `parent_id` (and `name` if it also differs) |
| Match, outdated or differently spelled name | Rename | `name` |
| Match, parent must change, but the billing SOP blocks it | CHOW: new account | create an account under Bellhaven, then set `chow_current_account` on the old one |
| No CRM account | Create account | create an account under Bellhaven from the website data |
| Similar account in the same town | Possible match (tool suggests reject) | alternative to "Create account"; approving one closes the other |
| Extra record for the same facility | Duplicate | `duplicate_of_account`, `status` = Inactive |
| Under Bellhaven but no longer on the website, another operator has an account at that address | CHOW: link, or Duplicate if there is no open AR | `chow_current_account` on the Bellhaven record |
| Under Bellhaven but no longer on the website, new operator unknown | Not on website | `status` = Needs Review, parent unchanged |
| Zip differs while street and city agree | Address fix | `billing_zip` |

Every change except the CHOW pointer also appends a one-line dated note to the
account saying what changed and why, so the reason is visible inside the CRM.

## The billing SOP

> If an account has revenue history AND outstanding AR greater than zero, its
> parent must not change. Leave it exactly as it is, create a new account under
> the correct parent, and set `chow_current_account` on the old account.

It is enforced in two places:

1. **The matcher** never drafts a parent change for such an account. It drafts the
   create-and-link proposal instead. If the facility already has an account under
   the right parent, it links to that account and creates nothing.
2. **The applier** re-reads the account immediately before writing and refuses to
   change the parent of, or deactivate, an account with revenue history and open
   AR, whatever the proposal says. A test forges such a proposal to prove it.

The old account receives only the pointer: no rename, no status change, no note.
Revenue without AR, or AR without revenue, is not blocked; those accounts are
re-parented directly.

## The review app

`python -m bellhaven_sync serve` starts it on `127.0.0.1:8000`.

- **Review queue**: one card per proposed change, showing the exact API call and
  field-by-field before/after, the website listing next to the CRM account, a
  signal-by-signal comparison, the SOP check, and any look-alikes that were ruled
  out. Approve writes that one change; Reject records the decision.
- **Locations**: every website community and the CRM account that represents it,
  including the confident matches that need nothing.
- **Decisions**: everything approved, rejected or superseded, with the full audit
  trail and API calls for each.
- **Runs**: every pipeline run and what it did to the queue.

Before a write, the account is re-read and compared with what the reviewer saw.
If the CRM changed in between (for example AR appeared on an account about to be
re-parented), nothing is written and the reviewer is told to re-run the pipeline.
After a write, the account is read back and checked.

The app listens on localhost only, every POST carries a per-process token, and
requests for any other host name are refused, so another page open in the same
browser cannot trigger a write.

## Re-runs are safe

Each proposal has a fingerprint: a hash of the change it proposes (what kind,
which account, which field values), not of when it was proposed. The ledger in
`data/state.db` stores one row per fingerprint. On every run:

- a fingerprint never seen before becomes a new pending proposal;
- a pending one has its evidence refreshed and stays pending;
- an **approved or rejected one is left alone and is not proposed again**;
- a pending one the pipeline no longer produces is marked superseded (the world
  changed, for example someone fixed the account by hand).

Approved changes also stop being produced at the source, because the CRM now
agrees with the website. Creates check for an existing account at the address
before posting, so a retried approval cannot create a second record.

## Schedule

`schedule/crontab.example` is the configuration I would use: one cron entry on the
host that serves the review app, 06:15 daily, with `flock` to prevent overlap and a
non-zero exit code on failure so cron mails the on-call address.
`schedule/windows-task.cmd` registers the same schedule on Windows.

The pipeline and the review app share one SQLite file, so they run on one host.
`.github/workflows/tests.yml` runs the unit tests on every push.

## Safety checks

A run stops, records the failure and leaves the queue untouched when:

- the scraper finds no communities, or fewer than 80% of the previous good run
  (a site outage or redesign must not look like a wave of closures);
- the directory says N communities are listed and fewer can be found;
- any community page linked from the site fails to load or cannot be parsed;
- the CRM is unreachable or the Bellhaven parent account cannot be found.

The scraper follows every internal link from the home page rather than only the
paginated directory. One community (Bellhaven Meadows of Findlay) is linked from
the home page and is not in the directory at all.

## Tests

72 tests, all standard library (`unittest`), about three seconds:

- `tests/test_normalize.py`: address, name, zip and care-type normalisation
- `tests/test_scraper.py`: parsing, pagination, off-directory pages, failure modes
- `tests/test_matcher.py`: one test per matching rule, each on a tiny hand-built CRM
- `tests/test_pipeline.py`: re-run safety, the write path and the SOP guard,
  against an in-memory CRM that applies the sandbox API's validation rules
- `tests/test_webapp.py`: the review app over real HTTP

## Layout

```
bellhaven_sync/
  scraper.py     crawl the site, parse community pages
  crm.py         CRM API client
  normalize.py   address / name / phone normalisation (pure functions)
  matcher.py     matching tiers, classification, proposal drafting (pure logic)
  store.py       SQLite ledger: runs, proposals, decisions, audit trail
  pipeline.py    one run: scrape -> read -> match -> reconcile with the ledger
  applier.py     the only module that writes to the CRM
  webapp.py      local review app
schedule/        cron entry and Windows scheduled task
tests/
```

## Known limits

- The website is treated as the source of truth for what Bellhaven operates. When
  an account disappears from it, the pipeline cannot tell "sold" from "closed"
  unless another operator's account exists at the same address.
- When duplicate records are indistinguishable (no revenue, no contacts, no
  matching phone), the kept record is chosen by a tie-break. Any of them would be
  a valid survivor.
- Contacts on a record marked duplicate are not moved to the surviving record.
  The proposal lists them so the reviewer can re-home them.
- The parser is written for this site's HTML. If the layout changes it fails
  loudly rather than guessing.
- One host, one SQLite file. Running the scheduled job and the review app on
  separate machines would need the ledger in a shared database.
