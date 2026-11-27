"""Versioned metadata for cross-domain analyst reports.

The report envelope is intentionally small. Domain insight builders continue to
own their widgets; this module gives clients a stable way to understand report
coverage, provenance, and whether a result is safe to summarize as complete.
"""

from __future__ import annotations

from typing import Any, Iterable


REPORT_SCHEMA_VERSION = 1
REPORT_TYPE_CROSS_DOMAIN_REVIEW = "cross_domain_business_review"
REPORT_STATUSES = frozenset({"complete", "partial", "unavailable"})


def build_cross_domain_report_metadata(
    *,
    coverage_status: str,
    sources_attempted: int,
    sources_available: int,
    unavailable_sources: Iterable[str] = (),
    sections: Iterable[str] = (),
) -> dict[str, Any]:
    """Build the stable metadata clients use to render a report header."""

    status = str(coverage_status or "unavailable").strip().lower()
    if status not in REPORT_STATUSES:
        status = "unavailable"
    attempted = max(0, int(sources_attempted))
    available = max(0, min(int(sources_available), attempted))
    unavailable = list(dict.fromkeys(str(item).strip() for item in unavailable_sources if str(item).strip()))
    section_names = list(dict.fromkeys(str(item).strip() for item in sections if str(item).strip()))
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "type": REPORT_TYPE_CROSS_DOMAIN_REVIEW,
        "status": status,
        "sources_attempted": attempted,
        "sources_available": available,
        "sections": section_names,
        "unavailable_sections": unavailable,
    }


def validate_report_metadata(value: Any) -> dict[str, Any]:
    """Return a bounded validation result for a report metadata object."""

    if not isinstance(value, dict):
        return {"valid": False, "reason": "Report metadata must be an object."}
    if value.get("schema_version") != REPORT_SCHEMA_VERSION:
        return {"valid": False, "reason": "Unsupported report schema version."}
    if value.get("type") != REPORT_TYPE_CROSS_DOMAIN_REVIEW:
        return {"valid": False, "reason": "Unsupported report type."}
    if value.get("status") not in REPORT_STATUSES:
        return {"valid": False, "reason": "Invalid report coverage status."}
    attempted = value.get("sources_attempted")
    available = value.get("sources_available")
    if not isinstance(attempted, int) or not isinstance(available, int) or attempted < 0 or available < 0 or available > attempted:
        return {"valid": False, "reason": "Invalid report source counts."}
    status = value.get("status")
    if status == "complete" and available != attempted:
        return {"valid": False, "reason": "Complete reports must have every attempted source available."}
    if status == "partial" and not (0 < available < attempted):
        return {"valid": False, "reason": "Partial reports must have both available and unavailable sources."}
    if status == "unavailable" and available != 0:
        return {"valid": False, "reason": "Unavailable reports cannot have available sources."}
    if not isinstance(value.get("sections"), list) or not all(isinstance(item, str) for item in value["sections"]):
        return {"valid": False, "reason": "Report sections must be strings."}
    if not isinstance(value.get("unavailable_sections"), list) or not all(
        isinstance(item, str) for item in value["unavailable_sections"]
    ):
        return {"valid": False, "reason": "Unavailable report sections must be strings."}
    return {"valid": True, "reason": None}
