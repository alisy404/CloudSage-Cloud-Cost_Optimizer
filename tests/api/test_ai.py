from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import _plans, _recommendations, app


@pytest.fixture(autouse=True)
def _force_fake_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "aws_mode", False)
    monkeypatch.setattr(settings, "aws_region", "us-east-1")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(settings, "terraform_apply_enabled", False)
    _recommendations.clear()
    _plans.clear()


client = TestClient(app)


def test_analyze_candidate_returns_recommendation_ui() -> None:
    response = client.post("/instances/i-0123456789abcdef0/analyze")

    assert response.status_code == 200
    assert "AI recommendation" not in response.text
    assert "Recommendation" in response.text
    assert "Current configuration" in response.text
    assert "Proposed configuration" in response.text
    assert "Required validation" in response.text


def test_analyze_non_candidate_is_safe() -> None:
    response = client.post("/instances/i-0fedcba9876543210/analyze")

    assert response.status_code == 200
    assert "AI analysis unavailable" in response.text
    assert "deterministic candidate" in response.text


def test_analyze_unknown_instance_returns_not_found() -> None:
    response = client.post("/instances/i-does-not-exist/analyze")

    assert response.status_code == 404


def test_approval_records_workflow_state_and_actor() -> None:
    client.post("/instances/i-0123456789abcdef0/analyze")

    response = client.post(
        "/instances/i-0123456789abcdef0/recommendation/approve",
        headers={"X-User": "bob"},
    )

    assert response.status_code == 200
    assert "Approved by bob" in response.text
    assert _recommendations["i-0123456789abcdef0"]["status"] == "approved"


def test_rejection_is_terminal_and_blocks_repeat_decision() -> None:
    client.post("/instances/i-0123456789abcdef0/analyze")
    rejected = client.post("/instances/i-0123456789abcdef0/recommendation/reject")

    assert rejected.status_code == 200
    assert "Rejected by local-user" in rejected.text
    assert "Terraform changes are blocked" in rejected.text

    repeated = client.post("/instances/i-0123456789abcdef0/recommendation/approve")
    assert repeated.status_code == 200
    assert "Rejected by local-user" in repeated.text
    assert _recommendations["i-0123456789abcdef0"]["status"] == "rejected"


def test_terraform_diff_requires_approval_and_is_review_only() -> None:
    client.post("/instances/i-0123456789abcdef0/analyze")
    before = client.post("/instances/i-0123456789abcdef0/terraform/diff")
    assert "requires an approved recommendation" in before.text

    client.post("/instances/i-0123456789abcdef0/recommendation/approve")
    after = client.post("/instances/i-0123456789abcdef0/terraform/diff")
    assert after.status_code == 200
    assert "Review-only Terraform diff" in after.text
    assert "aws_instance.api_server" in after.text
    assert "no apply executed" in after.text


def test_plan_requires_recommendation_approval_and_apply_stays_disabled() -> None:
    client.post("/instances/i-0123456789abcdef0/analyze")
    not_approved = client.post("/instances/i-0123456789abcdef0/terraform/plan")
    assert "requires recommendation approval" in not_approved.text

    client.post("/instances/i-0123456789abcdef0/recommendation/approve")
    plan = client.post("/instances/i-0123456789abcdef0/terraform/plan")
    assert plan.status_code == 200
    assert "add=0, change=1, destroy=0" in plan.text

    not_approved_plan = client.post("/instances/i-0123456789abcdef0/terraform/apply")
    assert "requires plan approval" in not_approved_plan.text

    client.post("/instances/i-0123456789abcdef0/terraform/plan/approve")
    disabled_apply = client.post("/instances/i-0123456789abcdef0/terraform/apply")
    assert "disabled by safety policy" in disabled_apply.text

    # The UI must expose the apply state after plan approval, even though the
    # action remains disabled by default.
    approved_plan = client.post("/instances/i-0123456789abcdef0/terraform/plan")
    assert "Apply Terraform plan (disabled)" not in approved_plan.text
    approved_plan = client.post("/instances/i-0123456789abcdef0/terraform/plan/approve")
    assert "Apply Terraform plan (disabled)" in approved_plan.text
