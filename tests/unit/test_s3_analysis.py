from datetime import UTC, datetime

from app.analysis.s3 import analyze_bucket
from app.models import S3Bucket


def _bucket(**overrides) -> S3Bucket:
    values = {
        "name": "example-bucket",
        "region": "us-east-1",
        "creation_date": datetime(2026, 1, 1, tzinfo=UTC),
        "versioning": "Enabled",
        "lifecycle_rules": 0,
        "public_access_blocked": True,
        "encryption": "configured",
    }
    values.update(overrides)
    return S3Bucket(**values)


def test_recommends_lifecycle_when_no_rules_exist() -> None:
    result = analyze_bucket(_bucket())

    assert result.decision == "recommend"
    assert result.proposed_change == "Lifecycle policy"
    assert result.proposed_value == "enabled"


def test_rejects_when_all_governance_checks_pass() -> None:
    result = analyze_bucket(_bucket(lifecycle_rules=2))

    assert result.decision == "reject"
    assert result.proposed_change is None
    assert all(fact.passed for fact in result.facts)
