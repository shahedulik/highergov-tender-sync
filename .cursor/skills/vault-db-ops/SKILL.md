---
name: vault-db-ops
description: Nationwide 50-state + DC Procurement Vault database (vault.db) schema, Census SUMLEV hygiene, subtype ambiguity resolution, population-tier scoring, and procurement officers contact directory rules. Use when editing build_vault_db.py, vault_enricher.py, vault.db, or data/ CSVs.
---

# Vault DB ops

`build_vault_db.py` writes `vault.db.tmp`, runs ANALYZE + VACUUM, then `os.replace`s to `vault.db`. `vault_enricher.py` loads once into memory (tuple cursors). Missing DB is fail-open with one warning. Zero extra HigherGov API calls.

## Tables
- `states` — `state_abbr` PK, name, FIPS, `pop_2025`, `base_2020`, `growth_5yr_pct` (51 rows: 50 + DC)
- `jurisdictions` — county / place / mcd, `norm_name`, `county_fips`, 3-tier ambiguity, `verified_county`
- `jurisdiction_aliases` — st/saint, mt/mount, ft/fort, consolidated leads, NYC boroughs
- `directory_contacts` — UNIQUE(`email_norm`, `phone`, `agency_norm`, `name`); malformed emails stored with `email_valid=0`

## Census hygiene
Include SUMLEV `40, 50, 61, 162, 170`. Exclude `71, 157, 172` and MCD names ending ` UT` / `not defined`. Growth uses `ESTIMATESBASE2020`, never `POPESTIMATE2020`. Collapse SUMLEV 162 `(balance)` when a 170 exists for the same `(state, norm)`. Keep distinct pops (Hempstead town vs village). Counties stay even when a consolidated city shares name and pop.

## Ambiguity
`is_ambiguous` / `is_type_ambiguous` / `is_subtype_ambiguous` when the key appears in more than one state or `len < 4`. Bare `Washington Water District` / `Union Public Schools` must not resolve. Check full `<X> city` before stripping `city`.

## Contacts
Email regex `^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$`. Space emails keep name/phone/agency with empty email. Never overwrite an explicit HigherGov `Contact:` email; vault lines are supplemental.

## Runtime
`TARGET_STATES="ALL"` (50 + DC + PR,VI,GU,AS,MP). `PRIORITY_STATES="NY,NJ,PA,CT,MA"` is a +3 geo tiebreaker, cap 25. Undisclosed SLED budget: state 12, mid 13, major 11, small 9, micro 5; +2 if growth ≥ 5, cap 15.
