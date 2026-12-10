from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

QA_WORKFLOW = (
    ROOT / ".github/workflows/integrations-qa.yml"
)


def test_qa_configures_backend_ingress_host_before_rendering():
    workflow = QA_WORKFLOW.read_text()

    definition = (
        'export BACKEND_INGRESS_HOST='
        '"${NAMESPACE}.apps.live.cloud-platform.service.justice.gov.uk"'
    )

    rendering = (
        "envsubst < deployments/templates/ingress.yml"
        " > k8s/app/ingress.yml"
    )

    assert definition in workflow
    assert rendering in workflow
    assert workflow.index(definition) < workflow.index(rendering)


def test_qa_configures_auth_frontend_url_before_rendering():
    workflow = QA_WORKFLOW.read_text()

    definition = (
        'export AUTH_FRONTEND_BASE_URL='
        '"https://${BACKEND_INGRESS_HOST}"'
    )

    assert definition in workflow

    for template in (
        "deployment.yml",
        "worker-deployment.yml",
    ):
        rendering = (
            f"envsubst < deployments/templates/{template}"
        )

        assert rendering in workflow
        assert workflow.index(definition) < workflow.index(rendering)


def test_qa_validates_generated_ingress_hostname():
    workflow = QA_WORKFLOW.read_text()

    rendering = (
        "envsubst < deployments/templates/ingress.yml"
        " > k8s/app/ingress.yml"
    )

    validation = (
        'grep -Fqx "    - host: ${BACKEND_INGRESS_HOST}"'
        " k8s/app/ingress.yml"
    )

    assert rendering in workflow
    assert validation in workflow
    assert workflow.index(rendering) < workflow.index(validation)
