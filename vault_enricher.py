import ast
import json
import logging
import os
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


LOGGER = logging.getLogger(__name__)

_EMAIL_SEARCH_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_EMAIL_FULL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_CA_POSTAL_RE = re.compile(r"\b[A-Za-z]\d[A-Za-z][ -]?\d[A-Za-z]\d\b")
_ZIP_RE = re.compile(r"\b\d{5}(?:-\d{4})?\b")

_CONSUMER_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "outlook.com",
    "hotmail.com", "live.com", "icloud.com", "me.com", "aol.com", "msn.com",
    "protonmail.com", "proton.me", "comcast.net", "verizon.net", "att.net",
}
_GENERIC_ROLE_PREFIXES = (
    "purchasing", "procurement", "bids", "rfp", "proposals", "contracts",
    "vendor", "clerk", "finance", "info", "admin",
)
_ACRONYM_STOP = {
    "of", "the", "and", "for", "de", "da", "a", "department", "dept",
    "city", "town", "county", "state", "office", "agency",
}
_MEANINGFUL_STOP = _ACRONYM_STOP | {
    "township", "village", "borough", "parish", "government", "municipal",
    "municipality", "public", "services", "service",
}
_TOKEN_SWAPS = {
    "st": "saint", "saint": "st", "ste": "sainte", "sainte": "ste",
    "mt": "mount", "mount": "mt", "ft": "fort", "fort": "ft",
}
_OUTER_DESIGNATORS = (
    "metropolitan government", "consolidated government", "unified government",
    "city and borough", "city and county", "planning region", "census area", "municipality",
    "borough", "county", "parish",
)
_INNER_DESIGNATORS = ("township", "village", "city", "town", "cdp")
_CIVIC_FOLLOW = (
    "planning region", "census area", "township", "municipality", "village",
    "borough", "county", "parish", "city", "town",
)
_STOPWORDS = {
    "union", "enterprise", "progress", "agency", "service", "center", "central",
    "office", "health", "water", "power", "grant", "state", "city", "county",
    "north", "south", "east", "west", "new", "york", "jersey", "penn", "spring",
    "liberty", "justice", "federal", "national", "public", "metro", "green",
    "park", "lake", "river", "mount", "port", "beach", "island", "valley",
    "hills", "field", "view", "point", "creek", "ridge", "wood", "bridge",
    "haven", "ford", "town", "village", "square", "rock", "stone", "oak",
    "pine", "bay", "falls", "springs", "heights", "harbor", "grove", "forest",
    "plains",
}
_BARE_SKIP = {"city", "town", "county", "state", "village", "township", "borough", "parish"}
_FORCE_ALIASES = {
    "nashville", "louisville", "lexington", "athens", "augusta", "butte", "honolulu",
    "manhattan", "brooklyn", "queens", "bronx", "staten island", "nyc", "new york city",
}

US_STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "puerto rico": "PR", "guam": "GU",
    "american samoa": "AS", "virgin islands": "VI", "northern mariana islands": "MP",
}
US_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO",
    "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR", "VI",
    "GU", "AS", "MP",
}
_TERRITORY_NAMES = {
    "PR": "Puerto Rico", "VI": "Virgin Islands", "GU": "Guam",
    "AS": "American Samoa", "MP": "Northern Mariana Islands",
}
_FOREIGN_LAST = {
    "canada", "mexico", "united kingdom", "uk", "u.k.", "england", "scotland",
    "wales", "france", "germany", "india", "china", "japan", "australia",
    "brazil", "spain", "italy", "philippines", "south korea", "korea",
    "ireland", "netherlands", "sweden", "norway", "denmark", "finland",
    "switzerland", "austria", "belgium", "portugal", "poland", "greece",
    "turkey", "israel", "egypt", "nigeria", "kenya", "south africa",
    "new zealand", "singapore", "taiwan", "thailand", "vietnam", "indonesia",
    "pakistan", "bangladesh", "argentina", "chile", "colombia", "peru",
}
_SUFFIX_RE = re.compile(
    r"\b([a-z0-9]+(?:\s+[a-z0-9]+){0,5})\s+"
    r"(planning region|census area|township|municipality|village|borough|county|parish|city|town)\b"
)
_PREFIX_RE = re.compile(
    r"\b(city|town|township|village|borough|county|parish)\s+of\s+"
    r"([a-z0-9]+(?:\s+[a-z0-9]+){0,5})\b"
)


def _spaces(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def surface_name(value: str) -> str:
    text = (value or "").lower().replace("&", " and ")
    text = re.sub(r"\([^)]*balance[^)]*\)", " ", text)
    text = text.replace(".", " ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return _spaces(text)


def _strip_one(text: str, designators: Sequence[str]) -> str:
    for token in sorted(designators, key=len, reverse=True):
        suffix = " " + token
        if text.endswith(suffix):
            nxt = text[: -len(suffix)].strip()
            if nxt:
                return nxt
    return text


def normalize_place_name(value: str) -> str:
    text = surface_name(value)
    if not text:
        return ""
    outer = _strip_one(text, _OUTER_DESIGNATORS)
    if outer != text:
        return outer
    return _strip_one(text, _INNER_DESIGNATORS)


def alias_norms(norm: str) -> List[str]:
    parts = (norm or "").split()
    found = {norm} if norm else set()
    if not parts:
        return []
    for idx, tok in enumerate(parts):
        swap = _TOKEN_SWAPS.get(tok)
        if not swap:
            continue
        alt = parts[:]
        alt[idx] = swap
        found.add(" ".join(alt))
    return [item for item in found if item]


def normalize_agency_key(value: str) -> str:
    text = _spaces(value).lower()
    if not text:
        return ""
    text = re.sub(r"\([^)]*\)", " ", text)
    text = _spaces(text)
    strips = (
        "city of", "town of", "village of", "borough of", "township of",
        "county of", "state of", "department of",
    )
    changed = True
    while changed and text:
        changed = False
        for phrase in strips:
            if text.startswith(phrase + " "):
                text = text[len(phrase) + 1:].strip()
                changed = True
            if text.endswith(" " + phrase):
                text = text[: -(len(phrase) + 1)].strip()
                changed = True
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return _spaces(text)


def is_generic_inbox_local(email_norm: str) -> int:
    local = (email_norm or "").split("@", 1)[0].lower()
    if not local:
        return 0
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", local) if tok]
    for prefix in _GENERIC_ROLE_PREFIXES:
        if local == prefix or prefix in tokens or local.startswith(prefix):
            return 1
    return 0


def _digits(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def format_phone(value: str) -> str:
    text = _spaces(value)
    digits = _digits(text)
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return text


class VaultEnricher:
    def __init__(
        self,
        db_path: str,
        target_states: Optional[Sequence[str]] = None,
        priority_states: Optional[Sequence[str]] = None,
    ):
        raw_targets = [s.strip().upper() for s in (target_states or ["ALL"]) if str(s).strip()]
        self.target_states = raw_targets or ["ALL"]
        self.nationwide_mode = (not self.target_states) or ("ALL" in self.target_states)
        self.target_state_set = set() if self.nationwide_mode else set(self.target_states)
        self.priority_states = [s.strip().upper() for s in (priority_states or []) if str(s).strip()]
        self.priority_state_set = set(self.priority_states)
        self.db_path = db_path
        self.loaded = False
        self.enabled = False
        self.states_meta: Dict[str, Dict[str, Any]] = {}
        self.by_state_norm: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.by_surface: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.surface_all: Dict[str, List[Dict[str, Any]]] = {}
        self.unambiguous_by_subtype: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.unambiguous_by_group: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.unambiguous_any: Dict[str, Dict[str, Any]] = {}
        self.forced_alias: Dict[str, Dict[str, Any]] = {}
        self._blocked_aliases: Set[str] = set()
        self.by_agency: Dict[str, List[Dict[str, Any]]] = {}
        self.by_domain: Dict[str, List[Dict[str, Any]]] = {}
        self.by_acronym: Dict[str, List[Dict[str, Any]]] = {}
        self._contact_keys: Set[Tuple[str, str, str, str]] = set()
        self._contacts: List[Dict[str, Any]] = []
        self._token_sets: List[Tuple[Dict[str, Any], Set[str]]] = []
        self.county_by_compact: Dict[str, List[Dict[str, Any]]] = {}
        self._load()

    def _load(self) -> None:
        if not self.db_path or not os.path.isfile(self.db_path):
            LOGGER.warning("Vault DB unavailable at '%s'; enrichment disabled (fail-open).", self.db_path)
            return
        try:
            conn = sqlite3.connect(self.db_path)
            try:
                state_rows = conn.execute(
                    "SELECT state_abbr, state_name, state_fips, pop_2025, base_2020, growth_5yr_pct FROM states"
                ).fetchall()
                jur_rows = conn.execute(
                    """
                    SELECT id, state_abbr, entity_type, entity_subtype, display_name, norm_name,
                           county_fips, pop_2025, base_2020, growth_5yr_pct, is_ambiguous,
                           is_type_ambiguous, is_subtype_ambiguous, verified_county
                    FROM jurisdictions
                    """
                ).fetchall()
                alias_rows = conn.execute(
                    "SELECT alias_norm, jurisdiction_id, state_abbr FROM jurisdiction_aliases"
                ).fetchall()
                contact_rows = conn.execute(
                    """
                    SELECT name, email, email_norm, email_valid, email_domain, phone,
                           agency_raw, agency_norm, is_generic_inbox, state_abbr
                    FROM directory_contacts
                    """
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            LOGGER.warning("Vault DB read failed (%s); enrichment disabled (fail-open).", exc)
            return

        by_id: Dict[int, Dict[str, Any]] = {}
        for abbr, name, fips, pop, base, growth in state_rows:
            self.states_meta[str(abbr)] = {
                "state_abbr": abbr,
                "state_name": name,
                "display_name": name,
                "state_fips": fips or "",
                "pop_2025": int(pop or 0),
                "base_2020": int(base or 0),
                "growth_5yr_pct": growth,
                "entity_type": "state",
                "entity_subtype": "state",
                "norm_name": surface_name(str(name or "")),
                "is_ambiguous": 0,
            }
        subtype_bucket: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        group_bucket: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        any_bucket: Dict[str, List[Dict[str, Any]]] = {}
        for row in jur_rows:
            jur = {
                "id": int(row[0]),
                "state_abbr": row[1],
                "entity_type": row[2],
                "entity_subtype": row[3],
                "display_name": row[4],
                "norm_name": row[5],
                "county_fips": row[6] or "",
                "pop_2025": int(row[7] or 0),
                "base_2020": int(row[8] or 0),
                "growth_5yr_pct": row[9],
                "is_ambiguous": int(row[10] or 0),
                "is_type_ambiguous": int(row[11] or 0),
                "is_subtype_ambiguous": int(row[12] or 0),
                "verified_county": int(row[13] or 0),
                "surface": surface_name(row[4] or ""),
            }
            by_id[jur["id"]] = jur
            self._index_jurisdiction(jur, subtype_bucket, group_bucket, any_bucket)
        for (subtype, norm), rows in subtype_bucket.items():
            uniq = _dedupe(rows)
            if len(uniq) == 1 and int(uniq[0]["is_subtype_ambiguous"]) == 0:
                self.unambiguous_by_subtype[(subtype, norm)] = uniq[0]
        for (group, norm), rows in group_bucket.items():
            uniq = _dedupe(rows)
            if len(uniq) == 1 and int(uniq[0]["is_type_ambiguous"]) == 0:
                self.unambiguous_by_group[(group, norm)] = uniq[0]
        for norm, rows in any_bucket.items():
            uniq = _dedupe(rows)
            if len(uniq) == 1 and int(uniq[0]["is_ambiguous"]) == 0 and len(norm.replace(" ", "")) >= 5:
                self.unambiguous_any[norm] = uniq[0]
        for alias_norm, jur_id, _state in alias_rows:
            jur = by_id.get(int(jur_id))
            if not jur or not alias_norm:
                continue
            self._add_name_keys(alias_norm, jur, subtype_bucket=None, group_bucket=None, any_bucket=None, alias_only=True)
            if alias_norm in _FORCE_ALIASES and alias_norm not in self._blocked_aliases:
                current = self.forced_alias.get(alias_norm)
                if current is None:
                    self.forced_alias[alias_norm] = jur
                elif current.get("id") != jur.get("id"):
                    self.forced_alias.pop(alias_norm, None)
                    self._blocked_aliases.add(alias_norm)
        for row in contact_rows:
            self._index_contact(
                {
                    "name": row[0] or "",
                    "email": row[1] or "",
                    "email_norm": row[2] or "",
                    "email_valid": int(row[3] or 0),
                    "email_domain": row[4] or "",
                    "phone": row[5] or "",
                    "agency_raw": row[6] or "",
                    "agency_norm": row[7] or "",
                    "is_generic_inbox": int(row[8] or 0),
                    "state_abbr": row[9] or "",
                    "curated": 1,
                }
            )
        self.loaded = True
        self.enabled = True
        LOGGER.info(
            "Vault loaded: states=%s jurisdictions=%s aliases=%s contacts=%s",
            len(self.states_meta), len(by_id), len(self.forced_alias), len(self._contacts),
        )

    def _index_jurisdiction(
        self,
        jur: Dict[str, Any],
        subtype_bucket: Dict[Tuple[str, str], List[Dict[str, Any]]],
        group_bucket: Dict[Tuple[str, str], List[Dict[str, Any]]],
        any_bucket: Dict[str, List[Dict[str, Any]]],
    ) -> None:
        group = "county" if jur["entity_type"] == "county" else "muni"
        keys = set(alias_norms(jur["norm_name"]))
        keys.add(jur["norm_name"])
        for key in keys:
            if not key:
                continue
            self.by_state_norm.setdefault((jur["state_abbr"], key), []).append(jur)
            subtype_bucket.setdefault((jur["entity_subtype"], key), []).append(jur)
            group_bucket.setdefault((group, key), []).append(jur)
            any_bucket.setdefault(key, []).append(jur)
        surface = jur.get("surface") or ""
        for key in set(alias_norms(surface)) | ({surface} if surface else set()):
            self.by_surface.setdefault((jur["state_abbr"], key), []).append(jur)
            self.surface_all.setdefault(key, []).append(jur)
        if jur["entity_type"] == "county":
            compact = re.sub(r"[^a-z]", "", jur["norm_name"])
            if compact:
                self.county_by_compact.setdefault(compact, []).append(jur)

    def _add_name_keys(
        self,
        alias_norm: str,
        jur: Dict[str, Any],
        subtype_bucket: Any,
        group_bucket: Any,
        any_bucket: Any,
        alias_only: bool,
    ) -> None:
        self.by_state_norm.setdefault((jur["state_abbr"], alias_norm), []).append(jur)
        if alias_only and int(jur["is_ambiguous"]) == 0 and len(alias_norm.replace(" ", "")) >= 5:
            existing = self.unambiguous_any.get(alias_norm)
            if existing is None:
                self.unambiguous_any[alias_norm] = jur
            elif existing.get("id") != jur.get("id"):
                self.unambiguous_any.pop(alias_norm, None)

    def is_state_in_target(self, state_abbr: Optional[str]) -> bool:
        st = (state_abbr or "").upper()
        if not st:
            return False
        if self.nationwide_mode:
            return st in US_ABBRS
        return st in self.target_state_set

    def is_foreign_location(self, loc: str) -> bool:
        if not loc:
            return False
        if _CA_POSTAL_RE.search(loc):
            return True
        if re.search(r"\bcanada\b", loc, re.I):
            return True
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        if not parts:
            return False
        last = surface_name(_ZIP_RE.sub(" ", parts[-1]))
        if last in _FOREIGN_LAST:
            return True
        if last in US_STATE_NAMES or last.upper() in US_ABBRS:
            return False
        return False

    def detect_state_from_location(self, loc: str) -> Optional[str]:
        if not loc or self.is_foreign_location(loc):
            return None
        if re.search(r"\bwashington,?\s+d\.?c\.?\b", loc, re.I):
            return "DC"
        solo = surface_name(loc)
        if solo == "washington":
            return None
        if solo in {"dc", "d c", "district of columbia"}:
            return "DC"
        if solo in US_STATE_NAMES:
            return US_STATE_NAMES[solo]
        if solo.upper() in US_ABBRS and len(solo) == 2:
            return solo.upper()
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        for part in reversed(parts):
            token = self._state_token(part)
            if token:
                return token
        if re.search(r"\bstate of washington\b|\bwashington state\b", loc, re.I):
            return "WA"
        scrub = re.sub(r"\bwashington\b", " ", loc, flags=re.I)
        for name, abbr in sorted(US_STATE_NAMES.items(), key=lambda kv: len(kv[0]), reverse=True):
            if name == "washington":
                continue
            match = re.search(rf"\b{re.escape(name)}\b", scrub, re.I)
            if not match:
                continue
            tail = scrub[match.end():]
            if re.match(r"\s+(?:city|town|township|village|borough|county|parish)\b", tail, re.I):
                continue
            return abbr
        tail_abbr = re.search(r"(?:,|\s)([A-Za-z]{2})\b(?:\s+\d{5}(?:-\d{4})?)?\s*$", loc)
        if tail_abbr and tail_abbr.group(1).upper() in US_ABBRS:
            return tail_abbr.group(1).upper()
        return None

    @staticmethod
    def _state_token(part: str) -> Optional[str]:
        cleaned = surface_name(_ZIP_RE.sub(" ", part))
        if cleaned in {"dc", "d c", "district of columbia"}:
            return "DC"
        if cleaned in US_STATE_NAMES:
            return US_STATE_NAMES[cleaned]
        if cleaned.upper() in US_ABBRS and len(cleaned) == 2:
            return cleaned.upper()
        return None

    def infer_state_from_domain(self, domain: str) -> Optional[str]:
        host = (domain or "").lower().strip().strip(".")
        if not host or host in _CONSUMER_EMAIL_DOMAINS:
            return None
        labels = host.split(".")
        if labels and labels[-1] == "nyc":
            return "NY"
        if len(labels) >= 2 and labels[-1] == "us" and labels[-2] in {a.lower() for a in US_ABBRS}:
            return labels[-2].upper()
        abbrs = {a.lower() for a in US_ABBRS}
        for label in labels:
            if "-" in label:
                suffix = label.rsplit("-", 1)[-1]
                if suffix in abbrs:
                    return suffix.upper()
            state_tail = re.search(r"county([a-z]{2})$", label)
            if state_tail and state_tail.group(1) in abbrs:
                return state_tail.group(1).upper()
            if len(label) > 4 and label[:2] in abbrs and label[2:] in {"dot", "dmv", "doh", "dhs", "deo", "dps", "dor", "dnr"}:
                return label[:2].upper()
            compact = re.sub(r"[^a-z]", "", label)
            if compact.endswith("county") and len(compact) > 6:
                base = compact[:-6]
                cands = [c for c in self.county_by_compact.get(base, []) if self.is_state_in_target(c["state_abbr"])]
                if len(cands) == 1:
                    return cands[0]["state_abbr"]
                if len(cands) > 1:
                    return max(cands, key=lambda c: int(c.get("pop_2025") or 0))["state_abbr"]
        return None

    def infer_state_from_context(self, agency: str, title: str, contact_str: str = "") -> Optional[str]:
        blob = " ".join(part for part in (contact_str or "", agency or "", title or "") if part)
        for email in _EMAIL_SEARCH_RE.findall(blob):
            state = self.infer_state_from_domain(email.split("@", 1)[1])
            if state and self.is_state_in_target(state):
                return state
        agency_key = normalize_agency_key(agency or "")
        if agency_key:
            for contact in self.by_agency.get(agency_key, []):
                state = (contact.get("state_abbr") or "").upper()
                if state and self.is_state_in_target(state):
                    return state
        for text in (agency or "", title or ""):
            state = self.detect_state_from_location(text)
            if state and self.is_state_in_target(state):
                return state
        return None

    def resolve_jurisdiction(
        self,
        loc: str,
        agency: str,
        title: str,
        contact_str: str = "",
        detected_state: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.loaded:
            return None
        st = (detected_state or "").upper() or None
        if st and not self.is_state_in_target(st):
            st = None
        if not st:
            st = self.detect_state_from_location(loc or "")
        if st and not self.is_state_in_target(st):
            st = None
        if not st:
            st = self.infer_state_from_context(agency or "", title or "", contact_str or "")
        for text in (loc or "", agency or "", title or ""):
            jur = self._explicit(text, st)
            if jur:
                return dict(jur)
        if st:
            for text in (loc or "", agency or ""):
                jur = self._state_ngrams(text, st)
                if jur:
                    return dict(jur)
        for text in (loc or "", agency or ""):
            jur = self._national_ngrams(text, st)
            if jur:
                return dict(jur)
        if st and st in self.states_meta:
            return dict(self.states_meta[st])
        if st and st in _TERRITORY_NAMES:
            return {
                "state_abbr": st,
                "state_name": _TERRITORY_NAMES[st],
                "display_name": _TERRITORY_NAMES[st],
                "entity_type": "state",
                "entity_subtype": "state",
                "pop_2025": 0,
                "base_2020": 0,
                "growth_5yr_pct": None,
                "norm_name": surface_name(_TERRITORY_NAMES[st]),
            }
        return None

    def _explicit(self, text: str, st: Optional[str]) -> Optional[Dict[str, Any]]:
        norm_text = surface_name(text)
        if not norm_text:
            return None
        hits: List[Tuple[int, str, str, str]] = []
        for match in _SUFFIX_RE.finditer(norm_text):
            head, kind = match.group(1), match.group(2)
            hits.append((len(head.split()) + len(kind.split()), head, kind, f"{head} {kind}"))
        for match in _PREFIX_RE.finditer(norm_text):
            kind, head = match.group(1), match.group(2)
            hits.append((len(head.split()) + 2, head, kind, f"{kind} of {head}"))
        hits.sort(key=lambda item: item[0], reverse=True)
        seen: Set[Tuple[str, str]] = set()
        for _score, head, kind, full in hits:
            key = (head, kind)
            if key in seen:
                continue
            seen.add(key)
            jur = self._match_civic(head, kind, full, st)
            if jur:
                return jur
        return None

    def _match_civic(self, head: str, kind: str, full: str, st: Optional[str]) -> Optional[Dict[str, Any]]:
        for phrase in (full, f"{head} {kind}", head):
            jur = self._match_surface(surface_name(phrase), st, kind)
            if jur:
                return jur
        raw_head = surface_name(head)
        jur = self._match_named(raw_head, st, kind)
        if jur:
            return jur
        reduced = normalize_place_name(head)
        if reduced and reduced != raw_head:
            return self._match_named(reduced, st, kind)
        return None

    def _match_surface(self, phrase: str, st: Optional[str], kind: str) -> Optional[Dict[str, Any]]:
        if not phrase:
            return None
        variants = alias_norms(phrase)
        if st:
            cands: List[Dict[str, Any]] = []
            for variant in variants:
                cands.extend(self.by_surface.get((st, variant), []))
            cands = [c for c in _dedupe(cands) if _subtype_ok(c, kind)]
            return self._best(cands) if cands else None
        cands = []
        for variant in variants:
            cands.extend(self.surface_all.get(variant, []))
        cands = [c for c in _dedupe(cands) if _subtype_ok(c, kind) and self.is_state_in_target(c["state_abbr"])]
        if len(cands) == 1:
            return cands[0]
        return None

    def _match_named(self, phrase: str, st: Optional[str], kind: str) -> Optional[Dict[str, Any]]:
        if not phrase:
            return None
        variants = alias_norms(phrase)
        if st:
            cands: List[Dict[str, Any]] = []
            for variant in variants:
                cands.extend(self.by_state_norm.get((st, variant), []))
            cands = [c for c in _dedupe(cands) if _subtype_ok(c, kind)]
            return self._best(cands) if cands else None
        for variant in variants:
            jur = self.unambiguous_by_subtype.get((kind, variant))
            if jur and self.is_state_in_target(jur["state_abbr"]):
                return jur
        group = "county" if kind in {"county", "parish", "census area", "planning region"} else "muni"
        for variant in variants:
            jur = self.unambiguous_by_group.get((group, variant))
            if jur and _subtype_ok(jur, kind) and self.is_state_in_target(jur["state_abbr"]):
                return jur
        return None

    def _state_ngrams(self, text: str, st: str) -> Optional[Dict[str, Any]]:
        for phrase in _ngrams(text):
            if phrase in _BARE_SKIP:
                continue
            cands: List[Dict[str, Any]] = []
            for variant in alias_norms(phrase):
                forced = self.forced_alias.get(variant)
                if forced and forced.get("state_abbr") == st:
                    return forced
                cands.extend(self.by_surface.get((st, variant), []))
                cands.extend(self.by_state_norm.get((st, variant), []))
            cands = _dedupe(cands)
            if cands:
                return self._best(cands)
        return None

    def _national_ngrams(self, text: str, st: Optional[str]) -> Optional[Dict[str, Any]]:
        for phrase in _ngrams(text):
            for variant in alias_norms(phrase):
                forced = self.forced_alias.get(variant)
                if forced and self.is_state_in_target(forced.get("state_abbr")) and (st is None or forced.get("state_abbr") == st):
                    return forced
                if len(variant.replace(" ", "")) < 5:
                    continue
                jur = self.unambiguous_any.get(variant)
                if jur and self.is_state_in_target(jur.get("state_abbr")) and (st is None or jur.get("state_abbr") == st):
                    return jur
        return None

    def _best(self, cands: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not cands:
            return None
        return max(
            cands,
            key=lambda jur: (
                1 if jur.get("state_abbr") in self.priority_state_set else 0,
                int(jur.get("pop_2025") or 0),
                1 if jur.get("entity_type") == "place" else 0,
            ),
        )

    def score_undisclosed_budget(self, source: str, jur: Optional[Dict[str, Any]]) -> Tuple[int, Optional[str]]:
        if source != "State/Local" or not jur:
            return 8, None
        if jur.get("entity_type") == "state":
            points, reason = 12, "State pop fit"
            growth = float(jur.get("growth_5yr_pct") or 0.0)
            if growth >= 5.0:
                points = min(15, points + 2)
            return points, reason
        pop = int(jur.get("pop_2025") or 0)
        if pop <= 0:
            return 8, None
        if 25_000 <= pop <= 500_000:
            points, reason = 13, "Mid-size pop fit"
        elif pop > 500_000:
            points, reason = 11, "Major metro pop fit"
        elif 5_000 <= pop < 25_000:
            points, reason = 9, "Small muni pop fit"
        else:
            points, reason = 5, "Micro-muni pop"
        growth = float(jur.get("growth_5yr_pct") or 0.0)
        if growth >= 5.0:
            points = min(15, points + 2)
        return points, reason

    def lookup_contact(self, agency: Optional[str], existing_contact: Optional[str]) -> Optional[Dict[str, Any]]:
        if not self.loaded:
            return None
        agency_key = normalize_agency_key(agency or "")
        cands = list(self.by_agency.get(agency_key, [])) if agency_key else []
        if not cands:
            domain = ""
            match = _EMAIL_SEARCH_RE.search(existing_contact or "")
            if match:
                domain = match.group(0).split("@", 1)[1].lower()
            if domain and domain not in _CONSUMER_EMAIL_DOMAINS:
                cands = list(self.by_domain.get(domain, []))
        if not cands and agency_key and " " not in agency_key and len(agency_key) >= 4:
            cands = list(self.by_acronym.get(agency_key, []))
        if not cands and agency_key:
            query_tokens = _meaningful_tokens(agency_key)
            if len(query_tokens) >= 2:
                scored: List[Dict[str, Any]] = []
                for contact, tokens in self._token_sets:
                    if len(tokens) < 2:
                        continue
                    inter = len(query_tokens & tokens)
                    if inter < 2:
                        continue
                    union = len(query_tokens | tokens)
                    if union and (inter / union) >= 0.80:
                        scored.append(contact)
                cands = scored
        if not cands:
            return None
        best = sorted(cands, key=_contact_rank, reverse=True)[0]
        return _public_contact(best)

    def merge_discovered_contacts(self, rows: Iterable[Dict[str, Any]]) -> None:
        for row in rows or []:
            if isinstance(row, dict):
                payload = dict(row)
                payload.setdefault("curated", 0)
                self._index_contact(payload)

    def _index_contact(self, row: Dict[str, Any]) -> None:
        email = _spaces(str(row.get("email") or ""))
        email_norm = _spaces(str(row.get("email_norm") or "")).lower()
        email_valid = int(row.get("email_valid") or 0)
        if email and not email_norm and _EMAIL_FULL_RE.fullmatch(email):
            email_norm = email.lower()
            email_valid = 1
        if email_valid and email_norm and not _EMAIL_FULL_RE.fullmatch(email_norm):
            email_valid = 0
        if " " in email or " " in email_norm:
            email_valid = 0
            email = ""
            email_norm = ""
        phone = format_phone(str(row.get("phone") or ""))
        agency_raw = _spaces(str(row.get("agency_raw") or ""))
        agency_norm = normalize_agency_key(str(row.get("agency_norm") or agency_raw))
        name = _spaces(str(row.get("name") or ""))
        domain = email_norm.split("@", 1)[1] if email_valid and "@" in email_norm else ""
        contact = {
            "name": name,
            "email": email_norm if email_valid else "",
            "email_norm": email_norm if email_valid else "",
            "email_valid": 1 if email_valid and email_norm else 0,
            "email_domain": domain,
            "phone": phone,
            "agency_raw": agency_raw,
            "agency_norm": agency_norm,
            "is_generic_inbox": int(row.get("is_generic_inbox") or 0),
            "state_abbr": (row.get("state_abbr") or "").upper(),
            "curated": int(row.get("curated") or 0),
        }
        if contact["email_valid"] == 0:
            contact["email"] = ""
            contact["email_norm"] = ""
            contact["email_domain"] = ""
        key = (contact["email_norm"], _digits(contact["phone"]), contact["agency_norm"], contact["name"].lower())
        if key in self._contact_keys or not any(key):
            return
        self._contact_keys.add(key)
        self._contacts.append(contact)
        if contact["agency_norm"]:
            self.by_agency.setdefault(contact["agency_norm"], []).append(contact)
            acronym = _acronym(contact["agency_norm"])
            if acronym:
                self.by_acronym.setdefault(acronym, []).append(contact)
        if contact["email_domain"] and contact["email_domain"] not in _CONSUMER_EMAIL_DOMAINS:
            self.by_domain.setdefault(contact["email_domain"], []).append(contact)
        self._token_sets.append((contact, _meaningful_tokens(contact["agency_norm"])))

    @staticmethod
    def _parse_contact_obj(raw: Any) -> Any:
        if isinstance(raw, (dict, list)):
            return raw
        if isinstance(raw, str) and ("{" in raw or "[" in raw):
            try:
                return ast.literal_eval(raw)
            except Exception:
                try:
                    return json.loads(raw.replace("'", '"'))
                except Exception:
                    return None
        return None

    @staticmethod
    def _extract_phone(value: Any, explicit_phone_field: bool = False) -> str:
        text = _spaces(str(value or ""))
        if not text:
            return ""
        match = _PHONE_RE.search(text)
        if match:
            return match.group(0)
        if explicit_phone_field:
            return format_phone(text) if len(_digits(text)) == 10 else ""
        return ""

    @staticmethod
    def _extract_email(value: Any) -> str:
        match = _EMAIL_SEARCH_RE.search(str(value or ""))
        if not match:
            return ""
        candidate = match.group(0).lower()
        return candidate if _EMAIL_FULL_RE.fullmatch(candidate) else ""

    @staticmethod
    def extract_structured_contact(item: Dict[str, Any]) -> Tuple[str, str, str]:
        name = email = phone = ""
        for key in ("primary_contact_name", "contact_name", "point_of_contact_name"):
            value = item.get(key)
            if value and not isinstance(value, (dict, list)) and not str(value).strip().startswith("{"):
                name = _spaces(str(value))
                if name:
                    break
        for key in ("primary_contact_email", "contact_email", "point_of_contact_email"):
            parsed = VaultEnricher._extract_email(item.get(key))
            if parsed:
                email = parsed
                break
        for key in ("primary_contact_phone", "contact_phone", "point_of_contact_phone"):
            parsed = VaultEnricher._extract_phone(item.get(key), explicit_phone_field=True)
            if parsed:
                phone = parsed
                break
        stack: List[Tuple[Any, int]] = []
        for field in ("primary_contact", "contact", "contacts", "point_of_contact"):
            parsed = VaultEnricher._parse_contact_obj(item.get(field))
            if parsed:
                stack.append((parsed, 0))
        while stack:
            obj, depth = stack.pop()
            if depth > 3:
                continue
            if isinstance(obj, dict):
                if not name:
                    first = _spaces(str(obj.get("contact_first_name") or obj.get("first_name") or ""))
                    last = _spaces(str(obj.get("contact_last_name") or obj.get("last_name") or ""))
                    display = obj.get("contact_name") or obj.get("full_name") or obj.get("name") or _spaces(f"{first} {last}")
                    if display and not str(display).strip().startswith("{"):
                        name = _spaces(str(display))
                for key, value in obj.items():
                    key_l = str(key).lower()
                    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                        text = str(value)
                        if not email and "@" in text:
                            parsed_email = VaultEnricher._extract_email(text)
                            if parsed_email:
                                email = parsed_email
                        if not phone:
                            is_phone_key = "phone" in key_l or "tel" in key_l
                            if is_phone_key or any(ch in text for ch in "()-. "):
                                parsed_phone = VaultEnricher._extract_phone(text, explicit_phone_field=is_phone_key)
                                if parsed_phone:
                                    phone = parsed_phone
                    elif isinstance(value, (dict, list)):
                        stack.append((value, depth + 1))
            elif isinstance(obj, list):
                for value in reversed(obj):
                    if isinstance(value, (dict, list)):
                        stack.append((value, depth + 1))
        return name, email, phone


def _ngrams(text: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    phrases: List[str] = []
    seen: Set[str] = set()
    for size in range(min(4, len(tokens)), 0, -1):
        for idx in range(0, len(tokens) - size + 1):
            phrase = " ".join(tokens[idx: idx + size])
            if phrase and phrase not in seen:
                seen.add(phrase)
                phrases.append(phrase)
    return phrases


def _subtype_ok(jur: Dict[str, Any], kind: str) -> bool:
    subtype = jur.get("entity_subtype") or ""
    if subtype == kind:
        return True
    if kind == "county" and jur.get("entity_type") == "county" and subtype != "city":
        return True
    return False


def _dedupe(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Set[int] = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        key = int(row.get("id") or id(row))
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _meaningful_tokens(text: str) -> Set[str]:
    return {tok for tok in normalize_agency_key(text).split() if tok not in _MEANINGFUL_STOP and len(tok) > 2}


def _acronym(agency_norm: str) -> str:
    tokens = [tok for tok in agency_norm.split() if tok not in _ACRONYM_STOP and len(tok) > 1]
    letters = "".join(tok[0] for tok in tokens)
    return letters if len(letters) >= 4 else ""


def _contact_rank(row: Dict[str, Any]) -> Tuple[int, int, int, int]:
    return (
        int(row.get("curated") or 0),
        int(row.get("email_valid") or 0),
        int(row.get("is_generic_inbox") or 0),
        1 if row.get("phone") else 0,
    )


def _public_contact(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    if int(out.get("email_valid") or 0) == 0:
        out["email"] = ""
        out["email_norm"] = ""
        out["email_domain"] = ""
    return out
