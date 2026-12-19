#!/usr/bin/env python3
import csv
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple


LOGGER = logging.getLogger("build_vault_db")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

_STATE_NAME_TO_ABBR = {
    "alabama": "AL",
    "alaska": "AK",
    "arizona": "AZ",
    "arkansas": "AR",
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "district of columbia": "DC",
    "florida": "FL",
    "georgia": "GA",
    "hawaii": "HI",
    "idaho": "ID",
    "illinois": "IL",
    "indiana": "IN",
    "iowa": "IA",
    "kansas": "KS",
    "kentucky": "KY",
    "louisiana": "LA",
    "maine": "ME",
    "maryland": "MD",
    "massachusetts": "MA",
    "michigan": "MI",
    "minnesota": "MN",
    "mississippi": "MS",
    "missouri": "MO",
    "montana": "MT",
    "nebraska": "NE",
    "nevada": "NV",
    "new hampshire": "NH",
    "new jersey": "NJ",
    "new mexico": "NM",
    "new york": "NY",
    "north carolina": "NC",
    "north dakota": "ND",
    "ohio": "OH",
    "oklahoma": "OK",
    "oregon": "OR",
    "pennsylvania": "PA",
    "rhode island": "RI",
    "south carolina": "SC",
    "south dakota": "SD",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "vermont": "VT",
    "virginia": "VA",
    "washington": "WA",
    "west virginia": "WV",
    "wisconsin": "WI",
    "wyoming": "WY",
    "puerto rico": "PR",
}

_TRAILING_DESIGNATORS = (
    "consolidated government",
    "unified government",
    "planning region",
    "census area",
    "municipality",
    "township",
    "village",
    "borough",
    "county",
    "parish",
    "city",
    "town",
    "cdp",
)
_TRAILING_DESIGNATOR_RE = re.compile(
    r"(?:\s*(?:,|-)?\s*(?:"
    + "|".join(re.escape(token) for token in sorted(_TRAILING_DESIGNATORS, key=len, reverse=True))
    + r")\s*)+$",
    re.I,
)
_COUNTY_BASE_RE = re.compile(r"\b(?:county|parish|borough|census area|planning region)\b", re.I)
_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")

_COMMON_AMBIGUOUS_WORDS = {
    "union",
    "enterprise",
    "progress",
    "agency",
    "service",
    "center",
    "central",
    "office",
    "health",
    "water",
    "power",
    "grant",
    "state",
    "city",
    "county",
    "north",
    "south",
    "east",
    "west",
    "new",
    "york",
    "jersey",
    "penn",
    "spring",
    "liberty",
    "justice",
    "federal",
    "national",
    "public",
    "metro",
    "green",
    "park",
    "lake",
    "river",
    "mount",
    "port",
    "beach",
    "island",
    "valley",
    "hills",
    "field",
    "view",
    "point",
    "creek",
    "ridge",
    "wood",
    "bridge",
    "haven",
    "ford",
    "town",
    "village",
    "square",
    "rock",
    "stone",
    "oak",
    "pine",
    "bay",
    "falls",
    "springs",
    "heights",
    "harbor",
    "grove",
    "forest",
    "plains",
}
_GENERIC_PREFIXES = {
    "purchasing",
    "procurement",
    "bids",
    "bid",
    "gbids",
    "rfp",
    "proposals",
    "contracts",
    "solicitations",
    "vendor",
    "clerk",
    "finance",
    "info",
    "admin",
}
_DEPARTMENT_HINTS = {
    "department",
    "dept",
    "division",
    "bureau",
    "office",
    "authority",
    "commission",
}


@dataclass
class JurisdictionRow:
    state_abbr: str
    entity_type: str
    entity_subtype: str
    display_name: str
    norm_name: str
    pop_2025: int
    base_2020: int
    growth_5yr_pct: Optional[float]
    sumlev: int
    is_ambiguous: int = 0


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _normalize_row(raw: Dict[str, str]) -> Dict[str, str]:
    return {_norm_key(k): (v or "").strip() for k, v in raw.items() if k is not None}


def _pick(row: Dict[str, str], *keys: str) -> str:
    for key in keys:
        val = row.get(_norm_key(key), "")
        if val:
            return val.strip()
    return ""


def _to_int(value: str) -> Optional[int]:
    if not value:
        return None
    cleaned = value.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        return int(round(float(cleaned)))
    except (TypeError, ValueError):
        return None


def _growth_pct(pop_2025: int, base_2020: int) -> Optional[float]:
    if base_2020 <= 0:
        return None
    return round(((pop_2025 - base_2020) / float(base_2020)) * 100.0, 2)


def _state_abbr(row: Dict[str, str]) -> str:
    abbr = _pick(row, "stusab", "stateabbr", "state_abbr", "usps", "statecode").upper()
    if len(abbr) == 2 and abbr.isalpha():
        return abbr
    state_name = _pick(row, "stname", "statename", "state").lower()
    return _STATE_NAME_TO_ABBR.get(state_name, "")


def _normalize_spaces(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def normalize_name(name: str) -> str:
    cleaned = _normalize_spaces(name).lower()
    cleaned = re.sub(r"\(balance\)\s*$", "", cleaned, flags=re.I).strip(" ,-/")
    for _ in range(4):
        collapsed = _TRAILING_DESIGNATOR_RE.sub("", cleaned).strip(" ,-/")
        if collapsed == cleaned:
            break
        cleaned = collapsed
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    return _normalize_spaces(cleaned)


def normalize_agency_key(value: str) -> str:
    lowered = _normalize_spaces(value).lower()
    lowered = re.sub(r"\([^)]*\)", " ", lowered)
    lowered = _normalize_spaces(lowered)
    strips = (
        "city of",
        "town of",
        "village of",
        "borough of",
        "township of",
        "county of",
        "state of",
        "department of",
    )
    changed = True
    while changed and lowered:
        changed = False
        for phrase in strips:
            if lowered.startswith(phrase + " "):
                lowered = lowered[len(phrase) + 1 :].strip()
                changed = True
            if lowered.endswith(" " + phrase):
                lowered = lowered[: -(len(phrase) + 1)].strip()
                changed = True
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    return _normalize_spaces(lowered)


def _sumlev_priority(sumlev: int) -> int:
    if sumlev in (162, 170):
        return 3
    if sumlev == 61:
        return 2
    if sumlev == 50:
        return 1
    return 0


def _entity_type(sumlev: int) -> str:
    if sumlev == 50:
        return "county"
    if sumlev == 61:
        return "mcd"
    if sumlev in (162, 170):
        return "place"
    return "jurisdiction"


def _entity_subtype(display_name: str, sumlev: int) -> str:
    low = _normalize_spaces(display_name).lower()
    if "township" in low:
        return "township"
    if low.startswith("town of ") or low.endswith(" town"):
        return "town"
    if low.startswith("village of ") or low.endswith(" village"):
        return "village"
    if low.startswith("borough of ") or low.endswith(" borough"):
        return "borough"
    if low.endswith(" county") or "county of " in low:
        return "county"
    if low.endswith(" parish"):
        return "parish"
    if low.endswith(" census area"):
        return "census area"
    if low.endswith(" planning region"):
        return "planning region"
    if low.endswith(" municipality"):
        return "municipality"
    if low.endswith(" cdp"):
        return "cdp"
    if low.endswith(" city") or low.startswith("city of "):
        return "city"
    if sumlev == 50:
        return "county"
    if sumlev == 61:
        return "mcd"
    if sumlev in (162, 170):
        return "place"
    return "jurisdiction"


def _county_base(name: str) -> str:
    base = _COUNTY_BASE_RE.sub(" ", name or "")
    base = re.sub(r"[^a-z0-9]+", " ", base.lower())
    return _normalize_spaces(base)


def _extract_alias_fields(row: Dict[str, str]) -> Iterable[str]:
    for key, value in row.items():
        if not value:
            continue
        if key in {"stname", "statename", "state", "stusab", "stateabbr", "stateabbrcode", "statecode"}:
            continue
        if not any(token in key for token in ("county", "name", "alias", "jurisdiction")):
            continue
        for part in re.split(r"[;|/]", value):
            candidate = _normalize_spaces(part)
            if not candidate:
                continue
            if re.fullmatch(r"\d+", candidate):
                continue
            yield candidate


def _match_county_alias(
    alias_norm: str,
    alias_raw: str,
    county_rows: List[JurisdictionRow],
) -> Optional[JurisdictionRow]:
    alias_base = _county_base(alias_raw) or alias_norm
    matches: List[JurisdictionRow] = []
    for row in county_rows:
        row_base = _county_base(row.display_name) or row.norm_name
        if alias_norm == row.norm_name:
            return row
        if alias_base and row_base and alias_base == row_base:
            matches.append(row)
            continue
        if alias_base and row_base and (alias_base in row_base or row_base in alias_base):
            matches.append(row)
    uniq = list({id(m): m for m in matches}.values())
    return uniq[0] if len(uniq) == 1 else None


def _normalize_phone(value: str) -> str:
    raw = _normalize_spaces(value)
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return raw


def _normalize_email(value: str) -> Tuple[str, str, int, str]:
    candidate = _normalize_spaces(value).lower()
    if not candidate:
        return "", "", 0, ""
    if " " in candidate:
        return "", "", 0, ""
    if _EMAIL_RE.fullmatch(candidate):
        domain = candidate.split("@", 1)[1]
        return candidate, candidate, 1, domain
    return "", "", 0, ""


def _is_generic_inbox(name: str, email_norm: str, agency_raw: str) -> int:
    local = email_norm.split("@", 1)[0] if email_norm else ""
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", local.lower()) if tok]
    if local:
        for prefix in _GENERIC_PREFIXES:
            if local.startswith(prefix) or prefix in tokens:
                return 1
    context = f"{name} {agency_raw}".lower()
    for prefix in _GENERIC_PREFIXES:
        if re.search(rf"\b{re.escape(prefix)}\b", context):
            return 1
    for marker in _DEPARTMENT_HINTS:
        if marker in context:
            return 1
    return 0


def _load_population(pop_path: str) -> Tuple[Dict[str, Tuple[str, int, int, Optional[float]]], List[JurisdictionRow]]:
    states: Dict[str, Tuple[str, int, int, Optional[float]]] = {}
    dedup: Dict[Tuple[str, str, int], JurisdictionRow] = {}

    with open(pop_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            row = _normalize_row(raw)
            sumlev = _to_int(_pick(row, "sumlev"))
            if sumlev is None:
                continue

            st = _state_abbr(row)
            if not st:
                continue

            pop_2025 = _to_int(_pick(row, "popestimate2025", "population2025", "pop2025"))
            base_2020 = _to_int(_pick(row, "estimatesbase2020", "base2020")) or 0

            if sumlev == 40:
                state_name = _pick(row, "stname", "statename", "name") or st
                states[st] = (
                    state_name,
                    pop_2025 or 0,
                    base_2020,
                    _growth_pct(pop_2025 or 0, base_2020),
                )
                continue

            if sumlev not in {50, 61, 162, 170}:
                continue
            if sumlev in {71, 157, 172}:
                continue
            if pop_2025 is None or pop_2025 <= 0:
                continue

            display_name = _pick(row, "name", "displayname", "placename", "countyname", "entityname")
            if not display_name:
                continue
            low_display = display_name.strip().lower()
            if sumlev == 61 and (low_display.endswith(" ut") or low_display.endswith("not defined")):
                continue

            norm_name = normalize_name(display_name)
            if not norm_name:
                continue

            candidate = JurisdictionRow(
                state_abbr=st,
                entity_type=_entity_type(sumlev),
                entity_subtype=_entity_subtype(display_name, sumlev),
                display_name=_normalize_spaces(display_name),
                norm_name=norm_name,
                pop_2025=pop_2025,
                base_2020=base_2020,
                growth_5yr_pct=_growth_pct(pop_2025, base_2020),
                sumlev=sumlev,
            )
            key = (st, norm_name, pop_2025)
            existing = dedup.get(key)
            if existing is None or _sumlev_priority(candidate.sumlev) > _sumlev_priority(existing.sumlev):
                dedup[key] = candidate

    return states, list(dedup.values())


def _add_county_aliases(jurisdictions: List[JurisdictionRow], county_path: str) -> None:
    if not os.path.isfile(county_path):
        LOGGER.warning("County list not found at %s; skipping alias cross-add.", county_path)
        return

    county_by_state: Dict[str, List[JurisdictionRow]] = {}
    existing_state_norm: Set[Tuple[str, str]] = set()
    for row in jurisdictions:
        existing_state_norm.add((row.state_abbr, row.norm_name))
        if row.entity_type == "county":
            county_by_state.setdefault(row.state_abbr, []).append(row)

    additions: List[JurisdictionRow] = []
    with open(county_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            row = _normalize_row(raw)
            st = _state_abbr(row)
            if not st or st not in county_by_state:
                continue
            for alias_name in _extract_alias_fields(row):
                alias_norm = normalize_name(alias_name)
                if not alias_norm:
                    continue
                if (st, alias_norm) in existing_state_norm:
                    continue
                matched = _match_county_alias(alias_norm, alias_name, county_by_state[st])
                if not matched:
                    continue
                additions.append(
                    JurisdictionRow(
                        state_abbr=st,
                        entity_type="county",
                        entity_subtype="county",
                        display_name=_normalize_spaces(alias_name),
                        norm_name=alias_norm,
                        pop_2025=matched.pop_2025,
                        base_2020=matched.base_2020,
                        growth_5yr_pct=matched.growth_5yr_pct,
                        sumlev=50,
                    )
                )
                existing_state_norm.add((st, alias_norm))

    jurisdictions.extend(additions)
    if additions:
        LOGGER.info("County alias cross-add complete: +%s verified alias row(s).", len(additions))


def _mark_ambiguity(jurisdictions: List[JurisdictionRow]) -> None:
    states_by_norm: Dict[str, Set[str]] = {}
    for row in jurisdictions:
        states_by_norm.setdefault(row.norm_name, set()).add(row.state_abbr)

    for row in jurisdictions:
        is_multi_state = len(states_by_norm.get(row.norm_name, set())) > 1
        row.is_ambiguous = 1 if (is_multi_state or len(row.norm_name) < 4 or row.norm_name in _COMMON_AMBIGUOUS_WORDS) else 0


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE states (
            state_abbr TEXT PRIMARY KEY,
            state_name TEXT NOT NULL,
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
            pop_2025 INTEGER NOT NULL,
            base_2020 INTEGER NOT NULL,
            growth_5yr_pct REAL,
            is_ambiguous INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_jur_state_norm ON jurisdictions(state_abbr, norm_name);
        CREATE INDEX idx_jur_norm ON jurisdictions(norm_name);
        CREATE INDEX idx_jur_pop ON jurisdictions(pop_2025 DESC);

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
            UNIQUE(email_norm, phone, agency_norm)
        );
        CREATE INDEX idx_directory_agency_norm ON directory_contacts(agency_norm);
        CREATE INDEX idx_directory_domain ON directory_contacts(email_domain);
        """
    )


def _insert_states(conn: sqlite3.Connection, states: Dict[str, Tuple[str, int, int, Optional[float]]]) -> None:
    conn.executemany(
        """
        INSERT INTO states (state_abbr, state_name, pop_2025, base_2020, growth_5yr_pct)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (st, info[0], int(info[1]), int(info[2]), info[3])
            for st, info in sorted(states.items())
        ],
    )


def _insert_jurisdictions(conn: sqlite3.Connection, jurisdictions: List[JurisdictionRow]) -> None:
    conn.executemany(
        """
        INSERT INTO jurisdictions (
            state_abbr, entity_type, entity_subtype, display_name, norm_name,
            pop_2025, base_2020, growth_5yr_pct, is_ambiguous
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                row.state_abbr,
                row.entity_type,
                row.entity_subtype,
                row.display_name,
                row.norm_name,
                int(row.pop_2025),
                int(row.base_2020),
                row.growth_5yr_pct,
                int(row.is_ambiguous),
            )
            for row in jurisdictions
        ],
    )


def _extract_directory_fields(row: Dict[str, str]) -> Tuple[str, str, str, str]:
    first_name = _pick(row, "firstname", "contactfirstname")
    last_name = _pick(row, "lastname", "contactlastname")
    combined_name = _normalize_spaces(f"{first_name} {last_name}")
    name = _pick(
        row,
        "name",
        "contactname",
        "fullname",
        "officername",
        "buyername",
        "primarycontact",
    )
    if not name:
        name = combined_name

    email = _pick(
        row,
        "email",
        "emailaddress",
        "contactemail",
        "primarycontactemail",
        "workemail",
    )
    if not email:
        for key, value in row.items():
            if value and "email" in key:
                email = value
                break

    phone = _pick(
        row,
        "phone",
        "phonenumber",
        "telephone",
        "contactphone",
        "primarycontactphone",
    )
    if not phone:
        for key, value in row.items():
            if value and ("phone" in key or "tel" in key):
                phone = value
                break

    agency = _pick(
        row,
        "agency",
        "agencyname",
        "organization",
        "organizationname",
        "department",
        "entity",
        "office",
        "jurisdiction",
    )
    if not agency:
        for key, value in row.items():
            if value and any(tok in key for tok in ("agency", "organization", "department", "entity")):
                agency = value
                break

    return _normalize_spaces(name), _normalize_spaces(email), _normalize_spaces(phone), _normalize_spaces(agency)


def _insert_directory_contacts(conn: sqlite3.Connection, directory_csv: str) -> None:
    with open(directory_csv, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            row = _normalize_row(raw)
            name, email_raw, phone_raw, agency_raw = _extract_directory_fields(row)
            email, email_norm, email_valid, email_domain = _normalize_email(email_raw)
            phone = _normalize_phone(phone_raw)
            agency_norm = normalize_agency_key(agency_raw)
            if not agency_norm and not email_norm and not phone:
                continue
            generic = _is_generic_inbox(name, email_norm, agency_raw)
            conn.execute(
                """
                INSERT OR IGNORE INTO directory_contacts (
                    name, email, email_norm, email_valid, email_domain,
                    phone, agency_raw, agency_norm, is_generic_inbox
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    email,
                    email_norm,
                    email_valid,
                    email_domain,
                    phone,
                    agency_raw,
                    agency_norm,
                    generic,
                ),
            )


def build_vault_db(db_path: str = "vault.db") -> None:
    root_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(root_dir, "data")
    pop_csv = os.path.join(data_dir, "PROCUREMENT_VAULT_POPULATION.csv")
    county_csv = os.path.join(data_dir, "PROCUREMENT_VAULT_COUNTY_LIST.csv")
    directory_csv = os.path.join(data_dir, "PROCUREMENT_VAULT_Procurement_Officers_Contact_Directory.csv")

    missing = [path for path in (pop_csv, directory_csv) if not os.path.isfile(path)]
    if missing:
        raise FileNotFoundError("Missing required file(s): " + ", ".join(missing))

    db_abs = db_path if os.path.isabs(db_path) else os.path.join(root_dir, db_path)
    tmp_path = db_abs + ".tmp"
    os.makedirs(os.path.dirname(db_abs), exist_ok=True)
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    states, jurisdictions = _load_population(pop_csv)
    _add_county_aliases(jurisdictions, county_csv)
    _mark_ambiguity(jurisdictions)

    conn = sqlite3.connect(tmp_path)
    try:
        _create_schema(conn)
        _insert_states(conn, states)
        _insert_jurisdictions(conn, jurisdictions)
        _insert_directory_contacts(conn, directory_csv)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    os.replace(tmp_path, db_abs)

    with sqlite3.connect(db_abs) as verify_conn:
        state_count = verify_conn.execute("SELECT COUNT(*) FROM states").fetchone()[0]
        jur_count = verify_conn.execute("SELECT COUNT(*) FROM jurisdictions").fetchone()[0]
        dir_count = verify_conn.execute("SELECT COUNT(*) FROM directory_contacts").fetchone()[0]
    LOGGER.info("vault.db built: states=%s jurisdictions=%s directory_contacts=%s", state_count, jur_count, dir_count)


def main() -> None:
    try:
        build_vault_db()
    except Exception as exc:
        LOGGER.error("Failed to build vault.db: %s", exc)
        raise


if __name__ == "__main__":
    main()
