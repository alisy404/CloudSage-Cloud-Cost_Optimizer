"""Deterministic, review-only Terraform diffs.

This module never writes Terraform files and never executes Terraform.
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path


class TerraformDiffError(ValueError):
    """Raised when a safe, unambiguous diff cannot be generated."""


def generate_s3_setting_diff(
    *, bucket_name: str, current_value: str, proposed_value: str, resource_address: str | None, approved: bool
) -> TerraformDiff:
    """Create a review-only diff for one explicitly mapped S3 setting."""
    if not approved:
        raise TerraformDiffError("Terraform diff requires an approved recommendation")
    if not resource_address or not resource_address.startswith("aws_s3_"):
        raise TerraformDiffError("S3 Terraform mapping is missing or ambiguous")
    if not proposed_value or current_value == proposed_value:
        raise TerraformDiffError("S3 Terraform diff requires a changed setting")
    return TerraformDiff(
        instance_id=bucket_name,
        resource_address=resource_address,
        current_type=current_value,
        proposed_type=proposed_value,
        unified_diff=(
            f"--- {resource_address}\n+++ {resource_address} (proposed)\n"
            f"@@ {resource_address} @@\n-setting = \"{current_value}\"\n"
            f"+setting = \"{proposed_value}\"\n"
        ),
    )


def update_s3_setting_file(
    *, terraform_file: Path, resource_name: str, current_value: str, proposed_value: str
) -> Path:
    """Update exactly one setting line in an S3 Terraform resource block."""
    if not terraform_file.exists():
        raise TerraformDiffError("Terraform configuration file was not found")
    text = terraform_file.read_text()
    block = re.search(
        rf'resource\s+"aws_s3_[^"]+"\s+"{re.escape(resource_name)}"\s*\{{(?P<body>.*?)\n\}}',
        text,
        re.DOTALL,
    )
    if not block:
        raise TerraformDiffError(f"Terraform S3 resource {resource_name} was not found")
    replacement, count = re.subn(
        rf'(^\s*setting\s*=\s*)"{re.escape(current_value)}"',
        rf'\1"{proposed_value}"',
        block.group("body"),
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise TerraformDiffError("Current S3 setting was not found exactly once")
    backup = terraform_file.with_suffix(terraform_file.suffix + ".cloudsage.bak")
    shutil.copy2(terraform_file, backup)
    terraform_file.write_text(text[: block.start("body")] + replacement + text[block.end("body") :])
    return backup


def update_instance_type_file(
    *, terraform_file: Path, resource_name: str, current_type: str, proposed_type: str
) -> Path:
    """Update one exact aws_instance block after explicit workflow approval."""
    if not terraform_file.exists():
        raise TerraformDiffError("Terraform configuration file was not found")
    text = terraform_file.read_text()
    block = re.search(
        rf'resource\s+"aws_instance"\s+"{re.escape(resource_name)}"\s*\{{(?P<body>.*?)\n\}}',
        text,
        re.DOTALL,
    )
    if not block:
        raise TerraformDiffError(f"Terraform resource aws_instance.{resource_name} was not found")
    replacement, count = re.subn(
        rf'(^\s*instance_type\s*=\s*)"{re.escape(current_type)}"',
        rf'\1"{proposed_type}"',
        block.group("body"),
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise TerraformDiffError("Current instance_type was not found exactly once")
    backup = terraform_file.with_suffix(terraform_file.suffix + ".cloudsage.bak")
    shutil.copy2(terraform_file, backup)
    updated = text[: block.start("body")] + replacement + text[block.end("body") :]
    terraform_file.write_text(updated)
    return backup


@dataclass(frozen=True)
class TerraformDiff:
    instance_id: str
    resource_address: str
    current_type: str
    proposed_type: str
    unified_diff: str


def generate_instance_type_diff(
    *,
    instance_id: str,
    current_type: str,
    proposed_type: str,
    resource_address: str | None,
    approved: bool,
) -> TerraformDiff:
    """Create an exact EC2 instance-type diff after recommendation approval."""
    if not approved:
        raise TerraformDiffError("Terraform diff requires an approved recommendation")
    if not resource_address:
        raise TerraformDiffError("Terraform mapping is missing or ambiguous")
    if current_type == proposed_type:
        raise TerraformDiffError("Terraform diff requires a changed instance type")
    if not proposed_type:
        raise TerraformDiffError("Terraform proposed instance type is missing")

    diff = (
        f"--- {resource_address}\n"
        f"+++ {resource_address} (proposed)\n"
        f"@@ instance_type @@\n"
        f"-instance_type = \"{current_type}\"\n"
        f"+instance_type = \"{proposed_type}\"\n"
    )
    return TerraformDiff(
        instance_id=instance_id,
        resource_address=resource_address,
        current_type=current_type,
        proposed_type=proposed_type,
        unified_diff=diff,
    )
