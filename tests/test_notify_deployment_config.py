import re
import subprocess
from pathlib import Path
from string import Template

import pytest


ROOT = Path(__file__).resolve().parents[1]

CLOUD_PLATFORM_DOMAIN = (
    "apps.live.cloud-platform.service.justice.gov.uk"
)

PRODUCTION_PUBLIC_URL = (
    "https://justice-redact.service.justice.gov.uk"
)


@pytest.mark.parametrize(
    "environment",
    ["dev", "staging", "prod"],
)
def test_notify_public_url_matches_deployment_environment(environment):
    namespace = f"justice-redact-{environment}"

    workflow = (
        ROOT / ".github/workflows/github-actions.yml"
    ).read_text()

    # Execute the actual environment-selection block used during
    # Kubernetes manifest generation.
    start = workflow.index(
        '          if [ "${ENVIRONMENT}" = "prod" ]; then',
        workflow.index("          export MIGRATION_ID="),
    )

    end = workflow.index(
        "\n          fi",
        start,
    ) + len("\n          fi")

    shell_block = workflow[start:end]

    result = subprocess.run(
        [
            "bash",
            "-eu",
            "-c",
            shell_block
            + "\n"
            + 'printf "%s\\\\n" '
            + '"$AUTH_FRONTEND_BASE_URL" '
            + '"$BACKEND_INGRESS_HOST" '
            + '"$SERVICE_ACCOUNT" '
            + '"$INGRESS_CLASS" '
            + '"$NAMESPACE"',
        ],
        env={
            "ENVIRONMENT": environment,
            "NAMESPACE": namespace,
        },
        capture_output=True,
        text=True,
        check=True,
    )

    (
        public_url,
        ingress_host,
        service_account,
        ingress_class,
        actual_namespace,
    ) = result.stdout.splitlines()

    if environment == "prod":
        expected_url = PRODUCTION_PUBLIC_URL
        expected_ingress = (
            f"justice-redact.{CLOUD_PLATFORM_DOMAIN}"
        )
        expected_service_account = "justice-redact-production"
        expected_ingress_class = "default"
    else:
        expected_url = (
            f"https://{namespace}.{CLOUD_PLATFORM_DOMAIN}"
        )
        expected_ingress = (
            f"{namespace}.{CLOUD_PLATFORM_DOMAIN}"
        )
        expected_service_account = namespace
        expected_ingress_class = "default-non-prod"

    assert public_url == expected_url
    assert ingress_host == expected_ingress
    assert service_account == expected_service_account
    assert ingress_class == expected_ingress_class
    assert actual_namespace == namespace

    for filename in (
        "deployment.yml",
        "worker-deployment.yml",
    ):
        source = (
            ROOT / "deployments/templates" / filename
        ).read_text()

        matches = re.findall(
            r'(?m)^\s*- name: AUTH_FRONTEND_BASE_URL\n'
            r'\s*value: "([^"]+)"\s*$',
            source,
        )

        assert matches == ["${AUTH_FRONTEND_BASE_URL}"], filename

        rendered_url = Template(matches[0]).substitute(
            AUTH_FRONTEND_BASE_URL=public_url,
            NAMESPACE=namespace,
        )

        assert rendered_url == expected_url, filename
