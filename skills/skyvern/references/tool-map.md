# Tool Map by Outcome

## Quick check or extraction

| Tool | Purpose |
|------|---------|
| `skyvern_validate` | Answer a yes/no question about the current page |
| `skyvern_extract` | Pull structured data from the current page |

## Single action

| Tool | Purpose |
|------|---------|
| `skyvern_click` | Click an element when you know the target |
| `skyvern_type` | Type text into an element when you know the target |
| `skyvern_select_option` | Select a dropdown option |
| `skyvern_act` | Perform a natural-language action when you do not know exact selectors |

## Throwaway autonomous trial

| Tool | Purpose |
|------|---------|
| `skyvern_run_task` | Execute a one-off exploratory automation with a prompt and URL |

## Open and operate a website

| Tool | Purpose |
|------|---------|
| `skyvern_browser_session_create` | Start a new browser session, optionally with a browser profile, browser type or extensions |
| `skyvern_browser_session_connect` | Attach to an existing session |
| `skyvern_browser_session_list` | List active sessions |
| `skyvern_browser_session_get` | Get session details, including browser type and any loaded profile |
| `skyvern_browser_session_close` | Close a session |
| `skyvern_navigate` | Navigate to a URL |
| `skyvern_act` | Perform an AI-driven action |
| `skyvern_extract` | Extract structured data |
| `skyvern_validate` | Assert a condition on the page |
| `skyvern_screenshot` | Capture a screenshot |

## Browser primitives

| Tool | Purpose |
|------|---------|
| `skyvern_hover` | Hover over an element |
| `skyvern_scroll` | Scroll the page |
| `skyvern_press_key` | Press a keyboard key |
| `skyvern_wait` | Wait for a condition or duration |
| `skyvern_evaluate` | Execute JavaScript in the page (unavailable in extension mode) |

## Build reusable or multi-page automation

| Tool | Purpose |
|------|---------|
| `skyvern_workflow_create` | Create a workflow definition |
| `skyvern_workflow_list` | List workflows |
| `skyvern_workflow_get` | Get workflow details |
| `skyvern_workflow_run_list` | List runs for a workflow; filter by status or tag, or include child runs |
| `skyvern_workflow_update` | Update a workflow; an omitted `retry_policy`, `browser_settings` or `completion_contract` is kept, and null clears it |
| `skyvern_workflow_delete` | Delete a workflow |
| `skyvern_workflow_run` | Execute a workflow, optionally from a browser profile |
| `skyvern_workflow_status` | Check run status, including retry state |
| `skyvern_workflow_retry` | Retry a terminal workflow run |
| `skyvern_workflow_cancel` | Cancel a running workflow |

## Ask Ember to build

Ember (the new name for Skyvern's Workflow Copilot; the app may still say Copilot) builds, tests and fixes workflows
with its own browser. Use these only when the user names Ember or Copilot.

| Tool | Purpose |
|------|---------|
| `skyvern_ember_send` | Start an Ember turn, or steer a running one with `if_turn_running='steer'` |
| `skyvern_ember_check` | Watch a turn: progress (pass `since`), questions, reply, proposal and diff |
| `skyvern_ember_list` | List or search Ember chats and see which are running or waiting on the user |
| `skyvern_ember_stop` | Stop a running turn when the user asks |
| `skyvern_ember_answer` | Pass the user's answer to an Ember question, or their thumbs rating of a turn |
| `skyvern_ember_decide` | Pass the user's choice on an approval, deletion, login card or proposal; never choose for them |

## Act on Findings

| Tool | Purpose |
|------|---------|
| `skyvern_finding_list` | List the Findings Skyvern wrote about agents, with each one's revision and any prepared fix, or read one by `finding_id` |
| `skyvern_finding_update` | Mark Got it, mute for a week, 30 days or until unmuted, unmute, resolve or reopen a Finding, passing the revision the list returned |
| `skyvern_finding_apply_fix` | Apply a Finding's prepared fix to its agent, passing both revisions; this changes the agent |
| `skyvern_finding_automatic_changes` | Read or set whether Skyvern applies its fixes to an agent, or to every agent, itself; turn it on only when the user asks |

## Use a connected app

| Tool | Purpose |
|------|---------|
| `skyvern_integration` | List the connected apps with their actions and accounts, describe one action, or run it; no browser needed. An MCP server that was added to Skyvern shows its tools when you list it by its ID. Run a write only when the user asked for it |

## Workflow blocks

| Tool | Purpose |
|------|---------|
| `skyvern_block_schema` | Get the schema for a block type |
| `skyvern_block_validate` | Validate a block definition |

## Operate credentials

| Tool | Purpose |
|------|---------|
| `skyvern_credential_list` | List stored credentials |
| `skyvern_credential_get` | Get credential details |
| `skyvern_credential_delete` | Delete a credential |
| `skyvern_login` | Use a credential in a browser session |

## Report a Skyvern problem

| Tool | Purpose |
|------|---------|
| `skyvern_feedback` | Send one report per distinct problem to the team operating the connected server. Available in every scope. |
