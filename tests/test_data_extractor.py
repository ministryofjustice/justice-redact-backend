from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, MagicMock

import pytest

from app.cli import data_extractor
from app.cli.evaluation_export_format import canonical_json, parse_destination


def test_parse_s3_destination_keeps_original_root():
    assert parse_destination("s3://alpha-app-justice-redact-dev/") == (
        "alpha-app-justice-redact-dev", "justice-redact-rds",
    )


def test_parse_s3_destination_preserves_configured_parent_prefix():
    assert parse_destination("s3://alpha-app-justice-redact-dev/existing/") == (
        "alpha-app-justice-redact-dev", "existing/justice-redact-rds",
    )


def test_serialisation_is_deterministic():
    first = {"document_id": "document-123", "updated_at": datetime(
        2026, 10, 27, 10, tzinfo=timezone.utc,
    ), "status": "ready_for_review"}
    assert canonical_json(first) == canonical_json(dict(reversed(list(first.items()))))
    assert b"2026-10-27T10:00:00Z" in canonical_json(first)


def test_sts_refreshable_credentials_preserve_existing_role_session(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    sts = Mock()
    sts.assume_role.return_value = {"Credentials": {
        "AccessKeyId": "test-access-key", "SecretAccessKey": "test-secret",
        "SessionToken": "test-token", "Expiration": expiry,
    }}
    client_factory = Mock(return_value=sts)
    monkeypatch.setattr(data_extractor.boto3, "client", client_factory)
    botocore_session = Mock()
    monkeypatch.setattr(data_extractor, "get_session", lambda: botocore_session)
    session = Mock()
    monkeypatch.setattr(data_extractor.boto3, "Session", Mock(return_value=session))
    assert data_extractor.build_s3_client(role_arn="arn:aws:iam::123456789012:role/ap", region="eu-west-2") is session.client.return_value
    client_factory.assert_called_once_with("sts", region_name="eu-west-2")
    sts.assume_role.assert_called_once_with(
        RoleArn="arn:aws:iam::123456789012:role/ap",
        RoleSessionName="justice-redact-data-extractor",
    )
    assert botocore_session._credentials.access_key == "test-access-key"
    session.client.assert_called_once_with("s3", region_name="eu-west-2")


@pytest.mark.parametrize("environment", ["dev", "staging", "prod"])
def test_main_runs_the_incremental_extractor_for_existing_bucket(monkeypatch, environment):
    # No opt-in or legacy mode. All three existing environment destinations
    # directly use the single incremental extraction implementation.
    for name, value in {
        "S3_DESTINATION": f"s3://alpha-app-justice-redact-{environment}/",
        "AP_S3_ROLE_ARN": "arn:aws:iam::123456789012:role/ap",
        "AWS_DEFAULT_REGION": "eu-west-2", "PGHOST": "pg-test", "PGDATABASE": "evaluation",
        "PGUSER": "test-user", "PGPASSWORD": "test-password", "EVALUATION_TEMP_DIR": "/db-exporter",
    }.items():
        monkeypatch.setenv(name, value)

    connection = MagicMock()
    connect = Mock(return_value=connection)
    monkeypatch.setattr(data_extractor.psycopg, "connect", connect)
    s3_client = Mock()
    monkeypatch.setattr(data_extractor, "build_s3_client", Mock(return_value=s3_client))
    run = Mock()
    monkeypatch.setattr(data_extractor, "run_extraction", run)
    data_extractor.main()
    run.assert_called_once()
    store, writer = run.call_args.args
    assert writer.bucket == f"alpha-app-justice-redact-{environment}"
    assert writer.prefix == "justice-redact-rds"
    assert writer.client is s3_client
    assert writer.temp_dir == "/db-exporter"
    assert store.connection is connection.__enter__.return_value
    assert connect.call_args.kwargs["autocommit"] is True
    assert connect.call_args.kwargs["host"] == "pg-test"


def test_missing_destination_fails_before_network_calls(monkeypatch, capsys):
    monkeypatch.delenv("S3_DESTINATION", raising=False)
    build = Mock()
    connect = Mock()
    monkeypatch.setattr(data_extractor, "build_s3_client", build)
    monkeypatch.setattr(data_extractor.psycopg, "connect", connect)
    with pytest.raises(SystemExit) as error:
        data_extractor.main()
    assert error.value.code == 1
    assert "EVALUATION_MISSING_ENV_S3_DESTINATION" in capsys.readouterr().out
    build.assert_not_called()
    connect.assert_not_called()
