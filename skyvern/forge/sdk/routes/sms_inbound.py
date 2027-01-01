import base64
import hmac
from typing import Annotated

import structlog
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, Response, status
from pydantic import ValidationError

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.api.llm.us_only import hold_context_to_us_only
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.schemas.organizations import TwilioCredential
from skyvern.forge.sdk.schemas.totp_codes import OTPType
from skyvern.forge.sdk.services.twilio_service import validate_inbound_sms_signature
from skyvern.services.otp_service import parse_otp_login, redact_otp_identifier_for_log
from skyvern.utils.phone_validation import normalize_phone_identifier

LOG = structlog.get_logger()

sms_inbound_router = APIRouter()

SMS_SIGNING_URL_UNAVAILABLE = "SMS signing URL is unavailable"
# Manual forwarders send the per-config token in this header: load balancer access logs keep full URLs, so a
# query parameter would persist the secret in them. Keep it in SENSITIVE_HEADERS, so a log field of that name is masked.
INBOUND_SMS_TOKEN_HEADER = "X-Skyvern-SMS-Token"

_EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'
_TWILIO_SMS_BODY_MAX_LENGTH = 1600


def _empty_twiml_response() -> Response:
    return Response(content=_EMPTY_TWIML, media_type="text/xml")


def _presented_manual_tokens(webhook_token: str | None, authorization: str | None) -> list[bytes]:
    # Bytes, because compare_digest raises TypeError on a non-ASCII str, which a latin-1 header value can be.
    tokens = [] if webhook_token is None else [webhook_token.encode()]
    scheme, _, credentials = (authorization or "").partition(" ")
    if scheme.lower() == "basic":
        try:
            _, has_password, password = base64.b64decode(credentials.strip(), validate=True).partition(b":")
        except ValueError:
            return tokens
        if has_password:
            tokens.append(password)
    return tokens


async def _parse_and_promote(organization_id: str, totp_code_id: str, content: str) -> None:
    try:
        organization = await app.DATABASE.organizations.get_organization(organization_id)
        with skyvern_context.scoped(skyvern_context.SkyvernContext(organization_id=organization_id)):
            if organization is not None:
                hold_context_to_us_only(organization)
            otp_value = await parse_otp_login(content, organization_id)
        if otp_value is None:
            return
        await app.DATABASE.otp.promote_raw_otp_code(
            totp_code_id=totp_code_id,
            organization_id=organization_id,
            code=otp_value.value,
            otp_type=otp_value.get_otp_type(),
        )
    except Exception as exc:
        LOG.warning(
            "Failed to parse and promote inbound SMS OTP",
            organization_id=organization_id,
            totp_code_id=totp_code_id,
            exception_type=type(exc).__name__,
        )


@sms_inbound_router.post("/inbound/{sms_config_id}")
async def receive_inbound_sms(
    sms_config_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    webhook_token: Annotated[str | None, Header(alias=INBOUND_SMS_TOKEN_HEADER)] = None,
    twilio_signature: Annotated[str | None, Header(alias="X-Twilio-Signature")] = None,
) -> Response:
    try:
        config_with_secret = await app.DATABASE.sms.get_sms_config_with_secret_for_inbound(sms_config_id=sms_config_id)
    except ValidationError:
        LOG.error("Rejecting invalid persisted SMS configuration", sms_config_id=sms_config_id)
        raise HTTPException(status_code=403, detail="Invalid SMS configuration") from None
    if config_with_secret is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SMS configuration not found")

    sms_config, webhook_secret = config_with_secret
    if sms_config.mode not in {"managed", "connected", "manual"}:
        LOG.error("Rejecting unknown SMS mode", sms_config_id=sms_config_id)
        raise HTTPException(status_code=403, detail="Invalid SMS configuration mode")

    auth_token: str | None = None
    if sms_config.mode == "managed":
        try:
            auth_token = await app.DATABASE.sms.get_sms_config_signing_token(sms_config_id)
        except Exception as exc:
            LOG.warning(
                "Rejecting managed inbound SMS without a decryptable signing token",
                organization_id=sms_config.organization_id,
                sms_config_id=sms_config.sms_config_id,
                exception_type=type(exc).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Managed SMS signing token is unavailable",
            ) from exc
        if not auth_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Managed SMS signing token is unavailable",
            )
    elif sms_config.mode == "connected":
        twilio_token = await app.DATABASE.organizations.get_valid_org_auth_token(
            sms_config.organization_id,
            OrganizationAuthTokenType.twilio_credential.value,
        )
        if twilio_token is not None and isinstance(twilio_token.credential, TwilioCredential):
            auth_token = twilio_token.credential.auth_token
        if not auth_token:
            LOG.warning(
                "Rejecting inbound SMS because the connected Twilio auth token is unavailable",
                organization_id=sms_config.organization_id,
                sms_config_id=sms_config.sms_config_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Connected SMS signing token is unavailable",
            )
    else:
        # Manual forwarding is not provider-signed, so the per-config token is its only credential, sent in the token
        # header or as the HTTP Basic password. Twilio sends Basic credentials from a webhook URL only after a 401.
        presented_tokens = _presented_manual_tokens(webhook_token, request.headers.get("authorization"))
        if not presented_tokens:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Send the token in the {INBOUND_SMS_TOKEN_HEADER} header or as the HTTP Basic password",
                headers={"WWW-Authenticate": 'Basic realm="Skyvern SMS"'},
            )
        if not any(hmac.compare_digest(token, webhook_secret.encode()) for token in presented_tokens):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid webhook token")
        if "token" in request.query_params:
            LOG.warning(
                "Rejecting manual inbound SMS that also sends a token query parameter",
                organization_id=sms_config.organization_id,
                sms_config_id=sms_config.sms_config_id,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Send the token only in the {INBOUND_SMS_TOKEN_HEADER} header, not in the URL",
            )

    form = await request.form()
    form_params = {key: value if isinstance(value, str) else str(value) for key, value in form.items()}

    if auth_token:
        base_url = settings.SKYVERN_BASE_URL.strip()
        if not base_url:
            LOG.error(
                "Connected inbound SMS requires SKYVERN_BASE_URL for signature verification",
                organization_id=sms_config.organization_id,
                sms_config_id=sms_config.sms_config_id,
            )
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=SMS_SIGNING_URL_UNAVAILABLE)
        if not validate_inbound_sms_signature(
            auth_token,
            base_url,
            sms_config_id,
            webhook_secret,
            form_params,
            twilio_signature or "",
        ):
            LOG.warning(
                "Rejecting inbound SMS with invalid Twilio signature",
                organization_id=sms_config.organization_id,
                sms_config_id=sms_config.sms_config_id,
            )
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Twilio signature")

    to_identifier = normalize_phone_identifier(form_params.get("To", ""))
    redacted_identifier = redact_otp_identifier_for_log(to_identifier)
    phone_number = await app.DATABASE.sms.get_phone_number_by_number(
        to_identifier,
        organization_id=sms_config.organization_id,
    )
    if (
        phone_number is None
        or phone_number.sms_config_id != sms_config.sms_config_id
        or phone_number.status not in {"active", "releasing"}
    ):
        LOG.info(
            "Dropping SMS for unregistered number",
            organization_id=sms_config.organization_id,
            totp_identifier=redacted_identifier,
        )
        return _empty_twiml_response()
    external_message_id = form_params.get("MessageSid")
    if not external_message_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="MessageSid is required")

    utc_midnight = naive_utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    daily_count = await app.DATABASE.otp.count_otp_codes_since(
        sms_config.organization_id,
        to_identifier,
        created_after=utc_midnight,
        source="twilio",
    )
    # Count-then-insert is not atomic; bounded overshoot under burst is accepted (see PR review).
    if daily_count >= sms_config.daily_ingest_cap:
        LOG.warning(
            "Dropping SMS because the daily ingest cap was reached",
            organization_id=sms_config.organization_id,
            totp_identifier=redacted_identifier,
        )
        return _empty_twiml_response()

    body = form_params.get("Body", "")
    stripped_body = body.strip()
    content = body[:_TWILIO_SMS_BODY_MAX_LENGTH]

    if stripped_body.isdigit() and len(stripped_body) <= 10:
        otp_row = await app.DATABASE.otp.create_otp_code_if_new(
            organization_id=sms_config.organization_id,
            totp_identifier=to_identifier,
            content=content,
            code=stripped_body,
            otp_type=OTPType.TOTP,
            source="twilio",
            external_message_id=external_message_id,
        )
        if otp_row is None:
            return _empty_twiml_response()
    else:
        raw_row = await app.DATABASE.otp.create_raw_otp_code_if_new(
            organization_id=sms_config.organization_id,
            totp_identifier=to_identifier,
            content=content,
            source="twilio",
            external_message_id=external_message_id,
        )
        if raw_row is None:
            return _empty_twiml_response()
        background_tasks.add_task(
            _parse_and_promote,
            sms_config.organization_id,
            raw_row.totp_code_id,
            content,
        )

    return _empty_twiml_response()
