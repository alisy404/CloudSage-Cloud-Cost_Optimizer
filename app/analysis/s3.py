"""Deterministic governance analysis for one S3 bucket."""
from __future__ import annotations

from dataclasses import dataclass

from app.models import S3Bucket


@dataclass(frozen=True)
class S3Fact:
    label: str
    observed: str
    passed: bool
    guidance: str


@dataclass(frozen=True)
class S3Analysis:
    bucket_name: str
    decision: str
    risk: str
    confidence: int
    facts: tuple[S3Fact, ...]
    proposed_change: str | None
    current_value: str | None
    proposed_value: str | None
    reasoning: tuple[str, ...]
    required_validation: tuple[str, ...]


def analyze_bucket(bucket: S3Bucket) -> S3Analysis:
    """Evaluate safe, observable S3 governance improvements.

    This is deliberately review-only. It never calls AWS and never edits files.
    """
    facts = (
        S3Fact(
            "Lifecycle policy",
            f"{bucket.lifecycle_rules} rule(s)",
            bucket.lifecycle_rules > 0,
            "Add lifecycle transitions and expiration after confirming retention needs.",
        ),
        S3Fact(
            "Public access",
            "Blocked" if bucket.public_access_blocked is True else "Not confirmed",
            bucket.public_access_blocked is True,
            "Confirm all public access block settings before changing bucket exposure.",
        ),
        S3Fact(
            "Default encryption",
            bucket.encryption,
            bucket.encryption != "unknown",
            "Configure default encryption and confirm the required KMS key policy.",
        ),
        S3Fact(
            "Versioning",
            bucket.versioning,
            bucket.versioning in {"Enabled", "Suspended"},
            "Confirm recovery requirements before enabling or suspending versioning.",
        ),
    )
    missing = next((fact for fact in facts if not fact.passed), None)
    if missing is None:
        return S3Analysis(
            bucket.name, "reject", "low", 90, facts, None, None, None,
            ("The deterministic checks found no immediate governance gap.",),
            ("Review data-retention and access requirements before making changes.",),
        )
    return S3Analysis(
        bucket.name,
        "recommend",
        "medium",
        80,
        facts,
        missing.label,
        missing.observed,
        "configured" if missing.label == "Default encryption" else "enabled",
        (f"The deterministic checks found a review item in {missing.label.lower()}.", missing.guidance),
        ("Confirm application, retention, and security requirements before applying this change.",),
    )
