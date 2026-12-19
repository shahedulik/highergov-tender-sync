#!/usr/bin/env python3
import csv
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from vault_enricher import (
    US_ABBRS,
    US_STATE_NAMES,
    _STOPWORDS,
    alias_norms,
    format_phone,
    is_generic_inbox_local,
    normalize_agency_key,
    normalize_place_name,
    surface_name,
)


LOGGER = logging.getLogger("build_vault_db")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_POP_NAME = "PROCUREMENT_VAULT_POPULATION.csv"
_COUNTY_NAME = "PROCUREMENT_VAULT_COUNTY_LIST.csv"
_DIR_NAME = "PROCUREMENT_VAULT_Procurement_Officers_Contact_Directory.csv"
_LEAD_STATE = {
    "nashville": "TN", "louisville": "KY", "lexington": "KY", "athens": "GA",
    "augusta": "GA", "butte": "MT", "honolulu": "HI",
}
_BOROUGH_ALIASES = (
    ("manhattan", "NY", "new york", "county"),
    ("brooklyn", "NY", "kings", "county"),
    ("queens", "NY", "queens", "county"),
    ("bronx", "NY", "bronx", "county"),
    ("staten island", "NY", "richmond", "county"),
    ("nyc", "NY", "new york", "place"),
    ("new york city", "NY", "new york", "place"),
)


@dataclass
class Jurisdiction:
    state_abbr: str
    entity_type: str
    entity_subtype: str
    display_name: str
    norm_name: str
    surface: str
    county_fips: str
    pop_2025: int
    base_2020: int
    growth_5yr_pct: Optional[float]
    sumlev: int
    was_balance: bool = False
    is_ambiguous: int = 0
    is_type_ambiguous: int = 0
    is_subtype_ambiguous: int = 0
    verified_county: int = 0
    id: int = field(default=0)


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _clean_row(raw: Dict[str, str]) -> Dict[str, str]:
    return {_norm_key(k): (v or "").strip() for k, v in raw.items() if k}


def _pick(row: Dict[str, str], *keys: str) -> str:
    for key in keys:
        val = row.get(_norm_key(key), "")
        if val:
            return val.strip()
    return ""


def _to_int(value: str) -> Optional[int]:
    cleaned = (value or "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        return int(round(float(cleaned)))
    except (TypeError, ValueError):
        return None


def _growth(pop_2025: int, base_2020: int) -> Optional[float]:
    if base_2020 <= 0:
        return None
    return round(((pop_2025 - base_2020) / float(base_2020)) * 100.0, 2)


def _state_abbr(row: Dict[str, str]) -> str:
    abbr = _pick(row, "stusab", "stateabbr", "state_abbr", "usps", "state").upper()
    if len(abbr) == 2 and abbr.isalpha():
        return abbr
    # STATE on the population file is the FIPS code, not the postal abbreviation.
    fips = _pick(row, "statefips", "statefp")
    name = _pick(row, "stname", "statename").lower()
    if not name:
        name = _pick(row, "state").lower() if not _pick(row, "state").isdigit() else ""
    return US_STATE_NAMES.get(name, "")


def _fips_n(value: str, width: int) -> str:
    digits = re.sub(r"\D", "", value or "")
    if not digits:
        return ""
    return digits.zfill(width)[-width:]


def _sumlev_priority(sumlev: int) -> int:
    return {170: 4, 162: 3, 61: 2, 50: 1}.get(sumlev, 0)


def _entity_type(sumlev: int) -> str:
    if sumlev == 50:
        return "county"
    if sumlev == 61:
        return "mcd"
    if sumlev in (162, 170):
        return "place"
    return "jurisdiction"


def _entity_subtype(display_name: str, sumlev: int) -> str:
    low = surface_name(display_name)
    if low.endswith(" township") or low.startswith("township of "):
        return "township"
    if low.endswith(" town") or low.startswith("town of "):
        return "town"
    if low.endswith(" village") or low.startswith("village of "):
        return "village"
    if low.endswith(" borough") or low.startswith("borough of "):
        return "borough"
    if low.endswith(" parish"):
        return "parish"
    if low.endswith(" census area"):
        return "census area"
    if low.endswith(" planning region"):
        return "planning region"
    if low.endswith(" cdp"):
        return "cdp"
    if low.endswith(" city") or low.startswith("city of ") or " city and county" in f" {low}":
        return "city"
    if sumlev == 50:
        return "county"
    if sumlev == 170:
        return "consolidated"
    if sumlev == 61:
        return "mcd"
    return "place"


def _group_of(entity_type: str) -> str:
    return "county" if entity_type == "county" else "muni"


def _find_file(filename: str, data_dir: Optional[str] = None) -> Optional[str]:
    if data_dir:
        path = os.path.join(data_dir, filename)
        return path if os.path.isfile(path) else None
    root = os.path.dirname(os.path.abspath(__file__))
    for base in (os.path.join(root, "data"), root, os.getcwd()):
        path = os.path.join(base, filename)
        if os.path.isfile(path):
            return path
    return None


def _load_population(path: str) -> Tuple[Dict[str, Tuple[str, str, int, int, Optional[float]]], List[Jurisdiction]]:
    states: Dict[str, Tuple[str, str, int, int, Optional[float]]] = {}
    pending: List[Jurisdiction] = []
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        for raw in csv.DictReader(handle):
            row = _clean_row(raw)
            sumlev = _to_int(_pick(row, "sumlev"))
            if sumlev is None or sumlev in {71, 157, 172}:
                continue
            state_fips = _fips_n(_pick(row, "state"), 2)
            st = _state_abbr(row)
            if not st and state_fips:
                st = _FIPS_TO_ABBR.get(state_fips, "")
            if not st:
                continue
            pop = _to_int(_pick(row, "popestimate2025", "population2025", "pop2025"))
            base = _to_int(_pick(row, "estimatesbase2020", "base2020")) or 0
            if sumlev == 40:
                state_name = _pick(row, "stname", "statename", "name") or st
                states[st] = (state_name, state_fips, pop or 0, base, _growth(pop or 0, base))
                continue
            if sumlev not in {50, 61, 162, 170} or pop is None or pop <= 0:
                continue
            display = _pick(row, "name", "displayname", "placename", "countyname")
            if not display:
                continue
            low = display.strip().lower()
            if sumlev == 61 and (low.endswith(" ut") or low.endswith("not defined")):
                continue
            was_balance = "(balance)" in low
            display = re.sub(r"\s*\(balance\)\s*", " ", display, flags=re.I)
            display = re.sub(r"\s+", " ", display).strip(" ,")
            norm = normalize_place_name(display)
            if not norm:
                continue
            county = _fips_n(_pick(row, "county"), 3)
            county_fips = f"{state_fips}{county}" if state_fips and county and county != "000" else ""
            pending.append(
                Jurisdiction(
                    state_abbr=st,
                    entity_type=_entity_type(sumlev),
                    entity_subtype=_entity_subtype(display, sumlev),
                    display_name=display,
                    norm_name=norm,
                    surface=surface_name(display),
                    county_fips=county_fips if sumlev == 50 or county_fips else "",
                    was_balance=was_balance,
                    pop_2025=pop,
                    base_2020=base,
                    growth_5yr_pct=_growth(pop, base),
                    sumlev=sumlev,
                )
            )
    return states, _collapse_and_dedupe(pending)


def _collapse_and_dedupe(rows: List[Jurisdiction]) -> List[Jurisdiction]:
    has_170 = {(row.state_abbr, row.norm_name) for row in rows if row.sumlev == 170}
    filtered: List[Jurisdiction] = []
    for row in rows:
        if row.sumlev == 162 and row.was_balance and (row.state_abbr, row.norm_name) in has_170:
            continue
        filtered.append(row)
    best: Dict[Tuple[str, str, int], Jurisdiction] = {}
    for row in filtered:
        # Counties stay even when a consolidated city has the same name and population.
        group = "county" if row.entity_type == "county" else "muni"
        key = (row.state_abbr, group, row.norm_name, row.pop_2025)
        prev = best.get(key)
        if prev is None or _sumlev_priority(row.sumlev) > _sumlev_priority(prev.sumlev):
            best[key] = row
    return list(best.values())


def _mark_ambiguity(rows: List[Jurisdiction]) -> None:
    by_norm: Dict[str, Set[str]] = {}
    by_type: Dict[Tuple[str, str], Set[str]] = {}
    by_sub: Dict[Tuple[str, str], Set[str]] = {}
    for row in rows:
        by_norm.setdefault(row.norm_name, set()).add(row.state_abbr)
        by_type.setdefault((_group_of(row.entity_type), row.norm_name), set()).add(row.state_abbr)
        by_sub.setdefault((row.entity_subtype, row.norm_name), set()).add(row.state_abbr)
    for row in rows:
        row.is_ambiguous = int(
            len(by_norm.get(row.norm_name, ())) > 1
            or len(row.norm_name) < 4
            or row.norm_name in _STOPWORDS
        )
        row.is_type_ambiguous = int(
            len(by_type.get((_group_of(row.entity_type), row.norm_name), ())) > 1 or len(row.norm_name) < 4
        )
        row.is_subtype_ambiguous = int(
            len(by_sub.get((row.entity_subtype, row.norm_name), ())) > 1 or len(row.norm_name) < 4
        )


def _match_county(name: str, counties: Sequence[Jurisdiction]) -> Optional[Jurisdiction]:
    surf = surface_name(name)
    norm = normalize_place_name(name)
    for county in counties:
        if surf in {county.surface, county.norm_name} or norm == county.norm_name:
            return county
    hits = [county for county in counties if county.norm_name == norm or county.surface == surf]
    return hits[0] if len(hits) == 1 else None


def _apply_county_list(rows: List[Jurisdiction], path: Optional[str]) -> List[Tuple[str, int, str]]:
    aliases: List[Tuple[str, int, str]] = []
    if not path:
        LOGGER.warning("County list not found; SUMLEV 50 remains authoritative and verified_county stays 0.")
        return aliases
    by_state: Dict[str, List[Jurisdiction]] = {}
    for row in rows:
        if row.entity_type == "county":
            by_state.setdefault(row.state_abbr, []).append(row)
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        for raw in csv.DictReader(handle):
            row = _clean_row(raw)
            st = _state_abbr(row)
            if not st or st not in by_state:
                continue
            alias_values: List[str] = []
            names: List[str] = []
            for key, value in row.items():
                if not value or key in {"stname", "statename", "state", "stusab", "stateabbr", "statefips"}:
                    continue
                parts = [surface_name(part) for part in re.split(r"[,;|/]", value) if part.strip()]
                if "alias" in key:
                    alias_values.extend(parts)
                elif any(tok in key for tok in ("counties", "county", "name", "parish", "borough", "jurisdiction")):
                    names.extend(parts)
            if not names and alias_values:
                names = alias_values
                alias_values = []
            for name in names:
                if not name or name == st.lower():
                    continue
                matched = _match_county(name, by_state[st])
                if not matched:
                    continue
                matched.verified_county = 1
                for alias in alias_values:
                    alias_norm = normalize_place_name(alias) or surface_name(alias)
                    if alias_norm and alias_norm != matched.norm_name:
                        aliases.append((alias_norm, matched.id, st))
    return aliases


def _structural_aliases(rows: List[Jurisdiction]) -> List[Tuple[str, int, str]]:
    aliases: List[Tuple[str, int, str]] = []
    for row in rows:
        for alias in alias_norms(row.norm_name):
            if alias != row.norm_name:
                aliases.append((alias, row.id, row.state_abbr))
        for alias in alias_norms(row.surface):
            if alias not in {row.norm_name, row.surface}:
                aliases.append((alias, row.id, row.state_abbr))
    by_state_norm: Dict[Tuple[str, str], List[Jurisdiction]] = {}
    for row in rows:
        by_state_norm.setdefault((row.state_abbr, row.norm_name), []).append(row)
        for token in row.norm_name.split():
            by_state_norm.setdefault((row.state_abbr, token), []).append(row)
    for lead, state in _LEAD_STATE.items():
        cands = [
            row for row in rows
            if row.state_abbr == state and (row.norm_name == lead or row.norm_name.startswith(lead + " "))
        ]
        if not cands:
            continue
        best = max(cands, key=lambda row: (_sumlev_priority(row.sumlev), row.pop_2025))
        aliases.append((lead, best.id, state))
    for alias, state, norm, kind in _BOROUGH_ALIASES:
        cands = [
            row for row in rows
            if row.state_abbr == state and row.norm_name == norm and (
                (kind == "place" and row.entity_type == "place") or (kind == "county" and row.entity_type == "county")
            )
        ]
        if not cands:
            cands = [row for row in rows if row.state_abbr == state and row.norm_name == norm]
        if not cands:
            continue
        best = max(cands, key=lambda row: (1 if row.entity_type == kind else 0, row.pop_2025))
        aliases.append((alias, best.id, state))
    return aliases


def _infer_domain_state(domain: str, county_by_compact: Dict[str, List[Jurisdiction]]) -> str:
    host = (domain or "").lower().strip().strip(".")
    if not host:
        return ""
    labels = host.split(".")
    abbrs = {abbr.lower() for abbr in US_ABBRS}
    if labels and labels[-1] == "nyc":
        return "NY"
    if len(labels) >= 2 and labels[-1] == "us" and labels[-2] in abbrs:
        return labels[-2].upper()
    for label in labels:
        if "-" in label:
            suffix = label.rsplit("-", 1)[-1]
            if suffix in abbrs:
                return suffix.upper()
        tail = re.search(r"county([a-z]{2})$", label)
        if tail and tail.group(1) in abbrs:
            return tail.group(1).upper()
        if len(label) > 4 and label[:2] in abbrs and label[2:] in {"dot", "dmv", "doh", "dhs", "deo", "dps", "dor", "dnr"}:
            return label[:2].upper()
        compact = re.sub(r"[^a-z]", "", label)
        if compact.endswith("county") and len(compact) > 6:
            cands = county_by_compact.get(compact[:-6], [])
            if len(cands) == 1:
                return cands[0].state_abbr
            if len(cands) > 1:
                return max(cands, key=lambda row: row.pop_2025).state_abbr
    return ""


def _infer_agency_state(agency: str) -> str:
    text = agency or ""
    if re.search(r"\bwashington,?\s+d\.?c\.?\b", text, re.I):
        return "DC"
    if re.search(r"\bstate of washington\b|\bwashington state\b", text, re.I):
        return "WA"
    parts = [p.strip() for p in text.split(",") if p.strip()]
    for part in reversed(parts):
        cleaned = surface_name(part)
        if cleaned in US_STATE_NAMES and cleaned != "washington":
            return US_STATE_NAMES[cleaned]
        if cleaned.upper() in US_ABBRS and len(cleaned) == 2:
            return cleaned.upper()
    return ""


def _contact_fields(row: Dict[str, str]) -> Tuple[str, str, str, str]:
    name = _pick(row, "name", "contactname", "fullname", "officername", "buyername")
    if not name:
        name = re.sub(r"\s+", " ", f"{_pick(row, 'firstname', 'contactfirstname')} {_pick(row, 'lastname', 'contactlastname')}").strip()
    email = _pick(row, "email", "emailaddress", "contactemail", "primarycontactemail")
    if not email:
        for key, value in row.items():
            if value and "email" in key:
                email = value
                break
    phone = _pick(row, "phone", "phonenumber", "telephone", "contactphone")
    if not phone:
        for key, value in row.items():
            if value and ("phone" in key or key.endswith("tel")):
                phone = value
                break
    agency = _pick(row, "agency", "agencyname", "organization", "organizationname", "department", "entity", "office")
    if not agency:
        for key, value in row.items():
            if value and any(tok in key for tok in ("agency", "organization", "department", "entity")):
                agency = value
                break
    return name, email, phone, agency


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE states (
            state_abbr TEXT PRIMARY KEY,
            state_name TEXT NOT NULL,
            state_fips TEXT NOT NULL DEFAULT '',
            pop_2025 INTEGER NOT NULL,
            base_2020 INTEGER NOT NULL,
            growth_5yr_pct REAL
        );
        CREATE TABLE jurisdictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            state_abbr TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_subtype TEXT NOT NULL,
            display_name TEXT NOT NULL,
            norm_name TEXT NOT NULL,
            county_fips TEXT NOT NULL DEFAULT '',
            pop_2025 INTEGER NOT NULL,
            base_2020 INTEGER NOT NULL,
            growth_5yr_pct REAL,
            is_ambiguous INTEGER NOT NULL DEFAULT 0,
            is_type_ambiguous INTEGER NOT NULL DEFAULT 0,
            is_subtype_ambiguous INTEGER NOT NULL DEFAULT 0,
            verified_county INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_jur_state_norm ON jurisdictions(state_abbr, norm_name);
        CREATE INDEX idx_jur_norm ON jurisdictions(norm_name);
        CREATE TABLE jurisdiction_aliases (
            alias_norm TEXT NOT NULL,
            jurisdiction_id INTEGER NOT NULL,
            state_abbr TEXT NOT NULL,
            PRIMARY KEY (alias_norm, jurisdiction_id)
        );
        CREATE INDEX idx_alias_norm ON jurisdiction_aliases(alias_norm);
        CREATE TABLE directory_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            email_norm TEXT NOT NULL DEFAULT '',
            email_valid INTEGER NOT NULL DEFAULT 0,
            email_domain TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            agency_raw TEXT NOT NULL DEFAULT '',
            agency_norm TEXT NOT NULL DEFAULT '',
            is_generic_inbox INTEGER NOT NULL DEFAULT 0,
            state_abbr TEXT NOT NULL DEFAULT '',
            UNIQUE(email_norm, phone, agency_norm, name)
        );
        CREATE INDEX idx_directory_agency ON directory_contacts(agency_norm);
        CREATE INDEX idx_directory_domain ON directory_contacts(email_domain);
        """
    )


def build_vault_db(db_path: str = "vault.db", data_dir: Optional[str] = None) -> str:
    pop_path = _find_file(_POP_NAME, data_dir)
    county_path = _find_file(_COUNTY_NAME, data_dir)
    dir_path = _find_file(_DIR_NAME, data_dir)
    missing = [name for name, path in ((_POP_NAME, pop_path), (_DIR_NAME, dir_path)) if not path]
    if missing:
        raise FileNotFoundError("Missing required file(s): " + ", ".join(missing))

    states, jurisdictions = _load_population(pop_path or "")
    _mark_ambiguity(jurisdictions)
    root = data_dir or os.path.dirname(os.path.abspath(__file__))
    db_abs = db_path if os.path.isabs(db_path) else os.path.join(root if data_dir else os.path.dirname(os.path.abspath(__file__)), db_path)
    if data_dir and not os.path.isabs(db_path):
        db_abs = os.path.abspath(db_path)
    os.makedirs(os.path.dirname(db_abs) or ".", exist_ok=True)
    tmp_path = db_abs + ".tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    conn = sqlite3.connect(tmp_path)
    try:
        _create_schema(conn)
        conn.executemany(
            "INSERT INTO states (state_abbr, state_name, state_fips, pop_2025, base_2020, growth_5yr_pct) VALUES (?, ?, ?, ?, ?, ?)",
            [(st, info[0], info[1], info[2], info[3], info[4]) for st, info in sorted(states.items())],
        )
        conn.executemany(
            """
            INSERT INTO jurisdictions (
                state_abbr, entity_type, entity_subtype, display_name, norm_name, county_fips,
                pop_2025, base_2020, growth_5yr_pct, is_ambiguous, is_type_ambiguous,
                is_subtype_ambiguous, verified_county
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    row.state_abbr, row.entity_type, row.entity_subtype, row.display_name, row.norm_name,
                    row.county_fips, row.pop_2025, row.base_2020, row.growth_5yr_pct, row.is_ambiguous,
                    row.is_type_ambiguous, row.is_subtype_ambiguous, 0,
                )
                for row in jurisdictions
            ],
        )
        ids = [item[0] for item in conn.execute("SELECT id FROM jurisdictions ORDER BY id")]
        for row, jur_id in zip(jurisdictions, ids):
            row.id = int(jur_id)
        extra_aliases = _apply_county_list(jurisdictions, county_path)
        conn.executemany(
            "UPDATE jurisdictions SET verified_county = ? WHERE id = ?",
            [(row.verified_county, row.id) for row in jurisdictions if row.verified_county],
        )
        alias_rows = _structural_aliases(jurisdictions) + [
            (alias, jur_id, st) for alias, jur_id, st in extra_aliases if jur_id
        ]
        # County-list aliases are collected before ids only if _apply runs after ids. It does.
        dedup_alias: Set[Tuple[str, int]] = set()
        clean_aliases = []
        for alias, jur_id, st in alias_rows:
            if not alias or not jur_id or (alias, jur_id) in dedup_alias:
                continue
            dedup_alias.add((alias, jur_id))
            clean_aliases.append((alias, jur_id, st))
        conn.executemany(
            "INSERT OR IGNORE INTO jurisdiction_aliases (alias_norm, jurisdiction_id, state_abbr) VALUES (?, ?, ?)",
            clean_aliases,
        )
        county_by_compact: Dict[str, List[Jurisdiction]] = {}
        for row in jurisdictions:
            if row.entity_type == "county":
                county_by_compact.setdefault(re.sub(r"[^a-z]", "", row.norm_name), []).append(row)
        with open(dir_path or "", "r", encoding="utf-8-sig", newline="") as handle:
            for raw in csv.DictReader(handle):
                name, email_raw, phone_raw, agency_raw = _contact_fields(_clean_row(raw))
                email_raw = re.sub(r"\s+", " ", email_raw).strip()
                if email_raw and " " not in email_raw and _EMAIL_RE.fullmatch(email_raw):
                    email = email_norm = email_raw.lower()
                    email_valid = 1
                    domain = email_norm.split("@", 1)[1]
                else:
                    email = email_norm = domain = ""
                    email_valid = 0
                phone = format_phone(phone_raw)
                agency_norm = normalize_agency_key(agency_raw)
                if not agency_norm and not email_norm and not phone and not name:
                    continue
                state_abbr = ""
                if domain:
                    state_abbr = _infer_domain_state(domain, county_by_compact)
                if not state_abbr:
                    state_abbr = _infer_agency_state(agency_raw)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO directory_contacts (
                        name, email, email_norm, email_valid, email_domain, phone,
                        agency_raw, agency_norm, is_generic_inbox, state_abbr
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, email, email_norm, email_valid, domain, phone, agency_raw, agency_norm,
                        is_generic_inbox_local(email_norm), state_abbr,
                    ),
                )
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
        conn.isolation_level = None
        conn.execute("VACUUM")
    except Exception:
        conn.close()
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    else:
        conn.close()
    os.replace(tmp_path, db_abs)
    with sqlite3.connect(db_abs) as verify:
        state_count = verify.execute("SELECT COUNT(*) FROM states").fetchone()[0]
        county_count = verify.execute("SELECT COUNT(*) FROM jurisdictions WHERE entity_type = 'county'").fetchone()[0]
        jur_count = verify.execute("SELECT COUNT(*) FROM jurisdictions").fetchone()[0]
        contact_count = verify.execute("SELECT COUNT(*) FROM directory_contacts").fetchone()[0]
    LOGGER.info(
        "vault.db built: states=%s counties=%s jurisdictions=%s directory_contacts=%s",
        state_count, county_count, jur_count, contact_count,
    )
    return db_abs


_FIPS_TO_ABBR = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY", "72": "PR",
}


def main() -> None:
    build_vault_db()


if __name__ == "__main__":
    main()
