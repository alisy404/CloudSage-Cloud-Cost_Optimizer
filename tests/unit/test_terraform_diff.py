from __future__ import annotations

from pathlib import Path

import pytest

from app.terraform.diff import (
    TerraformDiffError,
    generate_instance_type_diff,
    generate_s3_setting_diff,
    update_instance_type_file,
    update_s3_setting_file,
)


def test_s3_diff_requires_explicit_s3_mapping() -> None:
    with pytest.raises(TerraformDiffError, match="S3 Terraform mapping"):
        generate_s3_setting_diff(
            bucket_name="bucket",
            current_value="0 rule(s)",
            proposed_value="enabled",
            resource_address="aws_instance.api",
            approved=True,
        )


def test_s3_setting_file_update_creates_backup(tmp_path: Path) -> None:
    terraform_file = tmp_path / "main.tf"
    terraform_file.write_text('resource "aws_s3_bucket_lifecycle_configuration" "bucket" {\n  setting = "absent"\n}\n')

    backup = update_s3_setting_file(
        terraform_file=terraform_file,
        resource_name="bucket",
        current_value="absent",
        proposed_value="enabled",
    )

    assert 'setting = "enabled"' in terraform_file.read_text()
    assert backup.exists()


def test_generates_exact_review_diff_for_approved_mapping() -> None:
    result = generate_instance_type_diff(
        instance_id="i-test",
        current_type="t3.large",
        proposed_type="t3.medium",
        resource_address="aws_instance.api_server",
        approved=True,
    )

    assert result.unified_diff == (
        "--- aws_instance.api_server\n"
        "+++ aws_instance.api_server (proposed)\n"
        "@@ instance_type @@\n"
        "-instance_type = \"t3.large\"\n"
        "+instance_type = \"t3.medium\"\n"
    )


@pytest.mark.parametrize(
    ("approved", "resource_address", "expected"),
    [
        (False, "aws_instance.api_server", "approved"),
        (True, None, "ambiguous"),
    ],
)
def test_blocks_unsafe_or_ambiguous_diff(approved, resource_address, expected) -> None:
    with pytest.raises(TerraformDiffError, match=expected):
        generate_instance_type_diff(
            instance_id="i-test",
            current_type="t3.large",
            proposed_type="t3.medium",
            resource_address=resource_address,
            approved=approved,
        )


def test_update_instance_type_file_creates_backup(tmp_path) -> None:
    tf = tmp_path / "main.tf"
    tf.write_text('resource "aws_instance" "cloudsage_test" {\n  instance_type = "t3.micro"\n}\n')
    backup = update_instance_type_file(
        terraform_file=tf,
        resource_name="cloudsage_test",
        current_type="t3.micro",
        proposed_type="t3.nano",
    )
    assert 'instance_type = "t3.nano"' in tf.read_text()
    assert backup.exists()
    assert 'instance_type = "t3.micro"' in backup.read_text()
