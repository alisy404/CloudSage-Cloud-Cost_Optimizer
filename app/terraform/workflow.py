"""Stage 8-10 Terraform safety policy; no apply is enabled by default."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


class TerraformWorkflowError(ValueError):
    """Raised when a Terraform workflow transition is unsafe."""


@dataclass(frozen=True)
class PlanSummary:
    add: int
    change: int
    destroy: int
    resource_addresses: tuple[str, ...]
    output: str = ""


class TerraformCommandError(TerraformWorkflowError):
    """Raised when a Terraform command fails or returns unsafe output."""


def create_saved_plan(terraform_dir: Path, plan_path: Path, intended_address: str) -> PlanSummary:
    """Run fmt/validate/plan and validate the saved plan's exact impact."""
    if plan_path.parent != terraform_dir:
        raise TerraformCommandError("Saved plan must remain inside the Terraform directory")
    for command in (("terraform", "fmt", "-check"), ("terraform", "validate")):
        result = _run(command, terraform_dir)
        if result.returncode:
            raise TerraformCommandError(f"{' '.join(command)} failed: {_safe_output(result)}")
    result = _run(("terraform", "plan", "-no-color", "-out", plan_path.name), terraform_dir)
    if result.returncode:
        raise TerraformCommandError(f"terraform plan failed: {_safe_output(result)}")
    show = _run(("terraform", "show", "-json", plan_path.name), terraform_dir)
    if show.returncode:
        raise TerraformCommandError(f"terraform show failed: {_safe_output(show)}")
    try:
        payload = json.loads(show.stdout)
        changes = payload.get("resource_changes", [])
        # Terraform includes unchanged resources in resource_changes with a
        # ["no-op"] action. They are not impact and must not be treated as
        # unrelated changes by the safety gate.
        changed = [
            item
            for item in changes
            if item.get("change", {}).get("actions", []) != ["no-op"]
        ]
        addresses = tuple(item.get("address", "") for item in changed if item.get("address"))
        actions = [action for item in changed for action in item.get("change", {}).get("actions", [])]
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise TerraformCommandError("Terraform plan JSON was invalid") from exc
    summary = PlanSummary(
        add=actions.count("create"),
        change=actions.count("update"),
        destroy=actions.count("delete"),
        resource_addresses=addresses,
    )
    validate_plan(summary, intended_address)
    if set(actions) - {"update"}:
        raise TerraformWorkflowError("Terraform plan contains non-update actions")
    return PlanSummary(
        add=summary.add,
        change=summary.change,
        destroy=summary.destroy,
        resource_addresses=summary.resource_addresses,
        output=f"terraform fmt -check\nterraform validate\nterraform plan\n{_safe_output(result)}\n\nterraform show -json validated successfully",
    )


def apply_saved_plan(terraform_dir: Path, plan_path: Path) -> str:
    """Apply only the previously reviewed saved plan."""
    if plan_path.parent != terraform_dir or not plan_path.exists():
        raise TerraformCommandError("Approved Terraform saved plan was not found")
    result = _run(("terraform", "apply", "-auto-approve", plan_path.name), terraform_dir)
    if result.returncode:
        raise TerraformCommandError(f"terraform apply failed: {_safe_output(result)}")
    return _safe_output(result)


def _run(command: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TerraformCommandError(f"Unable to run {' '.join(command)}") from exc


def _safe_output(result: subprocess.CompletedProcess[str]) -> str:
    output = (result.stderr or result.stdout or "").strip()
    return output[-1000:] or "no command output"


def validate_plan(summary: PlanSummary, intended_address: str) -> None:
    if summary.destroy:
        raise TerraformWorkflowError("Terraform plan contains destroy actions")
    if any(address != intended_address for address in summary.resource_addresses):
        raise TerraformWorkflowError("Terraform plan contains unrelated resources")
    if summary.add + summary.change == 0:
        raise TerraformWorkflowError("Terraform plan contains no intended change")


def require_apply_enabled(enabled: bool) -> None:
    if not enabled:
        raise TerraformWorkflowError("Terraform apply is disabled by safety policy")
