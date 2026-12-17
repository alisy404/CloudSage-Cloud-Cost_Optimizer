import re
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.ai.provider import (
    FakeLLMProvider,
    LLMProvider,
    LLMProviderError,
    OpenAICompatibleProvider,
)
from app.ai.service import analyze_optimization, analyze_s3_optimization
from app.analysis.candidate import evaluate as evaluate_candidate
from app.analysis.s3 import analyze_bucket
from app.analysis.savings import calculate_savings
from app.aws.cloudwatch import (
    BotoCloudWatchAdapter,
    CloudWatchClient,
    FakeCloudWatchAdapter,
)
from app.aws.ec2 import BotoEC2Adapter, EC2Client, FakeEC2Adapter
from app.aws.pricing import get_instance_pricing
from app.aws.s3 import BotoS3Adapter, FakeS3Adapter, S3Client
from app.config import settings
from app.terraform.diff import (
    TerraformDiffError,
    generate_instance_type_diff,
    generate_s3_setting_diff,
    update_instance_type_file,
)
from app.terraform.discovery import (
    TerraformDiscoveryError,
    discover_ec2_resources,
    discover_s3_resources,
)
from app.terraform.workflow import (
    PlanSummary,
    TerraformWorkflowError,
    apply_saved_plan,
    create_saved_plan,
    require_apply_enabled,
)

app = FastAPI(title="CloudSage", version="0.3.0")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
app.mount(
    "/static",
    StaticFiles(directory=Path(__file__).parent / "static"),
    name="static",
)

# Stage 7 local workflow store. This is intentionally in-memory until the
# persistence stage; one current recommendation is retained per EC2 instance.
_recommendations: dict[str, dict] = {}
_plans: dict[str, dict] = {}
_s3_recommendations: dict[str, dict] = {}
_s3_plans: dict[str, dict] = {}

# Demo fallback mapping; real resources are resolved from local Terraform state.
_terraform_mappings = {
    "i-0123456789abcdef0": "aws_instance.api_server",
}
_terraform_dir = Path(__file__).parent.parent / "aws"
# Keep the route constrained while allowing the readable fake IDs used by
# offline tests and local UI development.
_INSTANCE_ID_RE = re.compile(r"^i-[A-Za-z0-9-]{1,40}$")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Add browser hardening headers without changing the read-only workflow."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' https://unpkg.com; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'"
    )
    if settings.app_env.lower() == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


def _validate_instance_id(instance_id: str) -> None:
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise HTTPException(status_code=400, detail="Invalid EC2 instance ID")


# ---------------------------------------------------------------------------
# Adapter factories
# ---------------------------------------------------------------------------


def _get_ec2_client() -> EC2Client:
    """Return the real boto3 adapter when AWS_MODE=true, otherwise the fake."""
    if settings.aws_mode:
        return BotoEC2Adapter(region=settings.aws_region)
    return FakeEC2Adapter()


def _get_cloudwatch_client() -> CloudWatchClient:
    """Return the real CloudWatch adapter when AWS_MODE=true, otherwise fake."""
    if settings.aws_mode:
        return BotoCloudWatchAdapter(region=settings.aws_region)
    return FakeCloudWatchAdapter()


def _get_s3_client() -> S3Client:
    return BotoS3Adapter(region=settings.aws_region) if settings.aws_mode else FakeS3Adapter()


def _get_llm_provider() -> LLMProvider:
    """Use the configured single provider, or the offline provider locally."""
    if settings.llm_provider and settings.llm_provider.lower() != "fake":
        return OpenAICompatibleProvider(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            timeout=settings.llm_timeout_seconds,
        )
    return FakeLLMProvider()


def _terraform_resource_for(instance_id: str):
    """Resolve an EC2 instance to its local Terraform state resource."""
    try:
        resources = discover_ec2_resources(_terraform_dir)
    except TerraformDiscoveryError:
        resources = []
    resource = next((item for item in resources if item.instance_id == instance_id), None)
    if resource:
        return resource
    # Keep the offline demo workflow working without a Terraform checkout.
    address = _terraform_mappings.get(instance_id)
    return type("TerraformResourceFallback", (), {"address": address})() if address else None


def _terraform_s3_resource_for(bucket_name: str):
    try:
        return next((item for item in discover_s3_resources(_terraform_dir) if item.bucket_name == bucket_name), None)
    except TerraformDiscoveryError:
        return None


# ---------------------------------------------------------------------------
# Shared template context
# ---------------------------------------------------------------------------


def _base_context() -> dict:
    """Common template context injected into every page."""
    return {
        "settings_aws_mode": settings.aws_mode,
        "settings_region": settings.aws_region,
        "terraform_apply_enabled": settings.terraform_apply_enabled,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _enrich_instances_with_pricing(instances: list) -> list[dict]:
    enriched = []
    for inst in instances:
        d = inst.model_dump()
        pricing = get_instance_pricing(inst.type, region=inst.region)
        d["monthly_cost"] = f"${pricing.monthly_rate_usd:.2f}" if pricing else "—"
        d["hourly_cost"] = f"${pricing.hourly_rate_usd:.4f}" if pricing else "—"
        enriched.append(d)
    return enriched


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={**_base_context(), "services": [
            {"key": "ec2", "name": "EC2", "description": "Compute instances and rightsizing", "status": "Ready"},
            {"key": "s3", "name": "S3", "description": "Buckets, lifecycle, and storage waste", "status": "New"},
            {"key": "ebs", "name": "EBS", "description": "Volumes and snapshots", "status": "Planned"},
            {"key": "eip", "name": "Elastic IP", "description": "Unassociated address waste", "status": "Planned"},
            {"key": "rds", "name": "RDS", "description": "Database utilization and sizing", "status": "Planned"},
        ]},
    )


@app.get("/services/{service}", response_class=HTMLResponse)
def service_dashboard(request: Request, service: str) -> HTMLResponse:
    if service == "ec2":
        try:
            instances = _get_ec2_client().list_instances()
        except RuntimeError as exc:
            return templates.TemplateResponse(request=request, name="ec2.html", context={**_base_context(), "instances": [], "error": str(exc)})
        return templates.TemplateResponse(request=request, name="ec2.html", context={**_base_context(), "instances": _enrich_instances_with_pricing(instances)})
    if service != "s3":
        raise HTTPException(status_code=404, detail="Service optimizer is not available yet")
    try:
        buckets = _get_s3_client().list_buckets()
    except RuntimeError as exc:
        return templates.TemplateResponse(request=request, name="s3.html", context={**_base_context(), "buckets": [], "error": str(exc)})
    return templates.TemplateResponse(request=request, name="s3.html", context={**_base_context(), "buckets": buckets})


@app.get("/s3/buckets/{bucket_name}", response_class=HTMLResponse)
def s3_bucket_detail(request: Request, bucket_name: str) -> HTMLResponse:
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket_name):
        raise HTTPException(status_code=400, detail="Invalid S3 bucket name")
    try:
        bucket = _get_s3_client().get_bucket(bucket_name)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if bucket is None:
        raise HTTPException(status_code=404, detail="S3 bucket not found")
    facts = [
        {"label": "Lifecycle policy", "observed": f"{bucket.lifecycle_rules} rule(s)", "passed": bucket.lifecycle_rules > 0, "note": "Add lifecycle rules for retention and storage-class transitions."},
        {"label": "Public access", "observed": "Blocked" if bucket.public_access_blocked else "Review required", "passed": bucket.public_access_blocked is True, "note": "Confirm public access is intentional."},
        {"label": "Encryption", "observed": bucket.encryption, "passed": bucket.encryption != "unknown", "note": "Configure default encryption if not confirmed."},
    ]
    analysis = analyze_bucket(bucket)
    return templates.TemplateResponse(
        request=request,
        name="s3_bucket.html",
        context={**_base_context(), "bucket": bucket, "facts": facts, "analysis": analysis},
    )


def _s3_bucket_or_404(bucket_name: str):
    bucket = _get_s3_client().get_bucket(bucket_name)
    if bucket is None:
        raise HTTPException(status_code=404, detail="S3 bucket not found")
    return bucket


@app.post("/s3/buckets/{bucket_name}/analyze", response_class=HTMLResponse)
def analyze_s3_bucket(request: Request, bucket_name: str) -> HTMLResponse:
    bucket = _s3_bucket_or_404(bucket_name)
    analysis = analyze_bucket(bucket)
    provider_error = None
    provider = _get_llm_provider()
    try:
        _, recommendation = analyze_s3_optimization(bucket, analysis, provider=provider)
    except (LLMProviderError, ValueError) as exc:
        provider_error = str(exc)
        _, recommendation = analyze_s3_optimization(bucket, analysis, provider=FakeLLMProvider())
    record = _s3_recommendations.get(bucket_name)
    if not record or record["version"] != recommendation.model_dump_json():
        record = {"recommendation": recommendation.model_dump(), "status": "pending", "actor": None, "version": recommendation.model_dump_json()}
        _s3_recommendations[bucket_name] = record
    return templates.TemplateResponse(request=request, name="partials/s3_recommendation.html", context={"bucket": bucket, "recommendation": record["recommendation"], "provider_name": provider.provider_name, "provider_error": provider_error, "workflow_status": record["status"], "bucket_name": bucket_name})


def _update_s3_recommendation(request: Request, bucket_name: str, status: str) -> HTMLResponse:
    record = _s3_recommendations.get(bucket_name)
    if not record:
        raise HTTPException(status_code=404, detail="Analyze the S3 bucket first")
    record["status"] = status
    record["actor"] = request.headers.get("X-User", "local-user")
    return templates.TemplateResponse(request=request, name="partials/s3_recommendation.html", context={"recommendation": record["recommendation"], "workflow_status": status, "workflow_actor": record["actor"], "bucket_name": bucket_name})


@app.post("/s3/buckets/{bucket_name}/recommendation/{status}", response_class=HTMLResponse)
def s3_recommendation_decision(request: Request, bucket_name: str, status: str) -> HTMLResponse:
    if status not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="Invalid S3 recommendation decision")
    return _update_s3_recommendation(request, bucket_name, "approved" if status == "approve" else "rejected")


@app.post("/s3/buckets/{bucket_name}/terraform/diff", response_class=HTMLResponse)
def s3_terraform_diff(request: Request, bucket_name: str) -> HTMLResponse:
    record = _s3_recommendations.get(bucket_name)
    if not record:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": "Analyze and approve the S3 recommendation first"})
    recommendation = record["recommendation"]
    resource = _terraform_s3_resource_for(bucket_name)
    resource_address = resource.address if resource else None
    try:
        diff = generate_s3_setting_diff(bucket_name=bucket_name, current_value=recommendation["current_configuration"]["value"], proposed_value=recommendation["recommended_configuration"]["value"], resource_address=resource_address, approved=record["status"] == "approved")
    except TerraformDiffError as exc:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": str(exc)})
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_diff": diff, "terraform_url_prefix": f"/s3/buckets/{bucket_name}/terraform"})


@app.post("/s3/buckets/{bucket_name}/terraform/plan", response_class=HTMLResponse)
def s3_terraform_plan(request: Request, bucket_name: str) -> HTMLResponse:
    record = _s3_recommendations.get(bucket_name)
    if not record or record["status"] != "approved":
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": "S3 Terraform plan requires recommendation approval"})
    resource = _terraform_s3_resource_for(bucket_name)
    address = resource.address if resource else None
    try:
        if not address:
            raise TerraformWorkflowError("S3 Terraform mapping is not present in local state; plan was blocked safely")
        plan_path = _terraform_dir / f"cloudsage-s3-{bucket_name}.tfplan"
        summary = create_saved_plan(_terraform_dir, plan_path, address) if settings.aws_mode else PlanSummary(0, 1, 0, (address,), "Offline S3 plan: 0 to add, 1 to change, 0 to destroy.")
        _s3_plans[bucket_name] = {"status": "pending", "summary": summary, "path": plan_path}
    except TerraformWorkflowError as exc:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": str(exc)})
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_plan": summary, "plan_status": "pending", "plan_instance_id": bucket_name, "terraform_url_prefix": f"/s3/buckets/{bucket_name}/terraform", "terraform_apply_enabled": settings.terraform_apply_enabled})


@app.post("/s3/buckets/{bucket_name}/terraform/plan/approve", response_class=HTMLResponse)
def approve_s3_terraform_plan(request: Request, bucket_name: str) -> HTMLResponse:
    plan = _s3_plans.get(bucket_name)
    if not plan:
        raise HTTPException(status_code=404, detail="S3 Terraform plan not found")
    plan["status"] = "approved"
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_plan": plan["summary"], "plan_status": "approved", "plan_instance_id": bucket_name, "terraform_url_prefix": f"/s3/buckets/{bucket_name}/terraform", "terraform_apply_enabled": settings.terraform_apply_enabled})


@app.post("/s3/buckets/{bucket_name}/terraform/apply", response_class=HTMLResponse)
def apply_s3_terraform_plan(request: Request, bucket_name: str) -> HTMLResponse:
    plan = _s3_plans.get(bucket_name)
    try:
        if not plan or plan["status"] != "approved":
            raise TerraformWorkflowError("S3 Terraform apply requires plan approval")
        require_apply_enabled(settings.terraform_apply_enabled)
        if settings.aws_mode:
            apply_saved_plan(_terraform_dir, plan["path"])
        plan["status"] = "applied"
    except TerraformWorkflowError as exc:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": str(exc)})
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_success": "S3 Terraform plan applied in offline mode."})


@app.post("/s3/buckets/{bucket_name}/terraform/plan/abort", response_class=HTMLResponse)
def abort_s3_terraform_plan(request: Request, bucket_name: str) -> HTMLResponse:
    if bucket_name in _s3_plans:
        _s3_plans[bucket_name]["status"] = "aborted"
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_success": "S3 apply aborted. No AWS changes were made."})


@app.get("/instances", response_class=HTMLResponse)
def instance_list(request: Request) -> HTMLResponse:
    client = _get_ec2_client()
    try:
        instances = client.list_instances()
    except RuntimeError as exc:
        return templates.TemplateResponse(
            request=request,
            name="partials/instance_list.html",
            context={**_base_context(), "instances": [], "error": str(exc)},
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/instance_list.html",
        context={**_base_context(), "instances": _enrich_instances_with_pricing(instances)},
    )


@app.get("/instances/{instance_id}", response_class=HTMLResponse)
def instance_detail(request: Request, instance_id: str) -> HTMLResponse:
    _validate_instance_id(instance_id)
    ec2 = _get_ec2_client()
    cw = _get_cloudwatch_client()

    # Fetch instance — 404 if not found, 502 on AWS error.
    try:
        instance = ec2.get_instance(instance_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if instance is None:
        raise HTTPException(status_code=404, detail="Instance not found")

    # Fetch metrics — surface error in UI rather than crashing the page.
    metrics = None
    metrics_error: str | None = None
    try:
        metrics = cw.get_instance_metrics(
            instance_id=instance_id,
            window_days=settings.cloudwatch_window_days,
            window_minutes=settings.cloudwatch_window_minutes or None,
            period_seconds=settings.cloudwatch_period_seconds,
        )
    except RuntimeError as exc:
        metrics_error = str(exc)

    # Deterministic candidate evaluation (Stage 4).
    candidate_result = None
    if metrics is not None:
        candidate_result = evaluate_candidate(
            instance=instance,
            metrics=metrics,
            cpu_avg_threshold=settings.analysis_cpu_avg_threshold,
            cpu_p95_threshold=settings.analysis_cpu_p95_threshold,
            cpu_max_threshold=settings.analysis_cpu_max_threshold,
            allow_short_window=settings.analysis_allow_short_window,
        )

    # Deterministic savings and cost calculations (Stage 5).
    savings = calculate_savings(instance=instance, candidate_result=candidate_result)

    return templates.TemplateResponse(
        request=request,
        name="instance.html",
        context={
            **_base_context(),
            "instance": instance.model_dump(),
            "metrics": metrics.model_dump() if metrics else None,
            "metrics_error": metrics_error,
            "window_days": settings.cloudwatch_window_days,
            "window_minutes": settings.cloudwatch_window_minutes or None,
            "candidate_result": candidate_result.model_dump() if candidate_result else None,
            "savings": savings.model_dump(),
        },
    )


@app.post("/instances/{instance_id}/analyze", response_class=HTMLResponse)
def analyze_instance(request: Request, instance_id: str) -> HTMLResponse:
    """Run Stage 6 AI analysis and return the recommendation UI partial."""
    _validate_instance_id(instance_id)
    ec2 = _get_ec2_client()
    cw = _get_cloudwatch_client()

    try:
        instance = ec2.get_instance(instance_id)
    except RuntimeError as exc:
        return templates.TemplateResponse(
            request=request,
            name="partials/recommendation.html",
            context={"analysis_error": str(exc)},
        )
    if instance is None:
        raise HTTPException(status_code=404, detail="Instance not found")

    try:
        metrics = cw.get_instance_metrics(
            instance_id=instance_id,
            window_days=settings.cloudwatch_window_days,
            window_minutes=settings.cloudwatch_window_minutes or None,
            period_seconds=settings.cloudwatch_period_seconds,
        )
    except RuntimeError as exc:
        return templates.TemplateResponse(
            request=request,
            name="partials/recommendation.html",
            context={"analysis_error": str(exc)},
        )

    candidate = evaluate_candidate(
        instance=instance,
        metrics=metrics,
        cpu_avg_threshold=settings.analysis_cpu_avg_threshold,
        cpu_p95_threshold=settings.analysis_cpu_p95_threshold,
        cpu_max_threshold=settings.analysis_cpu_max_threshold,
        allow_short_window=settings.analysis_allow_short_window,
    )
    savings = calculate_savings(instance=instance, candidate_result=candidate)

    provider_error: str | None = None
    provider_name = _get_llm_provider().provider_name
    try:
        _, recommendation = analyze_optimization(
            instance=instance,
            metrics=metrics,
            candidate=candidate,
            savings=savings,
            provider=_get_llm_provider(),
        )
    except LLMProviderError as exc:
        # Keep the real AWS evidence useful when the external model is
        # temporarily unavailable. This fallback does not call AWS or make
        # changes; it produces a clearly labelled deterministic recommendation.
        provider_error = str(exc)
        _, recommendation = analyze_optimization(
            instance=instance,
            metrics=metrics,
            candidate=candidate,
            savings=savings,
            provider=FakeLLMProvider(),
        )
        provider_name = "deterministic fallback"
    except (ValueError, RuntimeError) as exc:
        return templates.TemplateResponse(
            request=request,
            name="partials/recommendation.html",
            context={
                "analysis_error": str(exc),
                "candidate_result": candidate.model_dump(),
            },
        )

    recommendation_record = _recommendations.get(instance_id)
    if recommendation_record and recommendation_record["version"] == recommendation.model_dump_json():
        recommendation_id = recommendation_record["id"]
        workflow_status = recommendation_record["status"]
        created_at = recommendation_record["created_at"]
    else:
        recommendation_id = f"rec-{instance_id}"
        workflow_status = "pending"
        created_at = datetime.now(UTC).isoformat()
        _recommendations[instance_id] = {
            "id": recommendation_id,
            "instance_id": instance_id,
            "recommendation": recommendation.model_dump(),
            "version": recommendation.model_dump_json(),
            "status": workflow_status,
            "actor": None,
            "decided_at": None,
            "created_at": created_at,
        }

    return templates.TemplateResponse(
        request=request,
        name="partials/recommendation.html",
        context={
            "recommendation": recommendation.model_dump(),
            "instance_id": instance_id,
            "provider_name": provider_name,
            "provider_error": provider_error,
            "recommendation_id": recommendation_id,
            "workflow_status": workflow_status,
            "workflow_actor": recommendation_record["actor"] if recommendation_record else None,
            "workflow_decided_at": recommendation_record["decided_at"] if recommendation_record else None,
        },
    )


def _update_recommendation(request: Request, instance_id: str, status: str) -> HTMLResponse:
    _validate_instance_id(instance_id)
    record = _recommendations.get(instance_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Recommendation not found; analyze the instance first")
    if record["status"] != "pending":
        return templates.TemplateResponse(
            request=request,
            name="partials/recommendation.html",
            context={
                "recommendation": record["recommendation"],
                "provider_name": "stored recommendation",
                "recommendation_id": record["id"],
                "workflow_status": record["status"],
                "workflow_actor": record["actor"],
                "workflow_decided_at": record["decided_at"],
                "instance_id": instance_id,
            },
        )

    actor = request.headers.get("X-User", "local-user")
    record["status"] = status
    record["actor"] = actor
    record["decided_at"] = datetime.now(UTC).isoformat()
    file_change: str | None = None
    file_change_error: str | None = None
    if status == "approved":
        try:
            resource = _terraform_resource_for(instance_id)
            if not resource or "." not in resource.address:
                raise TerraformDiffError("Terraform resource mapping is missing or ambiguous")
            recommendation = record["recommendation"]
            current = recommendation["current_configuration"]["instance_type"]
            proposed = recommendation["recommended_configuration"]["instance_type"]
            backup = update_instance_type_file(
                terraform_file=_terraform_dir / "main.tf",
                resource_name=resource.address.rsplit(".", 1)[1],
                current_type=current,
                proposed_type=proposed,
            )
            file_change = (
                f"main.tf updated: instance_type {current} -> {proposed}. "
                f"Backup created at {backup.name}. Review the file before running Terraform."
            )
        except (TerraformDiffError, OSError) as exc:
            file_change_error = f"Approval recorded, but the local Terraform file was not changed: {exc}"
    return templates.TemplateResponse(
        request=request,
        name="partials/recommendation.html",
        context={
            "recommendation": record["recommendation"],
            "provider_name": "stored recommendation",
            "recommendation_id": record["id"],
            "workflow_status": record["status"],
            "workflow_actor": record["actor"],
            "workflow_decided_at": record["decided_at"],
            "instance_id": instance_id,
            "file_change": file_change,
            "file_change_error": file_change_error,
        },
    )


@app.post("/instances/{instance_id}/recommendation/approve", response_class=HTMLResponse)
def approve_recommendation(request: Request, instance_id: str) -> HTMLResponse:
    return _update_recommendation(request, instance_id, "approved")


@app.post("/instances/{instance_id}/recommendation/reject", response_class=HTMLResponse)
def reject_recommendation(request: Request, instance_id: str) -> HTMLResponse:
    return _update_recommendation(request, instance_id, "rejected")


@app.post("/instances/{instance_id}/terraform/diff", response_class=HTMLResponse)
def terraform_diff(request: Request, instance_id: str) -> HTMLResponse:
    """Return a review-only Terraform diff for an approved recommendation."""
    _validate_instance_id(instance_id)
    record = _recommendations.get(instance_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Recommendation not found; analyze the instance first")
    try:
        recommendation = record["recommendation"]
        proposed = recommendation.get("recommended_configuration", {}).get("instance_type")
        resource = _terraform_resource_for(instance_id)
        diff = generate_instance_type_diff(
            instance_id=instance_id,
            current_type=recommendation.get("current_configuration", {}).get("instance_type", ""),
            proposed_type=proposed or "",
            resource_address=resource.address if resource else None,
            approved=record["status"] == "approved",
        )
    except TerraformDiffError as exc:
        return templates.TemplateResponse(
            request=request,
            name="partials/terraform_diff.html",
            context={"terraform_error": str(exc), "terraform_apply_enabled": settings.terraform_apply_enabled},
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/terraform_diff.html",
        context={"terraform_diff": diff},
    )


@app.post("/instances/{instance_id}/terraform/plan", response_class=HTMLResponse)
def terraform_plan(request: Request, instance_id: str) -> HTMLResponse:
    _validate_instance_id(instance_id)
    record = _recommendations.get(instance_id)
    if not record or record["status"] != "approved":
        return templates.TemplateResponse(
            request=request,
            name="partials/terraform_diff.html",
            context={"terraform_error": "Terraform plan requires recommendation approval"},
        )
    resource = _terraform_resource_for(instance_id)
    address = resource.address if resource else None
    try:
        if not address:
            raise TerraformWorkflowError("Terraform mapping is missing or ambiguous")
        plan_path = _terraform_dir / f"cloudsage-{instance_id}.tfplan"
        if settings.aws_mode:
            summary = create_saved_plan(_terraform_dir, plan_path, address)
        else:
            summary = PlanSummary(
                add=0,
                change=1,
                destroy=0,
                resource_addresses=(address,),
                output="Offline test plan: 0 to add, 1 to change, 0 to destroy.",
            )
        _plans[instance_id] = {"status": "pending", "actor": None, "summary": summary, "path": plan_path}
    except TerraformWorkflowError as exc:
        return templates.TemplateResponse(
            request=request,
            name="partials/terraform_diff.html",
            context={"terraform_error": str(exc)},
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/terraform_diff.html",
        context={"terraform_plan": summary, "plan_status": "pending", "plan_instance_id": instance_id, "terraform_apply_enabled": settings.terraform_apply_enabled},
    )


@app.post("/instances/{instance_id}/terraform/plan/approve", response_class=HTMLResponse)
def approve_terraform_plan(request: Request, instance_id: str) -> HTMLResponse:
    _validate_instance_id(instance_id)
    plan = _plans.get(instance_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Terraform plan not found")
    if plan["status"] != "pending":
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": "Terraform plan is already decided", "terraform_apply_enabled": settings.terraform_apply_enabled})
    plan["status"] = "approved"
    plan["actor"] = request.headers.get("X-User", "local-user")
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_plan": plan["summary"], "plan_status": "approved", "plan_instance_id": instance_id, "terraform_apply_enabled": settings.terraform_apply_enabled})


@app.post("/instances/{instance_id}/terraform/write", response_class=HTMLResponse)
def write_terraform_change(request: Request, instance_id: str) -> HTMLResponse:
    """Write only the approved instance-type change; never execute Terraform."""
    _validate_instance_id(instance_id)
    plan = _plans.get(instance_id)
    record = _recommendations.get(instance_id)
    if not plan or plan["status"] != "approved" or not record:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": "Terraform file update requires approved plan"})
    resource = _terraform_resource_for(instance_id)
    if not resource or "." not in resource.address:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": "Terraform resource mapping is missing"})
    recommendation = record["recommendation"]
    current = recommendation["current_configuration"]["instance_type"]
    proposed = recommendation["recommended_configuration"]["instance_type"]
    try:
        backup = update_instance_type_file(
            terraform_file=_terraform_dir / "main.tf",
            resource_name=resource.address.rsplit(".", 1)[1],
            current_type=current,
            proposed_type=proposed,
        )
    except TerraformDiffError as exc:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": str(exc)})
    return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_success": f"main.tf updated to {proposed}. Backup created at {backup.name}. Review and run terraform plan manually."})


@app.post("/instances/{instance_id}/terraform/apply", response_class=HTMLResponse)
def apply_terraform_plan(request: Request, instance_id: str) -> HTMLResponse:
    _validate_instance_id(instance_id)
    plan = _plans.get(instance_id)
    try:
        if not plan or plan["status"] != "approved":
            raise TerraformWorkflowError("Terraform apply requires plan approval")
        require_apply_enabled(settings.terraform_apply_enabled)
        output = apply_saved_plan(_terraform_dir, plan["path"])
        plan["status"] = "applied"
    except TerraformWorkflowError as exc:
        return templates.TemplateResponse(request=request, name="partials/terraform_diff.html", context={"terraform_error": str(exc)})
    return templates.TemplateResponse(
        request=request,
        name="partials/terraform_diff.html",
        context={"terraform_success": f"Saved Terraform plan applied successfully. {output}"},
    )


@app.post("/instances/{instance_id}/terraform/plan/abort", response_class=HTMLResponse)
def abort_terraform_plan(request: Request, instance_id: str) -> HTMLResponse:
    _validate_instance_id(instance_id)
    plan = _plans.get(instance_id)
    if plan and plan["status"] == "pending":
        plan["status"] = "aborted"
    return templates.TemplateResponse(
        request=request,
        name="partials/terraform_diff.html",
        context={"terraform_success": "Apply aborted. No AWS changes were made."},
    )
