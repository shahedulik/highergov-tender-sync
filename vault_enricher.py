import ast
import json
import logging
import os
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


LOGGER = logging.getLogger(__name__)

_EMAIL_SEARCH_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_EMAIL_FULL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_CONSUMER_EMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "yahoo.co.uk",
    "outlook.com",
    "hotmail.com",
    "live.com",
    "icloud.com",
    "me.com",
    "aol.com",
    "msn.com",
    "protonmail.com",
}


def _normalize_spaces(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def normalize_agency_key(value: str) -> str:
    text = _normalize_spaces(value).lower()
    if not text:
        return ""
    text = re.sub(r"\([^)]*\)", " ", text)
    text = _normalize_spaces(text)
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
    while changed and text:
        changed = False
        for phrase in strips:
            if text.startswith(phrase + " "):
                text = text[len(phrase) + 1 :].strip()
                changed = True
            if text.endswith(" " + phrase):
                text = text[: -(len(phrase) + 1)].strip()
                changed = True
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return _normalize_spaces(text)


class VaultEnricher:
    def __init__(self, db_path: str, target_states: Optional[List[str]] = None):
        self.db_path = db_path
        self.target_states = [s.strip().upper() for s in (target_states or ["NY", "NJ", "PA"]) if s.strip()]
        self.target_state_set = set(self.target_states)
        self.enabled = False

        self.states_by_abbr: Dict[str, Dict[str, Any]] = {}
        self.jurisdictions_by_state_norm: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.jurisdictions_by_norm: Dict[str, List[Dict[str, Any]]] = {}
        self.directory_by_agency: Dict[str, List[Dict[str, Any]]] = {}
        self.directory_by_domain: Dict[str, List[Dict[str, Any]]] = {}
        self._directory_keys: Set[Tuple[str, str, str]] = set()

        self._load()

    def _load(self) -> None:
        if not self.db_path or not os.path.isfile(self.db_path):
            LOGGER.warning("Vault DB unavailable at '%s'; enrichment disabled (fail-open).", self.db_path)
            return

        try:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            try:
                state_rows = conn.execute(
                    "SELECT state_abbr, state_name, pop_2025, base_2020, growth_5yr_pct FROM states"
                ).fetchall()
                for row in state_rows:
                    row_d = dict(row)
                    self.states_by_abbr[row_d["state_abbr"]] = row_d

                if self.target_states:
                    placeholders = ",".join("?" for _ in self.target_states)
                    jur_rows = conn.execute(
                        f"""
                        SELECT id, state_abbr, entity_type, entity_subtype, display_name, norm_name,
                               pop_2025, base_2020, growth_5yr_pct, is_ambiguous
                        FROM jurisdictions
                        WHERE state_abbr IN ({placeholders})
                        """,
                        self.target_states,
                    ).fetchall()
                else:
                    jur_rows = conn.execute(
                        """
                        SELECT id, state_abbr, entity_type, entity_subtype, display_name, norm_name,
                               pop_2025, base_2020, growth_5yr_pct, is_ambiguous
                        FROM jurisdictions
                        """
                    ).fetchall()
                for row in jur_rows:
                    row_d = dict(row)
                    key = (row_d["state_abbr"], row_d["norm_name"])
                    self.jurisdictions_by_state_norm.setdefault(key, []).append(row_d)
                    self.jurisdictions_by_norm.setdefault(row_d["norm_name"], []).append(row_d)

                dir_rows = conn.execute(
                    """
                    SELECT id, name, email, email_norm, email_valid, email_domain, phone,
                           agency_raw, agency_norm, is_generic_inbox
                    FROM directory_contacts
                    """
                ).fetchall()
                self.merge_discovered_contacts([dict(r) for r in dir_rows])
            finally:
                conn.close()

            self.enabled = True
            LOGGER.info(
                "Vault loaded: states=%s jurisdictions=%s directory=%s",
                len(self.states_by_abbr),
                sum(len(v) for v in self.jurisdictions_by_norm.values()),
                sum(len(v) for v in self.directory_by_agency.values()),
            )
        except sqlite3.DatabaseError as exc:
            LOGGER.warning("Vault DB read failed (%s); enrichment disabled (fail-open).", exc)

    @staticmethod
    def _digits_only(value: str) -> str:
        return re.sub(r"\D", "", value or "")

    @staticmethod
    def _normalize_phone(value: str) -> str:
        text = _normalize_spaces(value)
        if not text:
            return ""
        digits = re.sub(r"\D", "", text)
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        if len(digits) == 10:
            return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
        return text

    @staticmethod
    def _extract_domain(value: str) -> str:
        m = _EMAIL_SEARCH_RE.search(value or "")
        if not m:
            return ""
        email = m.group(0).lower()
        if "@" not in email:
            return ""
        return email.split("@", 1)[1]

    @staticmethod
    def _copy_contact(row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        out["name"] = _normalize_spaces(str(out.get("name") or ""))
        out["email"] = _normalize_spaces(str(out.get("email") or ""))
        out["email_norm"] = _normalize_spaces(str(out.get("email_norm") or "")).lower()
        out["phone"] = VaultEnricher._normalize_phone(str(out.get("phone") or ""))
        out["agency_raw"] = _normalize_spaces(str(out.get("agency_raw") or ""))
        out["agency_norm"] = normalize_agency_key(str(out.get("agency_norm") or out.get("agency_raw") or ""))
        out["email_valid"] = int(out.get("email_valid") or 0)
        if out["email_valid"] == 0:
            out["email"] = ""
            out["email_norm"] = ""
            out["email_domain"] = ""
        else:
            if not out["email_norm"] and out["email"]:
                out["email_norm"] = out["email"].lower()
            out["email_domain"] = (
                str(out.get("email_domain") or out["email_norm"].split("@", 1)[1]).lower()
                if "@" in out["email_norm"]
                else ""
            )
        out["is_generic_inbox"] = int(out.get("is_generic_inbox") or 0)
        return out

    def _index_contact(self, row: Dict[str, Any]) -> None:
        contact = self._copy_contact(row)
        email_norm = contact.get("email_norm", "")
        agency_norm = contact.get("agency_norm", "")
        phone_key = self._digits_only(contact.get("phone", ""))
        uniq = (email_norm, phone_key, agency_norm)
        if uniq in self._directory_keys:
            return
        if not any(uniq):
            return
        self._directory_keys.add(uniq)

        if agency_norm:
            self.directory_by_agency.setdefault(agency_norm, []).append(contact)
        email_domain = contact.get("email_domain", "")
        if email_domain and email_domain not in _CONSUMER_EMAIL_DOMAINS:
            self.directory_by_domain.setdefault(email_domain, []).append(contact)

    def merge_discovered_contacts(self, rows: Iterable[Dict[str, Any]]) -> None:
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            contact = dict(row)
            email = _normalize_spaces(str(contact.get("email") or ""))
            if email and _EMAIL_FULL_RE.fullmatch(email):
                contact["email_valid"] = int(contact.get("email_valid", 1) or 1)
                contact["email_norm"] = email.lower()
                contact["email"] = email
                contact["email_domain"] = email.lower().split("@", 1)[1]
            elif contact.get("email_valid") not in (0, "0"):
                contact["email_valid"] = 0 if contact.get("email") else int(contact.get("email_valid") or 0)
            self._index_contact(contact)

    @staticmethod
    def _candidate_ngrams(text: str) -> List[str]:
        tokens = [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t]
        if not tokens:
            return []
        out: List[str] = []
        seen: Set[str] = set()
        for size in range(4, 0, -1):
            for i in range(0, len(tokens) - size + 1):
                ng = " ".join(tokens[i : i + size]).strip()
                if not ng or ng in seen:
                    continue
                seen.add(ng)
                out.append(ng)
        return out

    @staticmethod
    def _qualifier_for_name(text: str, norm_name: str) -> Optional[str]:
        esc = re.escape(norm_name)
        if re.search(rf"\btownship of {esc}\b|\b{esc} township\b", text):
            return "township"
        if re.search(rf"\btown of {esc}\b|\b{esc} town\b", text):
            return "town"
        if re.search(rf"\bvillage of {esc}\b|\b{esc} village\b", text):
            return "village"
        if re.search(rf"\bcounty of {esc}\b|\b{esc} county\b", text):
            return "county"
        return None

    @staticmethod
    def _pick_jurisdiction(candidates: List[Dict[str, Any]], qualifier: Optional[str]) -> Optional[Dict[str, Any]]:
        pool = candidates
        if qualifier:
            filtered = [
                row
                for row in candidates
                if str(row.get("entity_subtype") or "").lower() == qualifier
                or str(row.get("entity_type") or "").lower() == qualifier
            ]
            if filtered:
                pool = filtered
        if not pool:
            return None
        return max(
            pool,
            key=lambda row: (
                int(row.get("pop_2025") or 0),
                int(row.get("growth_5yr_pct") or 0),
            ),
        )

    def resolve_jurisdiction(
        self,
        loc: str,
        agency: str,
        title: str,
        detected_state: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if not self.jurisdictions_by_norm:
            return None
        combined = _normalize_spaces(f"{loc or ''} {agency or ''} {title or ''}").lower()
        if not combined:
            return None

        detected = (detected_state or "").upper() if detected_state else None
        ngrams = self._candidate_ngrams(combined)
        for ng in ngrams:
            if detected and detected in self.target_state_set:
                candidates = list(self.jurisdictions_by_state_norm.get((detected, ng), []))
            else:
                candidates = list(self.jurisdictions_by_norm.get(ng, []))
                if detected_state is None:
                    candidates = [c for c in candidates if int(c.get("is_ambiguous") or 0) == 0]
                elif detected:
                    candidates = [c for c in candidates if int(c.get("is_ambiguous") or 0) == 0]

            if not candidates:
                continue

            qualifier = self._qualifier_for_name(combined, ng)
            picked = self._pick_jurisdiction(candidates, qualifier)
            if picked:
                return dict(picked)
        return None

    def score_undisclosed_budget(
        self,
        source: str,
        jur: Optional[Dict[str, Any]],
    ) -> Tuple[int, Optional[str]]:
        if source != "State/Local" or not jur:
            return 8, None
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

    @staticmethod
    def _contact_rank(row: Dict[str, Any]) -> Tuple[int, int, int]:
        return (
            int(row.get("email_valid") or 0),
            int(row.get("is_generic_inbox") or 0),
            1 if row.get("phone") else 0,
        )

    def lookup_contact(self, agency: Optional[str], existing_contact: Optional[str]) -> Optional[Dict[str, Any]]:
        candidates: List[Dict[str, Any]] = []
        agency_key = normalize_agency_key(agency or "")
        if agency_key:
            candidates = list(self.directory_by_agency.get(agency_key, []))

        if not candidates:
            domain = self._extract_domain(existing_contact or "")
            if domain and domain not in _CONSUMER_EMAIL_DOMAINS:
                candidates = list(self.directory_by_domain.get(domain, []))

        if not candidates:
            return None

        best = sorted(candidates, key=self._contact_rank, reverse=True)[0]
        out = dict(best)
        if int(out.get("email_valid") or 0) == 0:
            out["email"] = ""
            out["email_norm"] = ""
            out["email_domain"] = ""
        return out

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
        text = _normalize_spaces(str(value or ""))
        if not text:
            return ""
        m = _PHONE_RE.search(text)
        if m:
            return m.group(0)
        if explicit_phone_field:
            digits = re.sub(r"\D", "", text)
            if len(digits) == 11 and digits.startswith("1"):
                digits = digits[1:]
            if len(digits) == 10:
                return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
        return ""

    @staticmethod
    def _extract_email(value: Any) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        m = _EMAIL_SEARCH_RE.search(raw)
        if not m:
            return ""
        candidate = m.group(0).lower()
        return candidate if _EMAIL_FULL_RE.fullmatch(candidate) else ""

    @staticmethod
    def extract_structured_contact(item: Dict[str, Any]) -> Tuple[str, str, str]:
        name = ""
        email = ""
        phone = ""

        for key in ("primary_contact_name", "contact_name", "point_of_contact_name"):
            value = item.get(key)
            if value and not isinstance(value, (dict, list)) and not str(value).strip().startswith("{"):
                name = _normalize_spaces(str(value))
                if name:
                    break

        for key in ("primary_contact_email", "contact_email", "point_of_contact_email"):
            value = item.get(key)
            if value:
                parsed = VaultEnricher._extract_email(value)
                if parsed:
                    email = parsed
                    break

        for key in ("primary_contact_phone", "contact_phone", "point_of_contact_phone"):
            value = item.get(key)
            if value:
                parsed = VaultEnricher._extract_phone(value, explicit_phone_field=True)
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
                    first = _normalize_spaces(str(obj.get("contact_first_name") or obj.get("first_name") or ""))
                    last = _normalize_spaces(str(obj.get("contact_last_name") or obj.get("last_name") or ""))
                    display = (
                        obj.get("contact_name")
                        or obj.get("full_name")
                        or obj.get("name")
                        or _normalize_spaces(f"{first} {last}")
                    )
                    if display and not str(display).strip().startswith("{"):
                        name = _normalize_spaces(str(display))
                for key, value in obj.items():
                    key_l = str(key).lower()
                    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                        val_s = str(value)
                        if not email and "@" in val_s:
                            parsed_email = VaultEnricher._extract_email(val_s)
                            if parsed_email:
                                email = parsed_email
                        if not phone:
                            is_phone_key = "phone" in key_l or "tel" in key_l
                            if is_phone_key or any(c in val_s for c in "()-. "):
                                parsed_phone = VaultEnricher._extract_phone(val_s, explicit_phone_field=is_phone_key)
                                if parsed_phone:
                                    phone = parsed_phone
                    elif isinstance(value, (dict, list)):
                        stack.append((value, depth + 1))
            elif isinstance(obj, list):
                for value in reversed(obj):
                    if isinstance(value, (dict, list)):
                        stack.append((value, depth + 1))

        return name, email, phone
