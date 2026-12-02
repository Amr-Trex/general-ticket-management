"""Modular Pakistani bank credit email parser and fuzzy sender-name matcher."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
from typing import TypedDict

from bs4 import BeautifulSoup


@dataclass(frozen=True, slots=True)
class ParsedCredit:
    """Normalized fields extracted from a bank credit alert email."""

    amount: float
    ref_id: str | None
    sender_name: str
    bank_template: str
    raw_snippet: str


class BankTemplateConfig(TypedDict):
    """Regex configuration block for a Pakistani bank alert template."""

    hint_patterns: tuple[re.Pattern[str], ...]
    amount_patterns: tuple[re.Pattern[str], ...]
    ref_patterns: tuple[re.Pattern[str], ...]
    sender_patterns: tuple[re.Pattern[str], ...]


_HONORIFICS = frozenset({"MR", "MRS", "MS", "MISS", "DR", "PROF", "ENGR", "M/S"})
_REF_STOPWORDS = frozenset(
    {
        "N/A",
        "NA",
        "NONE",
        "NULL",
        "PKR",
        "RS",
        "FROM",
        "VIA",
        "THE",
        "AND",
        "FOR",
        "DATE",
        "TIME",
        "BANK",
        "IBFT",
        "RAAST",
        "ACCOUNT",
        "AMOUNT",
        "ALERT",
        "NUMBER",
        "DETAILS",
        "RECEIPT",
        "SLIP",
        "BELOW",
        "SUCCESS",
        "SUCCESSFUL",
        "COMPLETED",
        "CONFIRMED",
        "NOTIFICATION",
        "RECEIVED",
        "CREDITED",
        "PLEASE",
        "CONTACT",
        "WHATSAPP",
        "ALLIED",
        "BANKING",
        "YOURS",
        "SINCERELY",
        "LIMITED",
        "DESCRIPTION",
        "SENDER",
        "NAME",
    }
)

CREDIT_INDICATOR_RE = re.compile(
    r"(?:\b(?:"
    r"credited|"
    r"funds\s+received|"
    r"money\s+received|"
    r"payment\s+received|"
    r"amount\s+received|"
    r"transfer\s+received|"
    r"raast\s+received|"
    r"ibft\s+received|"
    r"transaction\s+received|"
    r"received\s+in\s+your\s+(?:account|wallet)|"
    r"you\s+(?:have\s+|just\s+)?received|"
    r"received\s+(?:pkr|rs\.?|from)|"
    r"credit\s+alert|"
    r"inward\s+(?:remittance|transfer|raast)|"
    r"deposited"
    r")\b|(?:PKR|Rs\.?)[ \t]*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?[ \t]+(?:has[ \t]+been[ \t]+|was[ \t]+)?received\b)",
    re.IGNORECASE,
)

STRONG_CREDIT_RE = re.compile(
    r"\b(?:"
    r"credited|"
    r"funds\s+received|"
    r"received\s+in\s+your\s+(?:account|wallet)|"
    r"you\s+(?:have\s+|just\s+)?received|"
    r"credit\s+alert"
    r")\b",
    re.IGNORECASE,
)

DEBIT_INDICATOR_RE = re.compile(
    r"\b(?:"
    r"debited|"
    r"debit\s+alert|"
    r"sent\s+to|"
    r"paid\s+to|"
    r"transferred\s+to|"
    r"transfer\s+to|"
    r"cash\s+withdrawn|"
    r"withdrawn|"
    r"atm\s+withdrawal|"
    r"pos\s+purchase|"
    r"bill\s+payment"
    r")\b",
    re.IGNORECASE,
)

_CURRENCY_AMOUNT_CORE = r"(?:PKR|Rs\.?)\s*(?P<amount>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<decimals>\d{1,2}))?(?:/-)?"
_SENDER_STOP_BOUNDARY = (
    r"(?="
    r"\s+(?:via|on|at|in|to|through|using|Account|A/C|Acc(?:ount)?|IBAN|Bank|"
    r"Sender\s+(?:Bank|Account|Name)|If\s+you|TID|Trx|Txn|Transaction|Ref(?:erence)?|"
    r"RRN|STAN|Raast|Channel|Mode|Remarks|Details|Date|Time|Amount|PKR|Rs\.?|"
    r"\(|\||;|\d{2}[-/]\d{2})"
    r"|[.,;\|\n\r]|$"
    r")"
)

_COMMON_AMOUNT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?:credited\s+(?:with|by|for)|received|amount\s*[:\-]?)\s*{_CURRENCY_AMOUNT_CORE}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<!balance\s)(?<!bal\s){_CURRENCY_AMOUNT_CORE}",
        re.IGNORECASE,
    ),
)

_COMMON_REF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:TID|Trx\.?[ \t]*ID|Txn\.?[ \t]*ID|"
        r"Transaction[ \t]*(?:ID|(?:Reference|Ref)(?:[ \t]*(?:No\.?|Number|Num|ID|Code|#))?)|"
        r"Raast[ \t]*(?:ID|Ref)|RRN|STAN|(?:Reference|Ref)(?:[ \t]*(?:No\.?|Number|Num|ID|Code|#))?)\b"
        r"(?:[ \t]*[:#][ \t]*(?:\n[ \t]*)?|[ \t]*\-[ \t]*|[ \t]+)(?P<ref>[A-Za-z0-9][A-Za-z0-9\-/_]{3,39})\b",
        re.IGNORECASE,
    ),
)

_COMMON_SENDER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\b(?:Sender[ \t]+Name|Remitter[ \t]+Name|Received[ \t]+From|"
        rf"From[ \t]+Account[ \t]+Title|Sender[ \t]+Account[ \t]+Title)"
        rf"(?:[ \t]*:[ \t]*(?:\n[ \t]*)?|[ \t]*\-[ \t]*|[ \t]+)"
        rf"(?:M/s[ \t]+|Mr\.?[ \t]+|Mrs\.?[ \t]+|Ms\.?[ \t]+)?(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
        rf"{_SENDER_STOP_BOUNDARY}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:Sender|Remitter|From|By)[ \t]*[:\-][ \t]*(?:M/s[ \t]+|Mr\.?[ \t]+|Mrs\.?[ \t]+|Ms\.?[ \t]+)?"
        rf"(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
        rf"{_SENDER_STOP_BOUNDARY}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:credited|received)[^.\n]{{0,80}}?\bfrom[ \t]+"
        rf"(?:M/s[ \t]+|Mr\.?[ \t]+|Mrs\.?[ \t]+|Ms\.?[ \t]+)?(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
        rf"{_SENDER_STOP_BOUNDARY}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<!debited )(?<!withdrawn )(?<!deducted )\bfrom[ \t]+"
        rf"(?:M/s[ \t]+|Mr\.?[ \t]+|Mrs\.?[ \t]+|Ms\.?[ \t]+)?"
        rf"(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
        rf"{_SENDER_STOP_BOUNDARY}",
        re.IGNORECASE,
    ),
)

# Modular Pakistani bank template registry.
# Add bank-specific regex entries here before "generic" to support new banks.
BANK_TEMPLATES: dict[str, BankTemplateConfig] = {
    "meezan": {
        "hint_patterns": (
            re.compile(r"\bmeezan\b", re.IGNORECASE),
        ),
        "amount_patterns": (
            re.compile(
                rf"credited\s+with\s+{_CURRENCY_AMOUNT_CORE}",
                re.IGNORECASE,
            ),
            *_COMMON_AMOUNT_PATTERNS,
        ),
        "ref_patterns": (
            re.compile(
                r"\b(?:TID|STAN|RRN|(?:Reference|Ref)(?:[ \t]*No\.?)?)\b"
                r"(?:[ \t]*[:#\-][ \t]*|[ \t]+)(?P<ref>[A-Za-z0-9][A-Za-z0-9\-/_]{3,39})\b",
                re.IGNORECASE,
            ),
            *_COMMON_REF_PATTERNS,
        ),
        "sender_patterns": (
            re.compile(
                rf"(?:PKR|Rs\.?)\s*[\d,]+(?:\.\d{{1,2}})?\s+from\s+"
                rf"(?:M/s\s+|Mr\.?\s+|Mrs\.?\s+|Ms\.?\s+)?(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
                rf"{_SENDER_STOP_BOUNDARY}",
                re.IGNORECASE,
            ),
            *_COMMON_SENDER_PATTERNS,
        ),
    },
    "alfalah": {
        "hint_patterns": (
            re.compile(r"\b(?:bank\s+alfalah|alfalah|bafl)\b", re.IGNORECASE),
        ),
        "amount_patterns": (
            re.compile(
                rf"{_CURRENCY_AMOUNT_CORE}\s+has\s+been\s+credited",
                re.IGNORECASE,
            ),
            *_COMMON_AMOUNT_PATTERNS,
        ),
        "ref_patterns": (
            re.compile(
                r"\b(?:RRN|Trx\.?[ \t]*ID|STAN|(?:Reference|Ref)(?:[ \t]*No\.?)?)\b"
                r"(?:[ \t]*[:#\-][ \t]*|[ \t]+)(?P<ref>[A-Za-z0-9][A-Za-z0-9\-/_]{3,39})\b",
                re.IGNORECASE,
            ),
            *_COMMON_REF_PATTERNS,
        ),
        "sender_patterns": (
            re.compile(
                rf"\bSender\s+Name\s*[:\-]\s*(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
                rf"{_SENDER_STOP_BOUNDARY}",
                re.IGNORECASE,
            ),
            *_COMMON_SENDER_PATTERNS,
        ),
    },
    "hbl": {
        "hint_patterns": (
            re.compile(r"\b(?:hbl|habib\s+bank)\b", re.IGNORECASE),
        ),
        "amount_patterns": (
            re.compile(
                rf"(?:is|has\s+been)\s+credited\s+with\s+{_CURRENCY_AMOUNT_CORE}",
                re.IGNORECASE,
            ),
            *_COMMON_AMOUNT_PATTERNS,
        ),
        "ref_patterns": (
            re.compile(
                r"\b(?:Trx\.?[ \t]*ID|STAN|RRN|(?:Reference|Ref)(?:[ \t]*No\.?)?)\b"
                r"(?:[ \t]*[:#\-][ \t]*|[ \t]+)(?P<ref>[A-Za-z0-9][A-Za-z0-9\-/_]{3,39})\b",
                re.IGNORECASE,
            ),
            *_COMMON_REF_PATTERNS,
        ),
        "sender_patterns": _COMMON_SENDER_PATTERNS,
    },
    "sadapay": {
        "hint_patterns": (
            re.compile(r"\bsadapay\b", re.IGNORECASE),
        ),
        "amount_patterns": (
            re.compile(
                rf"(?:you\s+(?:just\s+)?received|funds\s+received[:\-]?)\s*{_CURRENCY_AMOUNT_CORE}",
                re.IGNORECASE,
            ),
            *_COMMON_AMOUNT_PATTERNS,
        ),
        "ref_patterns": (
            re.compile(
                r"\b(?:Reference|Ref|TID|Raast[ \t]*ID)\b"
                r"(?:[ \t]*[:#\-][ \t]*|[ \t]+)(?P<ref>[A-Za-z0-9][A-Za-z0-9\-/_]{3,39})\b",
                re.IGNORECASE,
            ),
            *_COMMON_REF_PATTERNS,
        ),
        "sender_patterns": (
            re.compile(
                rf"received\s+{_CURRENCY_AMOUNT_CORE}\s+from\s+"
                rf"(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
                rf"{_SENDER_STOP_BOUNDARY}",
                re.IGNORECASE,
            ),
            *_COMMON_SENDER_PATTERNS,
        ),
    },
    "abl": {
        "hint_patterns": (
            re.compile(r"\b(?:allied\s+bank(?:\s+limited)?|allied\s+phone\s+banking|abl)\b", re.IGNORECASE),
        ),
        "amount_patterns": (
            re.compile(
                rf"{_CURRENCY_AMOUNT_CORE}[ \t]+(?:has[ \t]+been[ \t]+)?received[ \t]+in[ \t]+your[ \t]+account",
                re.IGNORECASE,
            ),
            *_COMMON_AMOUNT_PATTERNS,
        ),
        "ref_patterns": (
            re.compile(
                r"\bTransaction[ \t]+Reference\b(?:[ \t]*[:#][ \t]*(?:\n[ \t]*)?|[ \t]*\-[ \t]*|[ \t]+)"
                r"(?P<ref>[A-Za-z0-9][A-Za-z0-9\-/_]{3,39})\b",
                re.IGNORECASE,
            ),
            *_COMMON_REF_PATTERNS,
        ),
        "sender_patterns": (
            re.compile(
                rf"\bSender[ \t]+Name(?:[ \t]*:[ \t]*(?:\n[ \t]*)?|[ \t]*\-[ \t]*|[ \t]+)"
                rf"(?:M/s[ \t]+|Mr\.?[ \t]+|Mrs\.?[ \t]+|Ms\.?[ \t]+)?"
                rf"(?P<sender>[A-Za-z][A-Za-z .,'\-]{{1,70}}?)"
                rf"{_SENDER_STOP_BOUNDARY}",
                re.IGNORECASE,
            ),
            *_COMMON_SENDER_PATTERNS,
        ),
    },
    "generic": {
        "hint_patterns": (),
        "amount_patterns": _COMMON_AMOUNT_PATTERNS,
        "ref_patterns": _COMMON_REF_PATTERNS,
        "sender_patterns": _COMMON_SENDER_PATTERNS,
    },
}


def extract_clean_text(raw_body: str) -> str:
    """Convert HTML or plain-text email body into clean line-preserved text."""
    if not raw_body:
        return ""

    text = raw_body
    if "<" in raw_body and ">" in raw_body:
        soup = BeautifulSoup(raw_body, "html.parser")
        for tag in soup(["script", "style", "head", "noscript"]):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for block in soup.find_all(
            ["tr", "p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"]
        ):
            if block.name in {"p", "div"} and block.find_parent(["td", "th"]) is not None:
                block.append(" ")
            else:
                block.append("\n")
        for cell in soup.find_all(["td", "th"]):
            cell.append(" ")
        text = soup.get_text()

    # Strip zero-width characters and normalize Unicode spaces (e.g. &nbsp; / \xa0)
    text = re.sub(r"[\u200b-\u200f\ufeff\xad]", "", text)
    text = re.sub(r"[\xa0\u2000-\u200a\u202f\u205f\u3000]", " ", text)
    # Strip non-printable control characters except newline/tab
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def normalize_name(name: str | None) -> str:
    """Normalize a person/account name to clean uppercase tokens."""
    if not name:
        return ""
    cleaned = re.sub(r"[.,'\"_/()\-]+", " ", name.upper())
    tokens = [tok for tok in cleaned.split() if tok]
    while tokens and tokens[0] in _HONORIFICS:
        tokens.pop(0)
    return " ".join(tokens)


def normalize_ref_id(ref_id: str | None) -> str | None:
    """Normalize a bank reference / TID string, returning None for empty placeholders."""
    if not ref_id:
        return None
    cleaned = ref_id.strip()
    cleaned = re.sub(
        r"^(?:TID|REF(?:\s*NO\.?)?|TRX\s*ID|TXN\s*ID)(?:\s*[:#]\s*|\s+)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    upper = cleaned.upper()
    if len(upper) < 4 or upper in _REF_STOPWORDS:
        return None
    if not re.fullmatch(r"[A-Z0-9\-/_]{4,40}", upper):
        return None
    return upper


def names_are_similar(
    name_a: str | None,
    name_b: str | None,
    threshold: float = 0.80,
) -> bool:
    """Check if two sender names match via safe uppercase substring or SequenceMatcher."""
    a = normalize_name(name_a)
    b = normalize_name(name_b)
    if len(a) < 3 or len(b) < 3:
        return False
    if a == b:
        return True

    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 4:
        if re.search(rf"(?:^|\s){re.escape(shorter)}(?:\s|$)", longer):
            return True
        if len(shorter) >= 6 and longer.startswith(shorter):
            return True

    return SequenceMatcher(None, a, b).ratio() >= threshold


def _detect_bank_template(text: str) -> str:
    for bank_key, config in BANK_TEMPLATES.items():
        if bank_key == "generic":
            continue
        if any(pattern.search(text) for pattern in config["hint_patterns"]):
            return bank_key
    return "generic"


def _extract_amount(text: str, patterns: tuple[re.Pattern[str], ...]) -> float | None:
    for pattern in patterns:
        match = pattern.search(text)
        if not match:
            continue
        whole = match.group("amount").replace(",", "")
        decimals = match.groupdict().get("decimals") or "00"
        try:
            value = float(f"{whole}.{decimals}")
        except ValueError:
            continue
        if value > 0:
            return round(value, 2)
    return None


def _extract_ref_id(text: str, patterns: tuple[re.Pattern[str], ...]) -> str | None:
    for pattern in patterns:
        for match in pattern.finditer(text):
            normalized = normalize_ref_id(match.group("ref"))
            if normalized:
                return normalized
    return None


_NON_NAME_WORDS = frozenset(
    {
        "ACCOUNT",
        "SENDER",
        "YOUR",
        "OUR",
        "CREDITED",
        "DEBITED",
        "UNKNOWN",
        "CUSTOMER",
        "NA",
        "N/A",
        "NONE",
        "TRANSACTION",
        "REFERENCE",
        "DESCRIPTION",
        "PLEASE",
        "CONTACT",
        "HELPLINE",
        "WHATSAPP",
        "BANKING",
        "ALLIED",
        "LIMITED",
        "YOURS",
        "SINCERELY",
    }
)


def _extract_sender_name(text: str, patterns: tuple[re.Pattern[str], ...]) -> str:
    for pattern in patterns:
        for match in pattern.finditer(text):
            normalized = normalize_name(match.group("sender"))
            tokens = set(normalized.split())
            if len(normalized) >= 3 and not (tokens & _NON_NAME_WORDS):
                return normalized
    return ""


def _build_snippet(body_clean: str, max_len: int = 400) -> str:
    compact = re.sub(r"\s+", " ", body_clean).strip()
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3].rstrip() + "..."


def parse_bank_credit_email(subject: str, body: str) -> ParsedCredit | None:
    """Parse an incoming Pakistani bank credit alert email into structured fields.

    Returns None for outgoing debit alerts or emails lacking valid credit details.
    """
    subject_clean = extract_clean_text(subject)
    body_clean = extract_clean_text(body)
    combined = f"{subject_clean}\n{body_clean}".strip()
    if not combined:
        return None

    has_credit = bool(CREDIT_INDICATOR_RE.search(combined))
    has_debit = bool(DEBIT_INDICATOR_RE.search(combined))
    if has_debit and not STRONG_CREDIT_RE.search(combined):
        return None
    if not has_credit:
        return None

    bank_key = _detect_bank_template(combined)
    template = BANK_TEMPLATES[bank_key]
    generic = BANK_TEMPLATES["generic"]

    amount = _extract_amount(combined, template["amount_patterns"])
    if amount is None and bank_key != "generic":
        amount = _extract_amount(combined, generic["amount_patterns"])
    if amount is None:
        return None

    ref_id = _extract_ref_id(combined, template["ref_patterns"])
    if ref_id is None and bank_key != "generic":
        ref_id = _extract_ref_id(combined, generic["ref_patterns"])

    sender_name = _extract_sender_name(combined, template["sender_patterns"])
    if not sender_name and bank_key != "generic":
        sender_name = _extract_sender_name(combined, generic["sender_patterns"])

    return ParsedCredit(
        amount=amount,
        ref_id=ref_id,
        sender_name=sender_name,
        bank_template=bank_key,
        raw_snippet=_build_snippet(body_clean or subject_clean),
    )
