from pydantic import BaseModel, Field


class WebhookHeadersResponse(BaseModel):
    origins: list[str] = Field(description="Normalized origins that receive the headers.")
    headers: dict[str, str] = Field(description="Webhook header names with each value masked as ***.")


class UpdateWebhookHeadersRequest(BaseModel):
    origins: list[str] = Field(
        default_factory=list,
        description="HTTP or HTTPS origins that receive the headers. Send at least one when you set headers.",
    )
    headers: dict[str, str] = Field(
        description=(
            "The headers to send. Use *** to keep a saved value with the same name. Send {} to clear all headers."
        ),
        repr=False,
    )


class RunWebhookPreviewResponse(BaseModel):
    run_id: str = Field(..., description="Identifier of the run whose payload is being replayed")
    run_type: str = Field(..., description="Run type associated with the payload")
    default_webhook_url: str | None = Field(None, description="Webhook URL stored on the original run configuration")
    payload: str = Field(..., description="JSON payload that was delivered when the run completed")
    headers: dict[str, str] = Field(..., description="Signed headers that would accompany the replayed webhook")


class RunWebhookReplayRequest(BaseModel):
    override_webhook_url: str | None = Field(
        None,
        description="Optional webhook URL to send the payload to instead of the stored configuration",
    )


class RetryRunWebhookRequest(BaseModel):
    webhook_url: str | None = Field(
        None,
        description="Optional webhook URL to send the payload to instead of the stored configuration",
    )


class RunWebhookReplayResponse(BaseModel):
    run_id: str = Field(..., description="Identifier of the run that was replayed")
    run_type: str = Field(..., description="Run type associated with the payload")
    default_webhook_url: str | None = Field(None, description="Webhook URL stored on the original run configuration")
    target_webhook_url: str | None = Field(None, description="Webhook URL that the replay attempted to reach")
    payload: str = Field(..., description="JSON payload that was delivered during the replay attempt")
    headers: dict[str, str] = Field(..., description="Signed headers that were generated for the replay attempt")
    status_code: int | None = Field(None, description="HTTP status code returned by the webhook receiver, if available")
    latency_ms: int | None = Field(None, description="Round-trip latency in milliseconds for the replay attempt")
    response_body: str | None = Field(None, description="Always null; the receiver's response body is not returned")
    error: str | None = Field(None, description="Error message if the replay attempt failed")
