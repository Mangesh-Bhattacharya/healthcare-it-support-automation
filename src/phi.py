"""PHI / PII redaction applied before any text is stored or sent to the LLM.

Defence in depth: IT logs should not contain patient data, but in practice
HL7 fragments, MRNs and names leak into application logs. Everything that
leaves the log parser passes through ``redact`` first.

This is pattern-based and will not catch every identifier (free-text names
in particular). It reduces exposure; it does not replace a privacy review.
"""

from __future__ import annotations

import re

# Order matters: more specific patterns first.
_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("HL7_PID", re.compile(r"PID\|[^\r\n]*")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("OHIP", re.compile(r"\b\d{4}[- ]?\d{3}[- ]?\d{3}(?:[- ]?[A-Z]{2})?\b")),
    ("MRN", re.compile(r"\b(?:MRN|Patient(?:ID|_id| id)?)[\s:#=]*[A-Z0-9-]{4,}\b", re.I)),
    ("DOB", re.compile(r"\b(?:DOB|Date of Birth)[\s:=]*\d{1,4}[-/]\d{1,2}[-/]\d{1,4}\b", re.I)),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?1[-. ]?)?\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}(?!\d)")),
    ("PATIENT_NAME", re.compile(r"\b(?:patient|pt)[\s:=]+[A-Z][a-z]+(?:[ ,]+[A-Z][a-z]+)+", re.I)),
]


def redact(text: str) -> str:
    """Replace likely PHI with typed placeholders such as ``[REDACTED:MRN]``."""
    if not text:
        return text
    for label, pattern in _PATTERNS:
        text = pattern.sub(f"[REDACTED:{label}]", text)
    return text


def contains_phi(text: str) -> bool:
    return any(p.search(text or "") for _, p in _PATTERNS)
