# highergov-tender-sync (`v18.0-sled-precision`)

SLED-only (50 states + DC) collector for UpSkill Consultancy Inc. It scores custom software, web/WCAG, data/API, applied AI, IT training, and OmniSmartLMS tenders, then posts Slack cards.

## Core files
- `fetch_tenders.py` — HigherGov collector, scoring, Slack
- `vault_enricher.py` — in-memory nationwide geo / pop / contact lookups
- `build_vault_db.py` — compiles `vault.db` from `data/` CSVs
- `seen_ids.db` — dedup plus `discovered_contacts`
- `.github/workflows/sync.yml` — daily sync (`requests`, `slack_sdk`, `urllib3` only)

## Invariants
- Surgical in-place diffs only on `fetch_tenders.py` (never rewrite the whole file).
- Stdlib + `requests`, `slack_sdk`, `urllib3` only. Zero extra HigherGov API calls.
- 100% SLED. Drop Federal, RFIs/Sources Sought, and subcontracting/teaming.
- Budget `$15,000–$500,000` (`CEILING_FACTOR=1.0`, `HARD_MAX_CEILING=500000`). Deadline `14–60` days.
- Never overwrite an explicit HigherGov contact email. Never auto-drop bare HigherGov `SDVOSBC`/`SBA` tags; flag them for portal check.
- Bump `EVAL_POLICY` prefix whenever scoring or filter gates change.

## Skills
- Tender filters, NAICS, positive lanes, negative blocklists, budget/deadline, Slack: `.cursor/skills/sled-precision-collector/SKILL.md`
- `vault.db`, Census population, counties, cities, officer directory: `.cursor/skills/vault-db-ops/SKILL.md`

## Verify
```
python3 -m unittest discover -s tests -v
python3 -m py_compile fetch_tenders.py vault_enricher.py build_vault_db.py cleanup.py
```
