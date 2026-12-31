from pathlib import Path


def test_ssm_reads_and_kms_decrypt_are_limited_to_watcher_prefix():
    policy = (Path(__file__).parents[1] / "deploy" / "terraform" / "iam.tf").read_text()
    assert '"ssm:GetParameterHistory"' in policy
    assert "not_resources" in policy
    assert '"kms:EncryptionContext:PARAMETER_ARN"' in policy
    assert "parameter${var.ssm_prefix}/*" in policy
