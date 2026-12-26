import base64
import json
from typing import Any, NoReturn

import curlparser
import structlog

LOG = structlog.get_logger()


def _refuse(message: str = "Not a request") -> NoReturn:
    raise ValueError(message)


# For an option it doesn't know, argparse prints the option with its value and ends the whole process.
curlparser.parser.parser.error = curlparser.parser.parser.exit = _refuse


def _basic_auth_header_value(auth: tuple[str, ...]) -> str:
    # curlparser splits the -u value on every colon, while curl treats only the first one as the
    # user/password separator, so rejoin the parts to recover the credential as curl read it.
    credential = ":".join(auth)
    if ":" not in credential:
        credential += ":"
    encoded = base64.b64encode(credential.encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def parse_curl_command(curl_command: str) -> dict[str, Any]:
    """
    Parse a curl command into HTTP request parameters using curlparser library.

    Args:
        curl_command: The curl command string to parse

    Returns:
        Dict containing:
        - method: HTTP method (GET, POST, etc.)
        - url: The URL to request
        - headers: Dict of headers
        - body: Request body as dict (parsed from JSON) or None

    Raises:
        ValueError: If the curl command cannot be parsed
    """
    try:
        # Parse the curl command
        parsed = curlparser.parse(curl_command)

        # Extract the components
        method = parsed.method.upper()

        # Process headers - curlparser returns headers as an OrderedDict
        headers: dict[str, str] = {}
        if parsed.header:
            headers = {k: v.strip() for k, v in parsed.header.items()}

        if parsed.auth:
            if any(key.lower() == "authorization" for key in headers):
                LOG.info("Curl command sets an Authorization header explicitly, ignoring its -u credentials")
            else:
                headers["Authorization"] = _basic_auth_header_value(parsed.auth)

        result = {
            "method": method,
            "url": parsed.url,
            "headers": headers,
            "body": None,
        }

        # Process body/data
        if parsed.data:
            # Try to parse as JSON
            try:
                if isinstance(parsed.data, list):
                    # Join multiple data parts
                    data_str = "".join(parsed.data)
                else:
                    data_str = parsed.data

                body = json.loads(data_str)
                # The HTTP block takes only an object.
                result["body"] = body if isinstance(body, dict) else {"data": body}
            except (json.JSONDecodeError, TypeError) as e:
                # If not valid JSON, convert to dict with single "data" key
                LOG.warning("Curl data is not valid JSON, wrapping in data key", error_type=type(e).__name__)
                result["body"] = {"data": data_str if "data_str" in locals() else parsed.data}

        # Validate URL
        if not result["url"]:
            raise ValueError("No URL found in curl command")

        return result

    except SystemExit as e:
        # curlparser reports unsupported options (for example --compressed) by exiting the interpreter
        # through argparse. Convert it to an error so a pasted command cannot stop the server.
        LOG.warning(
            "Unsupported option in curl command",
            curl_command=curl_command,
        )
        raise ValueError("Failed to parse curl command: the command contains an unsupported option") from e
    except Exception as e:
        # The error's own text can quote an option's value.
        LOG.warning("Failed to parse curl command", error_type=type(e).__name__)
        raise ValueError(f"Failed to parse curl command: {str(e)}")


def curl_to_http_request_block_params(curl_command: str) -> dict[str, Any]:
    """
    Convert a curl command to parameters suitable for HttpRequestBlock.

    This is a convenience function that can be used in API endpoints
    to convert curl commands before creating workflow blocks.

    Args:
        curl_command: The curl command string

    Returns:
        Dict with keys matching HttpRequestBlock parameters
    """
    parsed = parse_curl_command(curl_command)

    return {
        "method": parsed["method"],
        "url": parsed["url"],
        "headers": parsed["headers"] if parsed["headers"] else None,
        "body": parsed["body"],
        "timeout": 30,  # Default timeout
        "follow_redirects": True,  # Default follow redirects
    }
