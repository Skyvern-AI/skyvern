"""The assist loop on an OpenAI-compatible API (a provider of CHAT_PROVIDERS, or Skyvern's hosted one for models other
than Claude), so any vision model with tool calling can drive the screen. The computer is one function tool whose
`action` names a member of the assist computer toolset. The conversation is kept as chat completions messages, and
converted for providers that need the Responses API."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from anthropic.tools import ToolError
from anthropic.tools.computer import BetaToolsetCallContext

from skyvern.assist.providers import ChatProvider
from skyvern.assist.skyvern_account import START_RUN_TOOL, openai_functions
from skyvern.assist.ui_tree import DROPPED_TREE, UI_ACTION_TOOLS, is_tree_text

DEFAULT_OPENROUTER_MODEL = "anthropic/claude-sonnet-4.5"
REQUEST_SECONDS = 180
# Older screenshots are dropped from the conversation: each costs tokens and latency on every later request.
KEPT_SCREENSHOTS = 3
KEPT_TREES = 2

COORDINATE = {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2}
MEMBER_FIELDS: dict[str, tuple[str, ...]] = {
    "screenshot": (),
    "left_click": ("coordinate", "text"),
    "right_click": ("coordinate", "text"),
    "middle_click": ("coordinate", "text"),
    "double_click": ("coordinate", "text"),
    "triple_click": ("coordinate", "text"),
    "mouse_move": ("coordinate",),
    "left_click_drag": ("start_coordinate", "coordinate", "text"),
    "left_mouse_down": (),
    "left_mouse_up": (),
    "scroll": ("scroll_direction", "scroll_amount", "coordinate", "text"),
    "type": ("text",),
    "key": ("text", "repeat"),
    "hold_key": ("text", "duration"),
    "wait": ("duration",),
}
NON_INPUT_MEMBERS = frozenset({"screenshot", "wait"})

COMPUTER_FUNCTION = {
    "type": "function",
    "function": {
        "name": "computer",
        "description": "Use the mouse and keyboard, or take a screenshot. Coordinates are [x, y] pixels of the latest "
        "screenshot. After the last mouse or keyboard action of a turn you get a new screenshot.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(MEMBER_FIELDS)},
                "coordinate": COORDINATE,
                "start_coordinate": {**COORDINATE, "description": "Where left_click_drag starts."},
                "text": {
                    "type": "string",
                    "description": "Text for type; a key or combination for key and hold_key (cmd+c, Return, "
                    "shift+Tab); for a click or scroll, modifier keys to hold.",
                },
                "scroll_direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "scroll_amount": {"type": "integer", "description": "Wheel clicks, 1 to 30."},
                "duration": {"type": "integer", "description": "Seconds, for wait and hold_key."},
                "repeat": {"type": "integer", "description": "How many times to press the key."},
            },
            "required": ["action"],
        },
    },
}
CONFIRM_FUNCTION = {
    "type": "function",
    "function": {
        "name": "confirm_action",
        "description": "Ask the person to allow one action before you do it. Required before sending a message or "
        "email, posting, deleting, paying or buying, signing in or submitting a password, or changing a setting.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "One line that says exactly what will happen."},
            },
            "required": ["action"],
        },
    },
}


def to_openai_content(blocks: Any) -> list[dict[str, Any]]:
    """Anthropic content blocks (text and base64 images) as OpenAI chat content parts."""
    if isinstance(blocks, str):
        return [{"type": "text", "text": blocks}]
    parts: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "text":
            parts.append({"type": "text", "text": block["text"]})
        elif block.get("type") == "image" and block.get("source", {}).get("type") == "base64":
            source = block["source"]
            url = f"data:{source['media_type']};base64,{source['data']}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def drop_old_screenshots(messages: list[dict[str, Any]]) -> None:
    """Keep the newest screenshots and UI trees: each older one costs tokens and latency on every later request."""
    seen = trees = 0
    for message in reversed(messages):
        content = message.get("content")
        if isinstance(content, str) and message.get("role") == "tool" and is_tree_text(content):
            trees += 1
            if trees > KEPT_TREES:
                message["content"] = DROPPED_TREE
            continue
        if not isinstance(content, list):
            continue
        for index in range(len(content) - 1, -1, -1):
            part = content[index]
            if part.get("type") == "text" and is_tree_text(str(part.get("text") or "")):
                trees += 1
                if trees > KEPT_TREES:
                    content[index] = {"type": "text", "text": DROPPED_TREE}
                continue
            if part.get("type") != "image_url":
                continue
            seen += 1
            if seen > KEPT_SCREENSHOTS:
                content[index] = {"type": "text", "text": "[an earlier screenshot, removed]"}


def tool_text(parts: list[dict[str, Any]]) -> str:
    return " ".join(part["text"] for part in parts if part.get("type") == "text").strip() or "Done."


async def run_openrouter_loop(
    *,
    model: str,
    url: str,
    auth: dict[str, str],
    chat: ChatProvider,
    system: str,
    request: str,
    first: Any,
    desk: Any,
    confirm: Callable[[str], Awaitable[bool]],
    take_corrections: Callable[[], str | None],
    is_stopped: Callable[[], str | None],
    wait_running: Callable[[], Awaitable[bool]],
    timing: Any,
    say: Callable[[str], None],
    out: Callable[[str], None],
    max_steps: int,
    dry_run: bool = False,
    http: httpx.AsyncClient | None = None,
    extra_tools: list[Any] | None = None,
    tree_after: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
) -> tuple[str, str]:
    """Run one request to the end. Returns (status, message) with status done, stopped or error."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": [{"type": "text", "text": request}, *to_openai_content(first)]},
    ]
    label = chat.label
    owned = http is None
    client = http or httpx.AsyncClient(timeout=REQUEST_SECONDS)
    headers = {**auth, **({"X-Title": "Skyvern assist"} if label == "OpenRouter" else {})}
    tools = {tool.name: tool for tool in extra_tools or []}
    functions = [COMPUTER_FUNCTION, CONFIRM_FUNCTION, *openai_functions(list(tools.values()))]
    include = ["reasoning.encrypted_content"]
    try:
        for step in range(max_steps):
            timing.start_turn()
            body: dict[str, Any] = (
                responses_body(model, chat.max_tokens, messages, functions, include)
                if chat.responses_api
                else {"model": model, "max_tokens": chat.max_tokens, "messages": messages, "tools": functions}
            )
            try:
                response = await client.post(url, json=body, headers=headers, timeout=REQUEST_SECONDS)
            except httpx.HTTPError as error:
                return "error", f"The {label} request failed: {error}"
            if response.status_code == 400 and include and "encrypted content" in response.text.lower():
                # OpenAI's models without reasoning refuse the include.
                include = []
                continue
            if response.status_code != 200:
                return "error", f"{label} answered {response.status_code}: {response.text[:500]}"
            data = response.json()
            timing.model_done(Usage(data.get("usage")))
            if data.get("error"):
                return "error", f"{label} returned an error: {json.dumps(data['error'])[:500]}"
            if chat.responses_api and data.get("status") == "incomplete":
                return "error", f"{label} stopped early: {(data.get('incomplete_details') or {}).get('reason')}."
            reply = responses_reply(data) if chat.responses_api else data["choices"][0]["message"]
            said = reply.get("content") or ""
            if isinstance(said, list):
                said = tool_text(said)
            if said.strip():
                say(said.strip())
            calls = reply.get("tool_calls") or []
            if dry_run:
                for call in calls:
                    function = call.get("function") or {}
                    out(f"   would call {function.get('name')} {function.get('arguments')}")
                return "done", f"{len(calls)} tool calls, nothing sent."
            message = {"role": "assistant", "content": said or None, **({"tool_calls": calls} if calls else {})}
            if chat.responses_api:
                message["output"] = reply["output"]
            if chat.replay_reasoning and reply.get("reasoning_content"):
                message["reasoning_content"] = reply["reasoning_content"]
            messages.append(message)
            if not calls and not chat.responses_api and data["choices"][0].get("finish_reason") == "length":
                return "error", f"{label} stopped early: the reply was too long."
            if not calls:
                # On the last step there is no turn left to act on it, and the run did finish.
                if step + 1 >= max_steps or (correction := take_corrections()) is None:
                    return "done", said.strip() or "Done."
                # Said while the model wrote its closing answer.
                messages.append({"role": "user", "content": [{"type": "text", "text": correction}]})
                timing.end_turn()
                continue
            screen: list[dict[str, Any]] = []
            needs_frame = needs_tree = False
            desk.after_confirm = False
            for call in calls:
                result, frame, sent_input = await run_call(call, desk, confirm, timing.mark, tools)
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})
                name = (call.get("function") or {}).get("name")
                if frame:
                    screen, needs_frame, needs_tree = frame, False, False
                elif sent_input:
                    needs_frame, needs_tree = True, False
                elif name in UI_ACTION_TOOLS and not result.startswith("Error:"):
                    screen, needs_tree, needs_frame = [], True, False
                elif name == "ui_snapshot":
                    needs_tree = False
                if is_stopped():
                    break
            if is_stopped():
                return "stopped", f"Stopped: {is_stopped()}."
            await wait_running()
            if is_stopped():
                return "stopped", f"Stopped: {is_stopped()}."
            correction = take_corrections()
            if correction and not screen and not needs_tree:
                needs_frame = True
            if needs_frame:
                _, screen, _ = await run_call(
                    {"function": {"name": "computer", "arguments": '{"action": "screenshot"}'}},
                    desk,
                    confirm,
                    timing.mark,
                )
            if needs_tree and tree_after is not None:
                screen = [*screen, *await tree_after()]
            if correction:
                messages.append({"role": "user", "content": [{"type": "text", "text": correction}]})
            if screen:
                messages.append({"role": "user", "content": [{"type": "text", "text": "The screen now:"}, *screen]})
            drop_old_screenshots(messages)
            timing.end_turn()
        return "error", f"Not finished after {max_steps} steps."
    finally:
        if owned:
            await client.aclose()


def responses_body(
    model: str,
    max_tokens: int,
    messages: list[dict[str, Any]],
    functions: list[dict[str, Any]],
    include: list[str],
) -> dict[str, Any]:
    """The conversation as a stateless Responses API request."""
    items: list[dict[str, Any]] = []
    for message in messages:
        role, content = message["role"], message.get("content")
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": content})
            continue
        if role == "assistant":
            items += message["output"]
            continue
        if isinstance(content, list):
            content = [
                {"type": "input_image", "image_url": part["image_url"]["url"]}
                if part["type"] == "image_url"
                else {"type": "input_text", "text": part["text"]}
                for part in content
            ]
        items.append({"role": role, "content": content})
    return {
        "model": model,
        "max_output_tokens": max_tokens,
        "input": items,
        # Strict schemas refuse optional arguments, which most of these tools have.
        "tools": [{"type": "function", "strict": False, **function["function"]} for function in functions],
        "store": False,
        "include": include,
    }


def responses_reply(data: dict[str, Any]) -> dict[str, Any]:
    """A Responses API answer as a chat completions message, with the output items the next request sends back."""
    text: list[str] = []
    calls: list[dict[str, Any]] = []
    output: list[dict[str, Any]] = []
    for item in data.get("output") or []:
        # Nothing is stored, so reasoning can only go back encrypted. A call's id would tie it to reasoning left out.
        if item.get("type") != "reasoning" or item.get("encrypted_content"):
            unsent = "id" if item.get("type") == "function_call" else ""
            output.append({key: value for key, value in item.items() if value is not None and key != unsent})
        if item.get("type") == "message":
            text += [part.get("text") or part.get("refusal") or "" for part in item.get("content") or []]
        elif item.get("type") == "function_call":
            function = {"name": item["name"], "arguments": item["arguments"]}
            calls.append({"id": item["call_id"], "type": "function", "function": function})
    return {"content": "\n".join(text), "tool_calls": calls, "output": output}


class Usage:
    """OpenAI-style usage counts (chat completions or Responses) under the Anthropic names Timing reads."""

    def __init__(self, usage: Any) -> None:
        usage = usage if isinstance(usage, dict) else {}
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
        self.cache_read_input_tokens = cached if isinstance(cached, int) else None
        self.input_tokens = prompt - (cached or 0) if isinstance(prompt, int) else None
        self.output_tokens = usage.get("completion_tokens", usage.get("output_tokens"))


async def run_call(
    call: dict[str, Any],
    desk: Any,
    confirm: Callable[[str], Awaitable[bool]],
    mark: Callable[[], None],
    tools: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], bool]:
    """One tool call: its text result, any screenshot it produced, and whether it sent input."""
    function = call.get("function") or {}
    try:
        args = json.loads(function.get("arguments") or "{}")
    except ValueError:
        return "The arguments were not valid JSON, so nothing was done.", [], False
    if not isinstance(args, dict):
        return "The arguments must be a JSON object, so nothing was done.", [], False
    if function.get("name") == "confirm_action":
        desk.after_confirm = True
        allowed = await confirm(str(args.get("action") or ""))
        mark()
        if allowed:
            return "allowed: the person said yes. Do exactly that action now.", [], False
        return "declined: the person said no. Do not do this action.", [], False
    if tools and function.get("name") in tools:
        if function["name"] == START_RUN_TOOL:
            desk.after_confirm = True
        try:
            return str(await tools[function["name"]].call(args)), [], False
        except ToolError as failed:
            content = failed.content
            return f"Error: {content if isinstance(content, str) else tool_text(to_openai_content(content))}", [], False
        except ValueError as invalid:
            return f"Error: the arguments don't fit this tool ({str(invalid)[:300]}), so nothing was done.", [], False
    if function.get("name") != "computer":
        return f"There is no tool named {function.get('name')!r}.", [], False
    member = str(args.get("action") or "")
    if member not in MEMBER_FIELDS:
        return f"Unknown action {member!r}. Use one of: {', '.join(MEMBER_FIELDS)}.", [], False
    member_input = {key: args[key] for key in MEMBER_FIELDS[member] if args.get(key) is not None}
    try:
        content = await desk.call(BetaToolsetCallContext(), member, member_input)
    except ToolError as failed:
        content = failed.content
        words = content if isinstance(content, str) else tool_text(to_openai_content(content))
        return f"Error: {words}", [], False
    parts = to_openai_content(content)
    images = [part for part in parts if part["type"] == "image_url"]
    return tool_text(parts) if not images else "Screenshot taken.", images, member not in NON_INPUT_MEMBERS
