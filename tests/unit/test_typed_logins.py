from types import SimpleNamespace
from typing import cast

import pytest
from playwright.async_api import Page
from structlog.testing import capture_logs

from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.services.credentials import generate_totp_code
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager, WorkflowRunContext
from skyvern.webeye.typed_logins import begin_block, record_typed_login


@pytest.mark.parametrize("field", ["username", "password", "code"])
@pytest.mark.parametrize(
    "host,start,query,result,page_host",
    [
        ("example.com", None, "key", "same_site", "example.com"),
        ("riverbird.example.com", None, "key", "same_site_other_host", "*.example.com"),
        ("example.org", "example.org", "key", "another_site_block_start", "example.org"),
        ("example.net", None, "client_id", "another_site_sign_in_request", "example.net"),
        ("example.org", "example.com", "key", "another_site_from_saved_site", "example.org"),
        ("example.net", None, "key", "another_site", "example.net"),
    ],
)
def test_typed_login_records_only_hosts(
    monkeypatch: pytest.MonkeyPatch, field: str, host: str, start: str | None, query: str, result: str, page_host: str
) -> None:
    """A saved_login_typed line is written once per field and host, and it names hosts only."""
    manager = WorkflowContextManager()
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", manager)
    run = WorkflowRunContext("Example", "workflow", "permanent", "run", manager.aws_client)
    manager.workflow_run_contexts["run"] = run
    username, password, seed = "Riverbird", "Riverbird-Frost!", "MZXW6YTBOI"
    uri = f"otpauth://totp/Example?secret={seed}======"
    code = generate_totp_code(uri)
    run.values["login"] = {"username": "user_ref", "password": "password_ref", "totp": "seed_ref"}
    run.secrets.update({"user_ref": username, "password_ref": password, run.totp_secret_value_key("seed_ref"): uri})
    run.credential_tested_urls["login"] = "https://example.com/stored-path?saved=saved-query"
    seed_url = f"https://{seed.lower()}.example.com"
    run.credential_extra_site_urls["login"] = ["https://riverbird.sub.example.com", seed_url]
    text = {"username": username, "password": password, "code": code}[field]
    page = cast(Page, SimpleNamespace(url=f"https://{host}/private-path?{query}=private-query"))
    with skyvern_context.scoped(skyvern_context.SkyvernContext(task_id="task", workflow_run_id="run")) as context:
        begin_block(context, "task", "login", f"https://{start}" if start else None)
        with capture_logs() as lines:
            record_typed_login(page, text)
            record_typed_login(page, text)

    (line,) = lines
    assert line["event"] == "saved_login_typed"
    assert line["site_result"] == result
    assert line["login_field"] == field
    assert line["page_host"] == page_host
    assert line["saved_hosts"] == ["*.example.com", "*.sub.example.com", "example.com"]
    logged = str(line).lower()
    url_parts = ("/", "?", "private-path", "private-query", "stored-path", "saved-query")
    for part in (*url_parts, username, password, code, uri, seed):
        assert part.lower() not in logged
