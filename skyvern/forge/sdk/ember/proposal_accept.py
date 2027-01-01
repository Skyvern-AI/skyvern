import contextlib
import traceback
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import structlog
import yaml
from fastapi import HTTPException, status
from pydantic import ValidationError

from skyvern.constants import DEFAULT_WORKFLOW_TITLES, EMBER_RUN_CREATOR
from skyvern.exceptions import SkyvernHTTPException, WorkflowNotFound
from skyvern.forge import app
from skyvern.forge.sdk.db.enums import WorkflowBuildSource
from skyvern.forge.sdk.db.exceptions import EmberProposalConflictError
from skyvern.forge.sdk.ember.context import ProposalDisposition
from skyvern.forge.sdk.ember.tools.workflow_update import (
    private_workflow_settings_from_proposal,
    proposal_workflow_fingerprint,
    proposal_workflow_fingerprint_matches,
)
from skyvern.forge.sdk.ember.workflow_yaml import (
    _normalize_ember_yaml,
    dump_workflow_yaml,
    effective_completion_contract,
    inherited_header_settings,
    merge_private_workflow_settings,
    workflow_setting_inherits,
)
from skyvern.forge.sdk.schemas.ember import (
    EMBER_PROPOSAL_METADATA_KEY,
    EMBER_PROPOSAL_YAML_KEY,
    EmberChat,
    EmberProposalMetadata,
    ember_proposal_metadata,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.workflow.exceptions import WorkflowVersionConflict
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameter
from skyvern.forge.sdk.workflow.models.workflow import Workflow
from skyvern.forge.sdk.workflow.private_settings import strip_private_workflow_settings
from skyvern.schemas.workflows import WorkflowCreateYAMLRequest, WorkflowParameterYAML
from skyvern.utils.yaml_loader import safe_load_no_dates

LOG = structlog.get_logger()


def _client_sent_no_proposal_token(owner_turn_id: str | None, revision: int | None) -> bool:
    """Whether the caller predates proposal tokens entirely.

    A frontend deployed before this change never sends them, and one already open in a tab outlives
    the rollout. Such a client is acting on whatever the chat currently holds, which is how this
    endpoint behaved before tokens existed; the canonical and claim checks still apply.
    """
    return owner_turn_id is None and revision is None


async def _resolve_proposal_for_accept(
    proposal: dict[str, Any], *, organization_id: str, workflow_permanent_id: str
) -> WorkflowCreateYAMLRequest:
    data = safe_load_no_dates(proposal[EMBER_PROPOSAL_YAML_KEY])
    if not isinstance(data, dict):
        return _normalize_ember_yaml(proposal[EMBER_PROPOSAL_YAML_KEY])
    submitted = private_workflow_settings_from_proposal(proposal)
    stored = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id, organization_id=organization_id
    )
    private_settings = merge_private_workflow_settings(
        submitted,
        inherited_settings=inherited_header_settings(stored) if stored is not None else None,
    )
    strip_private_workflow_settings(data)
    data.pop("extra_http_headers", None)
    data.pop("cdp_connect_headers", None)
    data.update({key: value for key, value in private_settings.items() if key not in data})
    definition = data.get("workflow_definition")
    if isinstance(definition, dict):
        definition["completion_contract"] = effective_completion_contract(proposal[EMBER_PROPOSAL_YAML_KEY], stored)
    yaml_request = _normalize_ember_yaml(dump_workflow_yaml(data))
    if "workflow_definition" in proposal:
        # Header snapshots can be masked or stale; only authored YAML overrides saved headers.
        offered = Workflow.model_validate(proposal)
        resolved = offered.model_dump(mode="json")
        if (
            "max_elapsed_time_minutes" not in yaml_request.model_fields_set
            and resolved["max_elapsed_time_minutes"] is None
        ):
            # Pre-upgrade proposals used null for an omitted limit; retain save-service inheritance.
            resolved.pop("max_elapsed_time_minutes")
        if "extra_http_headers" not in yaml_request.model_fields_set:
            resolved.pop("extra_http_headers")
        if "cdp_connect_headers" not in yaml_request.model_fields_set:
            resolved.pop("cdp_connect_headers")
        if "proxy_location" not in yaml_request.model_fields_set:
            resolved.pop("proxy_location")
        if "totp_identifier" not in yaml_request.model_fields_set:
            resolved.pop("totp_identifier")
        if "totp_verification_url" not in yaml_request.model_fields_set:
            resolved.pop("totp_verification_url")
        if "webhook_callback_url" not in yaml_request.model_fields_set:
            resolved.pop("webhook_callback_url")
        # The save fills a sensitivity that the YAML leaves out from the saved workflow, not from the offer.
        # An offer stored before the field existed shows none, so there the save still fills it.
        offered_sensitivity = {
            parameter.key: parameter.sensitivity
            for parameter in offered.workflow_definition.parameters
            if isinstance(parameter, WorkflowParameter) and "sensitivity" in parameter.model_fields_set
        }
        for parameter in yaml_request.workflow_definition.parameters:
            if isinstance(parameter, WorkflowParameterYAML) and parameter.sensitivity is None:
                parameter.sensitivity = offered_sensitivity.get(parameter.key)
        authored = yaml_request.model_dump(exclude_unset=True)
        # A null can mean "inherit", and the offer already holds the inherited value.
        resolved.update({k: v for k, v in authored.items() if not workflow_setting_inherits(yaml_request, k)})
        if "cdp_connect_headers" in yaml_request.model_fields_set:
            resolved["cdp_connect_headers"] = yaml_request.cdp_connect_headers
        if "extra_http_headers" in yaml_request.model_fields_set:
            resolved["extra_http_headers"] = yaml_request.extra_http_headers
        yaml_request = WorkflowCreateYAMLRequest.model_validate(resolved)

    return yaml_request


def _accepted_workflow_title(
    frozen_title: str, canonical: Workflow | None, metadata: EmberProposalMetadata | None
) -> str:
    """The title an Accept writes: a rename that landed since publication outranks the frozen one."""
    live_title = canonical.title if canonical is not None else None
    if not live_title or live_title == frozen_title:
        return frozen_title
    if metadata is not None and metadata.canonical_title is not None:
        renamed_since_publication = live_title != metadata.canonical_title
    else:
        # A proposal published before the title was recorded has nothing to compare against, so
        # only a placeholder it froze yields to the live name.
        renamed_since_publication = frozen_title in DEFAULT_WORKFLOW_TITLES and (
            live_title not in DEFAULT_WORKFLOW_TITLES
        )
    return live_title if renamed_since_publication else frozen_title


async def accept_ember_proposal(
    organization: Organization,
    chat: EmberChat,
    *,
    owner_turn_id: str | None,
    revision: int | None,
    auto_accept: bool | None,
) -> tuple[Workflow, tuple[str, ...]]:
    """Stamp v1, write a new copilot-attributed version and clear the proposal; refusals raise HTTPException."""

    def refused(status_code: int, detail: str, reason: str | None = None) -> HTTPException:
        # The response body is opaque in request logs, so this line is where the refusal reason survives.
        LOG.info(
            "Ember proposal accept refused",
            organization_id=organization.organization_id,
            workflow_permanent_id=chat.workflow_permanent_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            status_code=status_code,
            reason=reason or detail,
        )
        return HTTPException(status_code=status_code, detail=detail)

    proposal = chat.proposed_workflow
    if not proposal:
        raise refused(status.HTTP_400_BAD_REQUEST, "No proposed workflow to apply")

    metadata = ember_proposal_metadata(proposal)
    if EMBER_PROPOSAL_METADATA_KEY in proposal and metadata is None:
        raise refused(status.HTTP_409_CONFLICT, "Ember proposal metadata is invalid; reload required")
    if metadata is not None:
        untokenized_client = _client_sent_no_proposal_token(owner_turn_id, revision)
        if not untokenized_client and (owner_turn_id != metadata.owner_turn_id or revision != metadata.revision):
            raise refused(status.HTTP_409_CONFLICT, "Ember proposal changed; reload required")
        if metadata.claim_is_live(datetime.now(UTC)):
            raise refused(status.HTTP_409_CONFLICT, "Ember proposal is already being accepted")
    # A lapsed claim is being taken over, so the disposition to restore on failure is the
    # reviewable one this accept started from, never the dead claim's own marker.
    original_disposition: ProposalDisposition = (
        cast(ProposalDisposition, metadata.disposition)
        if metadata is not None and metadata.disposition != "accepting"
        else "review_untested"
    )

    if not proposal.get(EMBER_PROPOSAL_YAML_KEY):
        raise refused(status.HTTP_400_BAD_REQUEST, "Proposed workflow has no Ember YAML to apply")

    # Claim before the canonical check and the write: a history read that overtakes this POST must
    # already see a write in flight, or it reports the proposal unsaved and releases the Save hold.
    base_version: int | None = None
    try:
        if metadata is None:
            # A tokenless proposal has nothing to claim, so it gets a token that is claimed from the start.
            claimed, base_version = await app.DATABASE.workflow_params.claim_untokened_ember_candidate(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                expected_proposal=proposal,
                owner_turn_id=owner_turn_id or uuid.uuid4().hex,
            )
        else:
            claimed = await app.DATABASE.workflow_params.claim_ember_candidate(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                expected_owner_turn_id=metadata.owner_turn_id,
                expected_revision=metadata.revision,
            )
    except EmberProposalConflictError:
        raise refused(status.HTTP_409_CONFLICT, "Ember proposal changed; reload required")
    claim = ember_proposal_metadata(claimed.proposed_workflow)
    if claim is None:
        raise RuntimeError("Ember proposal claim returned no ownership token")

    workflow_changed = False
    try:
        if metadata is None and base_version is None:
            # With no saved version at the claim there is nothing to hold a later save against.
            workflow_changed = True
            raise refused(status.HTTP_409_CONFLICT, "Workflow changed after this proposal")
        canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=chat.workflow_permanent_id,
            organization_id=organization.organization_id,
        )
        if canonical is None or (
            metadata is not None
            and not proposal_workflow_fingerprint_matches(canonical, metadata.canonical_fingerprint)
        ):
            workflow_changed = True
            raise refused(status.HTTP_409_CONFLICT, "Workflow changed after this proposal")
        try:
            yaml_request = await _resolve_proposal_for_accept(
                proposal,
                organization_id=organization.organization_id,
                workflow_permanent_id=chat.workflow_permanent_id,
            )
        except (yaml.YAMLError, ValidationError) as e:
            raise refused(
                status.HTTP_400_BAD_REQUEST,
                f"Proposed Ember YAML is invalid: {e}",
                reason="Proposed copilot YAML is invalid",
            )
        live_title = _accepted_workflow_title(yaml_request.title, canonical, metadata)
        if live_title != yaml_request.title:
            LOG.info(
                "ember_accept_title_refreshed",
                workflow_permanent_id=chat.workflow_permanent_id,
                frozen_title=yaml_request.title,
            )
            yaml_request.title = live_title

        try:
            # The proposal can name another workflow's seed profile or session, so it is checked like a direct save.
            await app.AGENT_FUNCTION.enforce_folder_access_for_references(
                get_request_principal(), "workflow.run", yaml_request.model_dump(exclude={"folder_id"})
            )
            new_workflow, changed_fields = await app.WORKFLOW_SERVICE.create_workflow_from_request(
                organization=organization,
                request=yaml_request,
                workflow_permanent_id=chat.workflow_permanent_id,
                edited_by=EMBER_RUN_CREATOR,
                build_source=WorkflowBuildSource.ember,
                validate_code_block_templates=False,
                expected_version=canonical.version if metadata is not None else base_version,
                return_write_result=True,
            )
        except (WorkflowVersionConflict, WorkflowNotFound) as e:
            # A save or delete landed after the claim; this is the refusal the client reads as "nothing written".
            workflow_changed = True
            raise refused(status.HTTP_409_CONFLICT, "Workflow changed after this proposal") from e
        except (HTTPException, SkyvernHTTPException) as e:
            # The message can name blocks, so only the kind of check is logged.
            LOG.info(
                "Ember proposal accept refused",
                organization_id=organization.organization_id,
                workflow_permanent_id=chat.workflow_permanent_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                status_code=e.status_code,
                error_type=type(e).__name__,
                error_code=e.error_code if isinstance(e, SkyvernHTTPException) else None,
                check=traceback.extract_tb(e.__traceback__)[-1].name,
            )
            raise
    except Exception:
        with contextlib.suppress(Exception):
            # A failed release must not replace the refusal the caller needs to see.
            await app.DATABASE.workflow_params.release_ember_candidate_claim(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                expected_owner_turn_id=claim.owner_turn_id,
                expected_revision=claim.revision,
                expected_claimed_at=claim.claimed_at,
                disposition=original_disposition,
                # A tokenless proposal the workflow moved past keeps its minted token, whose empty fingerprint
                # hides it, so a second Accept cannot claim against the newer save and write over it.
                restore_untokened=metadata is None and not workflow_changed,
            )
        raise

    # Best-effort: a 500 here would invite a retry that creates a duplicate version. The version has
    # landed, so a second attempt records the acceptance rather than re-offering the proposal.
    for attempt in range(2):
        try:
            await app.DATABASE.workflow_params.clear_ember_candidate(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                expected_owner_turn_id=claim.owner_turn_id,
                expected_revision=claim.revision,
                expected_disposition="accepting",
                expected_claimed_at=claim.claimed_at,
                auto_accept=auto_accept,
                # A server-minted legacy claim is not a receipt unless the client can match it to a turn.
                record_acceptance=metadata is not None or bool(owner_turn_id),
            )
            break
        except Exception as e:
            LOG.warning(
                "Failed to clear ember proposal after applying it; new workflow version was created",
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                new_workflow_id=new_workflow.workflow_id,
                attempt=attempt + 1,
                exc_info=True,
            )
            if isinstance(e, EmberProposalConflictError):
                # The claim moved to another holder; a second attempt cannot match it.
                break

    if metadata is not None:
        try:
            # Read back, since the returned version can predate the row's final modified_at.
            accepted = await app.DATABASE.workflows.get_workflow_by_permanent_id(
                workflow_permanent_id=chat.workflow_permanent_id, organization_id=organization.organization_id
            )
            # Another chat can rewrite this version in place under the same id; a waiting card must not run that.
            if (
                accepted is not None
                and accepted.workflow_id == new_workflow.workflow_id
                and proposal_workflow_fingerprint(accepted) == proposal_workflow_fingerprint(new_workflow)
                and accepted.cdp_connect_headers == new_workflow.cdp_connect_headers
            ):
                await app.DATABASE.workflow_params.record_ember_draft_acceptance(
                    organization.organization_id,
                    chat.workflow_copilot_chat_id,
                    owner_turn_id=metadata.owner_turn_id,
                    revision=metadata.revision,
                    workflow_id=accepted.workflow_id,
                    version=accepted.version,
                    modified_at=accepted.modified_at,
                    tested_workflow_run_id=(
                        metadata.workflow_run_id
                        if original_disposition in ("review_tested", "auto_applicable")
                        else None
                    ),
                )
        except Exception:
            LOG.warning(
                "Failed to record the accepted version on the chat's waiting run cards",
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                exc_info=True,
            )

    LOG.info(
        "Ember proposal accepted",
        organization_id=organization.organization_id,
        workflow_permanent_id=chat.workflow_permanent_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    return new_workflow, changed_fields
