"""API-level tests for the dashboard and instance routes.

Settings are overridden so tests always use fake adapters, regardless of
any .env or environment variables present on the machine.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.config import settings
from app.main import app
from app.models import S3Bucket


@pytest.fixture(autouse=True)
def _force_fake_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure every test in this module uses offline fake adapters."""
    monkeypatch.setattr(settings, "aws_mode", False)
    monkeypatch.setattr(settings, "aws_region", "us-east-1")


client = TestClient(app)


def test_homepage_lists_services_without_resource_details() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert "CloudSage AI-powered cost optimizer" in response.text
    assert "EC2" in response.text
    assert "S3" in response.text
    assert "api-server" not in response.text


def test_ec2_service_page_lists_fake_instances() -> None:
    response = client.get("/services/ec2")

    assert response.status_code == 200
    assert "api-server" in response.text
    assert "worker-server" in response.text


def test_s3_service_page_shows_empty_state_without_seeded_buckets() -> None:
    response = client.get("/services/s3")

    assert response.status_code == 200
    assert "There are no running resources currently." in response.text
    assert "cloudsage-logs" not in response.text


def test_s3_workflow_analyze_approve_diff_and_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    bucket = S3Bucket(name="demo-bucket", region="us-east-1", lifecycle_rules=0, public_access_blocked=True, encryption="configured", versioning="Enabled")

    class BucketClient:
        def list_buckets(self):
            return [bucket]

        def get_bucket(self, name):
            return bucket if name == bucket.name else None

    monkeypatch.setattr(main_module, "_get_s3_client", lambda: BucketClient())
    monkeypatch.setattr(main_module, "_terraform_s3_resource_for", lambda _: type("S3Resource", (), {"address": "aws_s3_bucket.demo"})())
    monkeypatch.setattr(settings, "aws_mode", False)

    analyzed = client.post("/s3/buckets/demo-bucket/analyze")
    assert analyzed.status_code == 200
    assert "S3 governance recommendation" in analyzed.text
    assert "lifecycle" in analyzed.text.lower()

    approved = client.post("/s3/buckets/demo-bucket/recommendation/approve", headers={"X-User": "test-user"})
    assert approved.status_code == 200
    assert "Approved" in approved.text

    diff = client.post("/s3/buckets/demo-bucket/terraform/diff")
    assert diff.status_code == 200
    assert "aws_s3_bucket.demo" in diff.text

    planned = client.post("/s3/buckets/demo-bucket/terraform/plan")
    assert planned.status_code == 200
    assert "Offline S3 plan" in planned.text


def test_instance_detail() -> None:
    response = client.get("/instances/i-0123456789abcdef0")

    assert response.status_code == 200
    assert "t3.large" in response.text


def test_instance_detail_shows_metrics() -> None:
    response = client.get("/instances/i-0123456789abcdef0")

    assert response.status_code == 200
    # Metric cards should appear for the running instance.
    assert "CPU utilisation" in response.text
    assert "Network in" in response.text


def test_unknown_instance_returns_not_found() -> None:
    response = client.get("/instances/i-does-not-exist")

    assert response.status_code == 404


def test_instance_list_partial() -> None:
    response = client.get("/instances")

    assert response.status_code == 200
    assert "Refresh instances" not in response.text
    assert "api-server" in response.text


def test_instance_detail_shows_analysis_result() -> None:
    response = client.get("/instances/i-0123456789abcdef0")

    assert response.status_code == 200
    assert "Rightsizing analysis" in response.text
    assert "Fact checks &amp; safety gates" in response.text or "Fact checks & safety gates" in response.text


def test_ec2_service_page_shows_estimated_spend() -> None:
    response = client.get("/services/ec2")

    assert response.status_code == 200
    assert "Est. Monthly Spend" in response.text
    assert "/mo" in response.text or "/h" in response.text


def test_instance_detail_shows_cost_and_savings() -> None:
    response = client.get("/instances/i-0123456789abcdef0")

    assert response.status_code == 200
    assert "Cost &amp; prospective savings" in response.text or "Cost & prospective savings" in response.text
    assert "Downsizing options" in response.text
    assert "Est. Monthly Spend" in response.text
