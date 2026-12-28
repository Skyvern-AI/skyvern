from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from skyvern.forge.sdk.models import Step, StepStatus
from skyvern.forge.sdk.submission.models import (
    BrowserPath,
    DownloadEvidence,
    PageConfirmationEvidence,
    SubmissionSignal,
    UrlTransitionEvidence,
)
from skyvern.forge.sdk.submission.verifier import (
    CandidateEvaluation,
    build_candidate_windows,
    combine,
    detect_submit_candidates,
    evaluate_tier_a,
    evaluate_tier_b,
)
from skyvern.schemas.steps import AgentStepOutput, BrowserMetadata
from skyvern.webeye.actions.actions import ClickAction
from skyvern.webeye.actions.responses import ActionResult

BASE_TIME = datetime(2026, 7, 9, 12, 0, 0)


def _step(step_id: str, order: int, *, url: str | None = None) -> Step:
    created_at = BASE_TIME + timedelta(seconds=order * 20)
    return Step(
        created_at=created_at,
        modified_at=created_at + timedelta(seconds=5),
        task_id="task_1",
        step_id=step_id,
        status=StepStatus.completed,
        output=AgentStepOutput(browser_metadata=BrowserMetadata(website_url=url)),
        order=order,
        is_last=False,
        organization_id="org_1",
    )


def _submit_click(*, step_id: str = "step_1", text: str = "Submit") -> ClickAction:
    return ClickAction(
        element_id="button_1",
        reasoning="submit",
        action_id="action_1",
        task_id="task_1",
        step_id=step_id,
        skyvern_element_data={"tagName": "button", "attributes": {}, "text": text},
    )


def test_tier_b_detects_independent_evidence_without_retaining_raw_values() -> None:
    fake_value = "abc-123"
    evaluation = evaluate_tier_b(
        pre_url="https://example.test/apply/user@example.test/token-before?draft=private#form",
        post_url="https://example.test/complete/user@example.test/token-after?token=private#receipt",
        action_results=[ActionResult(success=True, download_triggered=True, downloaded_files=["private-receipt.pdf"])],
        pre_page_text="Application ready",
        post_page_text=f"Thank you. Confirmation number: {fake_value}",
    )

    assert evaluation.page_confirmation_evaluated is True
    assert len(evaluation.evidence) == 3
    url_evidence = next(evidence for evidence in evaluation.evidence if isinstance(evidence, UrlTransitionEvidence))
    confirmation = next(evidence for evidence in evaluation.evidence if isinstance(evidence, PageConfirmationEvidence))
    download = next(evidence for evidence in evaluation.evidence if isinstance(evidence, DownloadEvidence))
    assert url_evidence.from_origin == "https://example.test"
    assert url_evidence.to_origin == "https://example.test"
    assert url_evidence.path_changed is True
    assert confirmation.value_sha256 == hashlib.sha256(fake_value.encode()).hexdigest()
    assert download.file_count == 1
    assert fake_value not in evaluation.model_dump_json()
    assert "private-receipt.pdf" not in evaluation.model_dump_json()
    assert "token=" not in evaluation.model_dump_json()
    assert "user@example.test" not in evaluation.model_dump_json()
    assert "token-before" not in evaluation.model_dump_json()
    assert "token-after" not in evaluation.model_dump_json()


def test_evidence_models_only_serialize_derived_facts() -> None:
    fake_value = "fake-confirmation-value"
    fake_filename = "private-receipt.pdf"
    har_bytes = json.dumps(
        {
            "log": {
                "entries": [
                    {
                        "startedDateTime": "2026-07-09T12:00:22Z",
                        "request": {
                            "method": "POST",
                            "url": "https://example.com/api/submit?token=private",
                            "postData": {"text": fake_value},
                        },
                        "response": {
                            "status": 201,
                            "content": {"mimeType": "application/json", "text": fake_value},
                        },
                        "_resourceType": "fetch",
                    }
                ]
            }
        }
    ).encode()
    step = _step("step_1", 1)
    detection = detect_submit_candidates([_submit_click()])
    tier_a = evaluate_tier_a(har_bytes, build_candidate_windows(detection, [step]))
    tier_b = evaluate_tier_b(
        pre_url="https://example.com/form/user@example.com/private-token?draft=private#start",
        post_url="https://example.com/complete/user@example.com/private-token?token=private#receipt",
        action_results=[ActionResult(success=True, downloaded_files=[fake_filename])],
        pre_page_text="Review your request.",
        post_page_text=f"Confirmation number: {fake_value}",
    )
    verdict = combine(
        tier_a=tier_a,
        candidate_evaluations=[
            CandidateEvaluation(
                step_id="step_1",
                tier_a=tier_a.evidence,
                tier_b=tier_b,
                is_latest=True,
            )
        ],
        detected_candidate_step_ids=["step_1"],
        submit_intent_detected=detection.submit_intent_detected,
        browser_path=BrowserPath.SKYVERN_CREATED,
    )

    serialized = verdict.model_dump_json()
    assert verdict.signal == SubmissionSignal.SUBMITTED_VERIFIED
    assert fake_value not in serialized
    assert fake_filename not in serialized
    assert "?" not in serialized
    assert "body" not in serialized
    assert "postData" not in serialized
    assert "user@example.com" not in serialized
    assert "private-token" not in serialized
    assert hashlib.sha256(fake_value.encode()).hexdigest() in serialized
