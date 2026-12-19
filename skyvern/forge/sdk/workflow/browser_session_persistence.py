from __future__ import annotations

from skyvern.forge import app
from skyvern.forge.sdk.artifact.storage.base import BrowserProfileSnapshot
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowRun
from skyvern.forge.sdk.workflow.sequential_key import resolve_credential_profile_segment, run_account_parameters


async def run_skips_legacy_session_archive(workflow: Workflow, workflow_run: WorkflowRun) -> bool:
    """Whether the run must neither read nor write the workflow's legacy session archive. That archive is keyed by
    the rendered browser profile key alone, so only a run whose account adds no profile segment may use it."""
    if not run_account_parameters(workflow):
        return False
    parameter_tuples = await app.DATABASE.workflow_runs.get_workflow_run_parameters(
        workflow_run_id=workflow_run.workflow_run_id,
    )
    selections = await app.DATABASE.workflow_run_credential_selections.get_selections_for_run(
        workflow_run_id=workflow_run.workflow_run_id,
    )
    parameter_values = {
        **{workflow_parameter.key: run_parameter.value for workflow_parameter, run_parameter in parameter_tuples},
        **selections,
    }
    try:
        return resolve_credential_profile_segment(workflow, parameter_values, selections) is not None
    except ValueError:
        return True


async def retrieve_persisted_workflow_browser_snapshot(
    *,
    organization_id: str,
    workflow: Workflow,
    workflow_run: WorkflowRun,
) -> BrowserProfileSnapshot | None:
    browser_profile_id = workflow_run.browser_profile_id
    if browser_profile_id:
        profile = await app.DATABASE.browser_sessions.get_browser_profile(
            profile_id=browser_profile_id,
            organization_id=organization_id,
        )
        # Only managed profiles owned by this workflow receive the run's end-of-run
        # write-back; a user (or foreign managed) profile's blob is curated starting
        # state, so reading it here would return stale data.
        if profile and profile.is_managed and profile.workflow_permanent_id == workflow_run.workflow_permanent_id:
            snapshot = await app.STORAGE.retrieve_browser_profile_snapshot(
                organization_id=organization_id,
                profile_id=browser_profile_id,
            )
            if snapshot is not None:
                return snapshot

    # v32 engine: a plain picked profile is the run's living sink — seed AND sink, written on success
    # even without persist_browser_session. browser_sink_profile_id is set only when the run wrote a
    # workflow profile, so it holds the run's saved end-state. Engine-gated: the legacy write-back never
    # touches the pick, so a flag-off run's sink would be untouched starting state.
    sink_profile_id = workflow_run.browser_sink_profile_id
    if sink_profile_id and await app.AGENT_FUNCTION.is_browser_memory_engine_enabled(workflow_run):
        snapshot = await app.STORAGE.retrieve_browser_profile_snapshot(
            organization_id=organization_id,
            profile_id=sink_profile_id,
        )
        if snapshot is not None:
            return snapshot

    if await run_skips_legacy_session_archive(workflow, workflow_run):
        return None
    browser_session_storage_key = await app.WORKFLOW_SERVICE.get_workflow_browser_session_storage_key(
        workflow=workflow,
        workflow_run=workflow_run,
    )
    return await app.STORAGE.retrieve_browser_session_snapshot(
        organization_id=organization_id,
        workflow_permanent_id=browser_session_storage_key,
    )
