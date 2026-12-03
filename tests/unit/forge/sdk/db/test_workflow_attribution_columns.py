"""Regression tests for copilot attribution columns."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
import pytest_asyncio

from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.ember.canonical_ownership import workflow_content_fingerprint
from skyvern.forge.sdk.ember.tools.workflow_update import proposal_workflow_fingerprint
from skyvern.forge.sdk.routes import agent_protocol
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal
from skyvern.forge.sdk.workflow.models.workflow import (
    EMBER_TEST_WORKFLOW_CREATOR,
    MIXED_RUN_DEFINITION_DIGEST,
    WORKFLOW_HUMAN_SAVE,
    WorkflowRunStatus,
    workflow_definition_sha256,
)
from tests.unit.conftest import as_requester


@pytest_asyncio.fixture
async def org_id(agent_db: AgentDB) -> str:
    org = await agent_db.organizations.create_organization(
        organization_name="Attribution Org",
        domain="attribution.test",
    )
    return org.organization_id


@pytest.mark.asyncio
async def test_create_workflow_without_attribution_defaults_to_none(agent_db: AgentDB, org_id: str) -> None:
    workflow = await agent_db.workflows.create_workflow(
        title="plain-create",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
    )
    assert workflow.created_by is None
    assert workflow.edited_by is None


@pytest.mark.asyncio
async def test_create_workflow_stamps_attribution_when_passed(
    agent_db: AgentDB, org_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = await agent_db.workflows.create_workflow(
        title="copilot-create",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        created_by="copilot",
        edited_by="copilot",
    )
    assert workflow.created_by == "copilot"
    assert workflow.edited_by == "copilot"

    member_key = RequestPrincipal(
        org_id, AuthKind.member_api_key, user_id="user_member", org_role="org:member", api_key_token_id="tok_1"
    )
    with as_requester(member_key):
        key_version = await agent_db.workflows.create_workflow(
            title="key-save",
            workflow_definition={"parameters": [], "blocks": []},
            organization_id=org_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            version=2,
            edited_by="user_member",
        )
    key_row = await agent_db.workflows.get_workflow(key_version.workflow_id, organization_id=org_id)
    assert key_row is not None and key_row.requested_by == "member_api_key:tok_1"
    # A background version has unknown provenance, even when its predecessor was key-saved.
    background_version = await agent_db.workflows.create_workflow(
        title="background-save",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        workflow_permanent_id=workflow.workflow_permanent_id,
        version=3,
    )
    await agent_db.workflows.update_workflow(
        workflow_id=background_version.workflow_id,
        organization_id=org_id,
        workflow_definition={"parameters": [], "blocks": []},
    )
    background_row = await agent_db.workflows.get_workflow(background_version.workflow_id, organization_id=org_id)
    assert background_row is not None and background_row.requested_by is None
    with as_requester(RequestPrincipal(org_id, AuthKind.ui_session, user_id="user_member", org_role="org:member")):
        await agent_db.workflows.update_workflow(
            workflow_id=background_version.workflow_id,
            organization_id=org_id,
            workflow_definition={"parameters": [], "blocks": []},
            edited_by="user_member",
        )
    person_row = await agent_db.workflows.get_workflow(background_version.workflow_id, organization_id=org_id)
    assert person_row is not None and person_row.requested_by == f"{WORKFLOW_HUMAN_SAVE}user_member"
    # A person's rename does not vouch for a definition saved by someone else.
    unknown = await agent_db.workflows.create_workflow(
        title="unknown", workflow_definition={"parameters": [], "blocks": []}, organization_id=org_id
    )
    with as_requester(RequestPrincipal(org_id, AuthKind.ui_session, user_id="user_member", org_role="org:member")):
        await agent_db.workflows.update_workflow_and_reconcile_definition_params(
            workflow_id=unknown.workflow_id, organization_id=org_id, title="renamed"
        )
    renamed = await agent_db.workflows.get_workflow(unknown.workflow_id, organization_id=org_id)
    assert renamed is not None and renamed.requested_by is None
    # A copy cannot carry a person's marker, a key's save always records the key, and only a member of this
    # organization signed in interactively gets a person's marker.
    scoped_key = RequestPrincipal(
        org_id,
        AuthKind.scoped_api_key_and_bearer,
        user_id="user_member",
        api_key_token_id="tok_2",
        api_key_access_mode="scoped",
    )
    cases: list[tuple[RequestPrincipal | None, str | None, str | None]] = [
        (None, f"{WORKFLOW_HUMAN_SAVE}user_member", None),
        (member_key, f"{WORKFLOW_HUMAN_SAVE}user_member", "member_api_key:tok_1"),
        (scoped_key, None, "scoped_api_key:tok_2:user_member"),
        (RequestPrincipal("o_other", AuthKind.ui_session, user_id="user_member"), None, None),
        (RequestPrincipal(org_id, AuthKind.ui_session, user_id=f"{org_id}_user"), None, None),
        (RequestPrincipal(org_id, AuthKind.ui_session), None, None),
    ]
    for principal, supplied, expected in cases:
        kwargs: dict[str, str] = {} if supplied is None else {"requested_by": supplied}
        with as_requester(principal) if principal else nullcontext():
            saved = await agent_db.workflows.create_workflow(
                title="provenance",
                workflow_definition={"parameters": [], "blocks": []},
                organization_id=org_id,
                **kwargs,
            )
        row = await agent_db.workflows.get_workflow(saved.workflow_id, organization_id=org_id)
        assert row is not None and row.requested_by == expected, principal

    async def no_default_engine(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(app, "DATABASE", agent_db)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", agent_db.workflows)
    monkeypatch.setattr(agent_protocol, "effective_default_engine", no_default_engine)
    person = RequestPrincipal(org_id, AuthKind.ui_session, user_id="user_member")
    other = RequestPrincipal(org_id, AuthKind.ui_session, user_id="user_other")
    for principal, version, expected, other_person in [
        (person, 1, False, False),
        (person, 2, False, False),
        (person, 3, True, False),
        (other, 3, False, True),
        (None, 3, None, None),
        (RequestPrincipal(org_id, AuthKind.api_key), 3, None, None),
        (RequestPrincipal(org_id, AuthKind.api_key_and_bearer, user_id="user_member"), 3, None, None),
        (member_key, 3, None, None),
        (scoped_key, 3, None, None),
    ]:
        with as_requester(principal) if principal else nullcontext():
            result = await agent_protocol.get_workflow(
                workflow.workflow_permanent_id,
                version=version,
                current_org=SimpleNamespace(organization_id=org_id),
                template=False,
            )
        assert result.viewer_has_saved is expected
        assert result.saved_by_another_person is other_person
        dumped = result.model_dump(mode="json")
        assert "requested_by" not in dumped
        if expected is None:
            assert "viewer_has_saved" not in dumped
            assert "saved_by_another_person" not in dumped
        else:
            assert dumped["viewer_has_saved"] is expected
            assert dumped["saved_by_another_person"] is other_person
    canonical = person_row.model_dump(mode="json")
    assert "viewer_has_saved" not in canonical
    assert "saved_by_another_person" not in canonical
    old_fingerprint = workflow_content_fingerprint(canonical)
    assert proposal_workflow_fingerprint(person_row) == old_fingerprint
    with_hints = person_row.model_copy(update={"viewer_has_saved": False, "saved_by_another_person": True})
    assert workflow_content_fingerprint(with_hints.model_dump(mode="json")) == old_fingerprint
    assert proposal_workflow_fingerprint(with_hints) == old_fingerprint


@pytest.mark.asyncio
async def test_update_workflow_omit_attribution_preserves_stamps(agent_db: AgentDB, org_id: str) -> None:
    workflow = await agent_db.workflows.create_workflow(
        title="seed",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        created_by="copilot",
        edited_by="copilot",
    )
    # Omit created_by / edited_by — the repo must NOT touch either column.
    await agent_db.workflows.update_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        title="renamed",
    )
    reread = await agent_db.workflows.get_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
    )
    assert reread is not None
    assert reread.created_by == "copilot"
    assert reread.edited_by == "copilot"


@pytest.mark.asyncio
async def test_update_workflow_explicit_none_clears_attribution(agent_db: AgentDB, org_id: str) -> None:
    # _UNSET sentinel distinguishes omit (preserve) from None (clear); rollback relies on this.
    workflow = await agent_db.workflows.create_workflow(
        title="seed",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        created_by="copilot",
        edited_by="copilot",
    )
    await agent_db.workflows.update_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        created_by=None,
        edited_by=None,
    )
    reread = await agent_db.workflows.get_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
    )
    assert reread is not None
    assert reread.created_by is None
    assert reread.edited_by is None


@pytest.mark.asyncio
async def test_update_workflow_and_reconcile_explicit_none_clears_attribution(agent_db: AgentDB, org_id: str) -> None:
    # Reconcile path must honor the same omit/None semantics as update_workflow.
    from skyvern.forge.sdk.workflow.models.workflow import WorkflowDefinition

    workflow = await agent_db.workflows.create_workflow(
        title="seed",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        created_by="copilot",
        edited_by="copilot",
    )
    await agent_db.workflows.update_workflow_and_reconcile_definition_params(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        created_by=None,
        edited_by=None,
    )
    reread = await agent_db.workflows.get_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
    )
    assert reread is not None
    assert reread.created_by is None
    assert reread.edited_by is None


@pytest.mark.asyncio
async def test_create_workflow_run_without_session_id_defaults_to_none(agent_db: AgentDB, org_id: str) -> None:
    # No ambient skyvern_context; no explicit param — copilot_session_id stays NULL.
    workflow = await agent_db.workflows.create_workflow(
        title="wf",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
    )
    run = await agent_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
    )
    assert run.copilot_session_id is None


@pytest.mark.asyncio
async def test_create_workflow_run_explicit_session_id_persists(agent_db: AgentDB, org_id: str) -> None:
    workflow = await agent_db.workflows.create_workflow(
        title="wf",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
    )
    run = await agent_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        copilot_session_id="chat_abc123",
    )
    assert run.copilot_session_id == "chat_abc123"


@pytest.mark.asyncio
async def test_create_workflow_run_ignores_ambient_context(agent_db: AgentDB, org_id: str) -> None:
    # Ambient-context resolution lives in the service layer, not the repo. Repo trusts the param.
    workflow = await agent_db.workflows.create_workflow(
        title="wf",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
    )
    ambient = skyvern_context.SkyvernContext(copilot_session_id="chat_from_ctx")
    with skyvern_context.scoped(ambient):
        run = await agent_db.workflow_runs.create_workflow_run(
            workflow_permanent_id=workflow.workflow_permanent_id,
            workflow_id=workflow.workflow_id,
            organization_id=org_id,
        )
    assert run.copilot_session_id is None


@pytest.mark.asyncio
async def test_ember_authorship_resolves_from_edited_by_alone(agent_db: AgentDB, org_id: str) -> None:
    """Copilot lineage survives without a created_by='copilot' stamp: the copilot writes
    edited_by unconditionally, while created_by keeps the user who created the workflow."""
    workflow = await agent_db.workflows.create_workflow(
        title="user-created-copilot-edited",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        created_by=f"{org_id}_user",
        edited_by="copilot",
    )
    assert workflow.created_by == f"{org_id}_user"
    assert await agent_db.workflows.is_ember_authored(
        workflow_permanent_id=workflow.workflow_permanent_id,
        organization_id=org_id,
    )


@pytest.mark.asyncio
async def test_workflow_never_touched_by_ember_is_not_ember_authored(agent_db: AgentDB, org_id: str) -> None:
    workflow = await agent_db.workflows.create_workflow(
        title="user-only",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        created_by=f"{org_id}_user",
        edited_by=f"{org_id}_user",
    )
    assert not await agent_db.workflows.is_ember_authored(
        workflow_permanent_id=workflow.workflow_permanent_id,
        organization_id=org_id,
    )


@pytest.mark.asyncio
async def test_run_definition_digest_survives_reload_and_metadata_edits_but_not_a_rewrite(
    agent_db: AgentDB, org_id: str
) -> None:
    workflow = await agent_db.workflows.create_workflow(
        title="wf",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
    )
    run = await agent_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        workflow_definition_sha256=workflow_definition_sha256(workflow.workflow_definition),
    )
    stored = await agent_db.workflow_runs.get_workflow_run(run.workflow_run_id, organization_id=org_id)
    assert stored is not None and stored.workflow_definition_sha256 is not None

    async def digest_of_row_the_run_reads() -> str:
        row = await agent_db.workflows.get_workflow_for_workflow_run(run.workflow_run_id, organization_id=org_id)
        assert row is not None
        return workflow_definition_sha256(row.workflow_definition)

    assert await digest_of_row_the_run_reads() == stored.workflow_definition_sha256
    await agent_db.workflows.update_workflow(workflow_id=workflow.workflow_id, organization_id=org_id, title="renamed")
    assert await digest_of_row_the_run_reads() == stored.workflow_definition_sha256
    await agent_db.workflows.update_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        workflow_definition={"parameters": [], "blocks": [], "workflow_system_prompt": "rewritten in place"},
    )
    assert await digest_of_row_the_run_reads() != stored.workflow_definition_sha256


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_attempt_runs_original", [True, False], ids=["rewritten-between-retries", "rewritten-while-queued"]
)
async def test_a_run_whose_attempts_saw_different_definitions_never_matches_its_row(
    agent_db: AgentDB, org_id: str, first_attempt_runs_original: bool
) -> None:
    original = {"parameters": [], "blocks": []}
    workflow = await agent_db.workflows.create_workflow(
        title="wf", workflow_definition=original, organization_id=org_id
    )
    original_digest = workflow_definition_sha256(workflow.workflow_definition)
    run = await agent_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        workflow_definition_sha256=original_digest,
    )

    async def start_attempt(digest: str) -> str | None:
        started = await agent_db.workflow_runs.update_workflow_run_if_not_final(
            workflow_run_id=run.workflow_run_id, status=WorkflowRunStatus.running, workflow_definition_sha256=digest
        )
        assert started is not None
        return started.workflow_definition_sha256

    if first_attempt_runs_original:
        assert await start_attempt(original_digest) == original_digest
    rewritten = await agent_db.workflows.update_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        workflow_definition={**original, "workflow_system_prompt": "rewritten in place"},
    )
    stored = await start_attempt(workflow_definition_sha256(rewritten.workflow_definition))

    row = await agent_db.workflows.get_workflow_for_workflow_run(run.workflow_run_id, organization_id=org_id)
    assert row is not None
    assert stored == MIXED_RUN_DEFINITION_DIGEST
    assert workflow_definition_sha256(row.workflow_definition) != stored


@pytest.mark.asyncio
async def test_a_run_created_before_digests_is_never_stamped_by_a_later_attempt(agent_db: AgentDB, org_id: str) -> None:
    # Its earlier attempts' block rows may describe a definition nobody recorded, so it stays on the modified_at rule.
    workflow = await agent_db.workflows.create_workflow(
        title="wf", workflow_definition={"parameters": [], "blocks": []}, organization_id=org_id
    )
    run = await agent_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
    )
    rewritten = await agent_db.workflows.update_workflow(
        workflow_id=workflow.workflow_id,
        organization_id=org_id,
        workflow_definition={"parameters": [], "blocks": [], "workflow_system_prompt": "rewritten before the retry"},
    )

    retried = await agent_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id=run.workflow_run_id,
        status=WorkflowRunStatus.running,
        workflow_definition_sha256=workflow_definition_sha256(rewritten.workflow_definition),
    )

    assert retried is not None and retried.workflow_definition_sha256 is None


@pytest.mark.asyncio
async def test_own_profile_link_skips_live_ember_test_version(agent_db: AgentDB, org_id: str) -> None:
    saved = await agent_db.workflows.create_workflow(
        title="saved",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
    )
    test_copy = await agent_db.workflows.create_workflow(
        title="copilot-test",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=org_id,
        workflow_permanent_id=saved.workflow_permanent_id,
        version=2,
        created_by=EMBER_TEST_WORKFLOW_CREATOR,
    )
    assert test_copy.deleted_at is None
    assert test_copy.browser_profile_id is None
    before = await agent_db.workflows.get_workflow(test_copy.workflow_id, organization_id=org_id)
    assert before is not None

    linked = await agent_db.workflows.link_workflow_browser_profile_if_unset(
        workflow_permanent_id=saved.workflow_permanent_id,
        organization_id=org_id,
        browser_profile_id="bp_own",
    )

    assert linked is True
    saved_after = await agent_db.workflows.get_workflow(saved.workflow_id, organization_id=org_id)
    test_after = await agent_db.workflows.get_workflow(test_copy.workflow_id, organization_id=org_id)
    assert saved_after is not None and test_after is not None
    assert saved_after.browser_profile_id == "bp_own"
    assert test_after.browser_profile_id is None
    assert test_after.modified_at == before.modified_at
