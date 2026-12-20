---
name: sled-precision-collector
description: UpSkill Consultancy SLED-only precision tender filtering, 6 positive keyword lanes, QA-hardened negative blocklists, $500K budget cap, 14-day turnaround gate, and Slack card rules. Use when editing fetch_tenders.py, relevance scoring, NAICS, keywords, set-aside handling, or tender tests.
---

# SLED precision collector

Surgical in-place edits only on `fetch_tenders.py`. Stdlib + `requests`, `slack_sdk`, `urllib3`. Keep `vault.db` lookups in memory. Bump `BUILD_TAG` / `EVAL_POLICY` prefix on scoring or gate changes.

## Pipeline order
1. **Federal drop** — `source_type` `sam`/`dibbs`/`sbir`/`federal`/`fed`, `sam.gov` URLs, federal agency patterns. Stream plan is SLED-only (`fed_cap=0`).
2. **Notice / RFI / Y-code drop** — RFIs, sources sought, drafts, awards, grants, closeouts, board signals, NYC PASSPort `\b\d{4,6}Y\d{3,5}\b`. OmniSmartLMS sole-brand rescue is the only exception (see targeting-rules).
3. **Deadline 14–60d** — `<14` → `deadline_too_soon`; `>60` → `deadline_too_far`. Cache with the daily window ID.
4. **Set-aside / portal-check** — hard-drop WOSB/MWBE/8(a)/HACS/ITS87/non-profit-only. Bare HigherGov `SDVOSBC`/`SBA` tags pass with `portal_verify_set_aside`.
5. **Negative gates** — security/ops, vertical COTS, OEM/E-Rate, context-paired Category 1/2, title-scoped hardware and trade, exact clinical/K-12 phrases, full-text noise.
6. **6-lane positive scope** — at least one high-signal keyword. No NAICS-only pass. `611430` needs an IT/AI/Data/Cyber/CS/LMS training keyword. `541519`/`518210` need a positive lane and zero hardware/E-Rate/OEM hits.
7. **Nationwide SLED geo** — `TARGET_STATES=ALL` via `vault.db`; `PRIORITY_STATES=NY,NJ,PA,CT,MA` is a tiebreaker. Reject foreign locations.
8. **Budget $15K–$500K** — `CEILING_FACTOR=1.0`, `HARD_MAX_CEILING=500000`. Text scrape requires `$`/`USD` plus budget context within ±80 chars, and ignores insurance/operating-budget windows. Undisclosed uses `vault.score_undisclosed_budget`.
9. **Directory + Slack** — never overwrite an explicit HigherGov email. Print `Lane`, optional `Set-Aside Check`, optional LMS sole-brand notice.

## Scoring (scope_gate)
- Title keyword + Core NAICS (`541511`/`541512`/`611420`) → 50
- Title keyword → 46
- 2+ keywords + Core NAICS → 45
- 2+ keywords → 42
- 1 keyword + Core NAICS → 40
- 1 keyword, no Core NAICS → 34

Store `lane` and matched keywords on `RelevanceScorer.last_enrichment`.

Full keyword and blocklist tables: `references/targeting-rules.md`.
