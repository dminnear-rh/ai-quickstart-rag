import logging
import re
from pathlib import Path
from time import monotonic, sleep

import pytest
import requests
from ocp_resources.route import Route
from playwright.sync_api import expect, sync_playwright
from validatedpatterns_tests.interop import components, subscription

RAG_COLLECTIONS = tuple(
    f"{name}-vector-db-v1-0"
    for name in ("techsupport", "hr", "legal", "sales", "procurement")
)


def _latest_ingestion_runs(workflows):
    expected = {f"{name}-run" for name in RAG_COLLECTIONS}
    latest = {}
    for workflow in workflows:
        metadata = workflow["metadata"]
        run_name = metadata.get("annotations", {}).get(
            "pipelines.kubeflow.org/run_name"
        )
        if run_name not in expected:
            continue
        order = (metadata["creationTimestamp"], metadata["name"])
        previous = latest.get(run_name)
        if previous is None or order > (
            previous["metadata"]["creationTimestamp"],
            previous["metadata"]["name"],
        ):
            latest[run_name] = workflow
    return latest


def _wait_for_ingestion_pipelines(openshift_dyn_client, timeout=600):
    workflows = openshift_dyn_client.resources.get(
        api_version="argoproj.io/v1alpha1", kind="Workflow"
    )
    deadline = monotonic() + timeout
    while True:
        runs = _latest_ingestion_runs(
            workflows.get(
                namespace="ai-quickstart-rag",
                label_selector="pipeline/runid",
                _request_timeout=30,
            ).to_dict()["items"]
        )
        pending = []
        failed = []
        for collection in RAG_COLLECTIONS:
            run_name = f"{collection}-run"
            workflow = runs.get(run_name)
            if workflow is None:
                pending.append(f"{run_name}: not started")
                continue
            status = workflow.get("status", {})
            phase = status.get("phase", "Pending")
            detail = f"{run_name} ({workflow['metadata']['name']}): {phase}"
            if status.get("message"):
                detail += f" - {status['message']}"
            if phase in ("Failed", "Error"):
                failed.append(detail)
            elif phase != "Succeeded":
                pending.append(detail)
        # Workflow phase accounts for task retries; transient failed pods do
        # not make a still-running pipeline a terminal failure.
        assert not failed, "Ingestion pipelines failed:\n" + "\n".join(failed)
        if not pending:
            return
        remaining = deadline - monotonic()
        assert remaining > 0, (
            f"Ingestion pipelines did not succeed within {timeout} seconds:\n"
            + "\n".join(pending)
        )
        logging.info("Waiting for ingestion pipelines:\n%s", "\n".join(pending))
        sleep(min(5, remaining))


@pytest.fixture
def ingestion_pipelines_ready(openshift_dyn_client):
    """Wait for the runs launched by the pattern, beyond Argo CD app health."""
    _wait_for_ingestion_pipelines(openshift_dyn_client)


def _route_url(openshift_dyn_client, namespace, name):
    routes = [
        route
        for route in Route.get(
            client=openshift_dyn_client, namespace=namespace, name=name
        )
    ]

    assert (
        len(routes) == 1
    ), f"Expected to find the route '{name}' in the namespace '{namespace}'"

    spec = routes[0].instance.spec
    scheme = "https" if getattr(spec, "tls", None) else "http"
    return f"{scheme}://{spec.host}"


@pytest.mark.parametrize(
    "openshift_dyn_client",
    ["VP_HUBCONFIG"],
    indirect=True,
)
def test_subscription_status(openshift_dyn_client):
    expected_subs = {
        "openshift-gitops-operator": ["openshift-gitops-operator"],
    }

    subscription.assert_subscription_status(openshift_dyn_client, expected_subs)


@pytest.mark.parametrize(
    "openshift_dyn_client",
    ["VP_HUBCONFIG"],
    indirect=True,
)
def test_site_reachable_hub(openshift_dyn_client):
    components.assert_site_reachable(openshift_dyn_client)


@pytest.mark.parametrize(
    "openshift_dyn_client",
    ["VP_HUBCONFIG"],
    indirect=True,
)
def test_argocd_reachable(openshift_dyn_client):
    components.assert_argocd_reachable(openshift_dyn_client)


@pytest.mark.parametrize(
    "openshift_dyn_client",
    ["VP_HUBCONFIG"],
    indirect=True,
)
def test_pod_status(openshift_dyn_client, ingestion_pipelines_ready):
    projects = [
        "patterns-operator",
        "vp-gitops",
        "vault",
        "external-secrets",
        "ai-quickstart-rag",
    ]
    components.assert_pod_status(openshift_dyn_client, projects, skip_check=[])


@pytest.mark.parametrize(
    "openshift_dyn_client",
    ["VP_HUBCONFIG"],
    indirect=True,
)
def test_llm_ui(openshift_dyn_client, ingestion_pipelines_ready):
    url = _route_url(openshift_dyn_client, "ai-quickstart-rag", "rag-quickstart")

    response = requests.get(url, verify=False, timeout=60)
    assert (
        response.status_code == 200
    ), f"Expected a 200 from the rag-quickstart route '{url}' but got {response.status_code}"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(ignore_https_errors=True)
            try:
                context.set_default_timeout(60_000)
                page = context.new_page()
                try:
                    _check_rag_ui(page, url)
                except Exception:
                    results = Path(__file__).resolve().parent / ".results"
                    results.mkdir(parents=True, exist_ok=True)
                    # Diagnostics must not replace the original test failure.
                    for name, capture in (
                        (
                            "screenshot",
                            lambda: page.screenshot(
                                path=str(results / "rag-ui-failure.png"),
                                timeout=10_000,
                            ),
                        ),
                        (
                            "HTML",
                            lambda: (results / "rag-ui-failure.html").write_text(
                                page.content(), encoding="utf-8"
                            ),
                        ),
                    ):
                        try:
                            capture()
                        except Exception:
                            logging.exception("Could not capture RAG UI %s", name)
                    raise
            finally:
                context.close()
        finally:
            browser.close()


def _dismiss_collection_dropdown(page):
    # React Aria hides the rest of the page from role-based locators while the
    # popup is open. Dismiss it with a normal outside mouse click.
    heading = (
        page.get_by_test_id("stSidebar")
        .get_by_text("Configuration", exact=True)
        .bounding_box()
    )
    assert heading is not None, "Configuration heading is missing"
    page.mouse.click(
        heading["x"] + heading["width"] / 2,
        heading["y"] + heading["height"] / 2,
    )


def _check_rag_ui(page, url):
    page.goto(url, wait_until="domcontentloaded")
    sidebar = page.get_by_test_id("stSidebar")
    model = sidebar.get_by_role("combobox", name="Model", exact=True)
    expect(model).to_be_enabled(timeout=60_000)
    expect(model).to_have_value(
        "llama-3-2-3b-instruct-cpu/meta-llama/Llama-3.2-3B-Instruct",
        timeout=60_000,
    )
    app = page.get_by_test_id("stApp")
    expect(app).to_have_attribute(
        "data-test-script-state", "notRunning", timeout=60_000
    )

    agent = sidebar.get_by_role("radio", name="Agent-based", exact=False)
    # Streamlit overlays the native radio input with a styled label.
    sidebar.get_by_text("Agent-based", exact=True).click()
    expect(agent).to_be_checked()
    # The radio updates in the browser before Streamlit resets the session.
    # Wait for content rendered by the new mode before changing another widget.
    expect(
        sidebar.get_by_role("heading", name="Available ToolGroups", exact=True)
    ).to_be_visible(timeout=60_000)
    expect(app).to_have_attribute(
        "data-test-script-state", "notRunning", timeout=60_000
    )

    collections = sidebar.get_by_role(
        "combobox", name="Select Document Collections for RAG queries", exact=True
    )
    collections.click()
    for collection in RAG_COLLECTIONS:
        expect(page.get_by_role("option", name=collection, exact=True)).to_be_visible(
            timeout=60_000
        )
    page.get_by_role("option", name="techsupport-vector-db-v1-0", exact=True).click()
    # The popup stays open during the server rerun. Let the collection callback
    # finish before dismissing it, so an older widget state is not sent back.
    expect(page.get_by_text("💡 Suggested Questions", exact=True)).to_be_visible(
        timeout=60_000
    )
    expect(app).to_have_attribute(
        "data-test-script-state", "notRunning", timeout=60_000
    )
    _dismiss_collection_dropdown(page)
    collection_widget = sidebar.get_by_test_id("stMultiSelect").filter(
        has=page.get_by_role(
            "combobox", name="Select Document Collections for RAG queries", exact=True
        )
    )
    expect(collection_widget).to_contain_text("techsupport-vector-db-v1-0")

    # Selected tags update locally too. Suggested Questions confirms the server
    # has processed the collection and synchronized the RAG pill. An idle script
    # flag alone can still describe the run preceding the widget change.
    expect(
        page.get_by_role("heading", name=re.compile("Suggested Questions"))
    ).to_be_visible(timeout=60_000)
    expect(app).to_have_attribute(
        "data-test-script-state", "notRunning", timeout=60_000
    )
    rag = sidebar.get_by_role("button", name="rag", exact=True)
    expect(rag).to_be_enabled(timeout=60_000)
    if rag.get_attribute("aria-pressed") != "true":
        rag.click()
    expect(rag).to_have_attribute("aria-pressed", "true", timeout=60_000)
    expect(
        sidebar.get_by_test_id("stExpander").filter(has_text="builtin::rag")
    ).to_be_visible(timeout=60_000)
    expect(collection_widget).to_contain_text("techsupport-vector-db-v1-0")
    question = "How do I install CloudSync on Mac?"
    suggestion = page.get_by_role("button", name=question, exact=True)
    expect(suggestion).to_be_visible()

    # One deadline covers cold start, generation, and the final history rerender.
    deadline = monotonic() + 600

    def remaining():
        timeout = int((deadline - monotonic()) * 1000)
        assert timeout > 0, "RAG response did not complete within 600 seconds"
        return timeout

    suggestion.click()
    messages = page.get_by_test_id("stChatMessage")
    expect(messages).to_have_count(3, timeout=remaining())
    expect(messages.nth(1)).to_contain_text(question, timeout=remaining())
    answer = messages.nth(2)
    expect(page.get_by_test_id("stApp")).to_have_attribute(
        "data-test-script-state", "notRunning", timeout=remaining()
    )
    # After the history rerender, tool status and the final answer are separate
    # markdown blocks. Exclude expander labels, reasoning, and retrieved chunks.
    answer_blocks = answer.locator(
        '[data-testid="stMarkdownContainer"]:not([data-testid="stExpander"] *)'
    )
    expect(answer_blocks).to_have_count(2, timeout=remaining())
    expect(answer_blocks.last).to_have_text(re.compile(r"\S"), timeout=remaining())
    expect(answer_blocks.last).not_to_contain_text("▌", timeout=remaining())
    expect(page.get_by_test_id("stException")).to_have_count(0)
    expect(
        page.get_by_test_id("stAlert").filter(has_text=re.compile(r"Error|❌"))
    ).to_have_count(0)

    details = answer.get_by_test_id("stExpander").filter(
        has_text="File Search Results from 'techsupport-vector-db-v1-0'"
    )
    expect(details).to_be_visible(timeout=remaining())
    details.locator("summary").click(timeout=remaining())
    chunks = details.get_by_test_id("stJson")
    expect(chunks).to_be_visible(timeout=remaining())
    for field in ("source", "text"):
        expect(chunks).to_contain_text(
            re.compile(rf'"?{field}"?\s*:\s*"[^"\s][^"]*"'), timeout=remaining()
        )
