from kafka_a2a.report_contract import (
    REPORT_SCHEMA_VERSION,
    REPORT_TYPE_CROSS_DOMAIN_REVIEW,
    build_cross_domain_report_metadata,
    validate_report_metadata,
)


def test_report_metadata_is_versioned_and_bounded() -> None:
    report = build_cross_domain_report_metadata(
        coverage_status="partial",
        sources_attempted=4,
        sources_available=2,
        unavailable_sources=["inventory", "inventory"],
        sections=["Sales", "Inventory", "Sales"],
    )

    assert report == {
        "schema_version": REPORT_SCHEMA_VERSION,
        "type": REPORT_TYPE_CROSS_DOMAIN_REVIEW,
        "status": "partial",
        "sources_attempted": 4,
        "sources_available": 2,
        "sections": ["Sales", "Inventory"],
        "unavailable_sections": ["inventory"],
    }
    assert validate_report_metadata(report) == {"valid": True, "reason": None}


def test_report_metadata_rejects_invalid_source_counts() -> None:
    result = validate_report_metadata(
        {
            "schema_version": REPORT_SCHEMA_VERSION,
            "type": REPORT_TYPE_CROSS_DOMAIN_REVIEW,
            "status": "complete",
            "sources_attempted": 1,
            "sources_available": 2,
            "sections": [],
            "unavailable_sections": [],
        }
    )

    assert result["valid"] is False


def test_report_metadata_rejects_status_count_mismatch() -> None:
    report = build_cross_domain_report_metadata(
        coverage_status="complete",
        sources_attempted=2,
        sources_available=1,
        sections=["Sales"],
    )

    assert validate_report_metadata(report) == {
        "valid": False,
        "reason": "Complete reports must have every attempted source available.",
    }
