import { Status } from "@/api/types";

import { workflowBlockTitle } from "../../editor/nodes/types";
import { humanizeKey } from "../../editor/panels/workflowReviewDiff";
import { isMaskedValue } from "../../workflowRun/secretMarkers";
import {
  type AgentStepTrailEntry,
  parsedArguments,
  toolCallArgumentFields,
  toolCallTitle,
} from "../agentStepTrail";
import { maskAddress } from "./blockCardPrompt";
import { filledIn, hostOf, inWords, recordOf, textsOf } from "./blockResult";
import { nameInAddress } from "./variableRunValue";

type Arguments = Record<string, unknown>;
type What = string | null | ((given: Arguments) => string | null);
/** The past tense, the word after "Tried to", and what stands behind both. */
type Act = [did: string, verb: string, what?: What];

const MAX_CHARS = 200;

function short(value: unknown): string | null {
  const text = filledIn(value)?.replace(/\s+/g, " ").trim();
  return text && text.length > MAX_CHARS
    ? `${text.slice(0, MAX_CHARS)}…`
    : (text ?? null);
}

/** "a request to example.com", or "a request" where the address is missing. */
function withHost(what: string, word: string, address: unknown): string {
  const host = hostOf(address);
  return host ? `${what} ${word} ${host}` : what;
}

function withText(what: string, value: unknown): string {
  const text = short(value);
  return text ? `${what}: ${text}` : what;
}

/** The file's name in an address. The key of an input and a masked address have none. */
export function fileName(address: unknown): string | null {
  const url = filledIn(address);
  return url?.includes("://") && !isMaskedValue(url)
    ? nameInAddress(url)
    : null;
}

const ORDER =
  /^(?:(?:click|press|tap)(?:\s+on)?|(?:choose|enter|extract|fill|find|get|read|return|select|type)(?:\s+(?:in|into|out))?(?=\s+(?:the|an?|this|that)\s))\s+/i;

/** The agent's own words for a thing on the page: "the Send button", or “Send” in quotes. */
function thing(prompt: unknown): string | null {
  const text = short(prompt)?.replace(ORDER, "").replace(/\.$/, "");
  if (!text) return null;
  return /^(?:the|an?|this|that)\s/i.test(text)
    ? text.charAt(0).toLowerCase() + text.slice(1)
    : `“${text}”`;
}

function typed({ value, prompt }: Arguments): string {
  const text = isMaskedValue(value) ? null : short(value);
  const what = text
    ? `“${text}”`
    : isMaskedValue(value)
      ? "a hidden value"
      : "text";
  return `${what} into ${thing(prompt) ?? "a field"}`;
}

// The server puts "a Skyvern skill" in place of the name of a skill that everybody has.
function skill(name: unknown): string {
  const text = short(name);
  if (!text) return "a skill";
  return /^an? /.test(text) ? text : `the skill “${text}”`;
}

const READ_FILE: Act = [
  "Read",
  "read",
  ({ file_url }) => fileName(file_url) ?? "a file",
];
const UPLOAD: Act = ["Uploaded", "upload", "the files of this run"];

// Every tool of the server's agent_step_tool_names.py by its name, and every block by its type.
const ACTS: Record<string, Act> = {
  page_goto: [
    "Opened",
    "open",
    ({ url }) => {
      const address = filledIn(url);
      const shown = address && maskAddress(address, { pathTokens: true });
      return short(shown)?.replace(/\/$/, "") ?? "a page";
    },
  ],
  page_click: [
    "Clicked",
    "click",
    ({ prompt }) => thing(prompt) ?? "on the page",
  ],
  page_fill: ["Typed", "type", typed],
  page_extract: [
    "Read",
    "read",
    ({ prompt }) => {
      const wanted = thing(prompt);
      return wanted ? `the page for ${wanted}` : "the page";
    },
  ],
  read_run_data: [
    "Read",
    "read",
    ({ name }) => {
      const text = short(name);
      return text ? `“${text}” from this run` : "what this run has so far";
    },
  ],
  load_skill: ["Loaded", "load", ({ name }) => skill(name)],
  read_skill_resource: [
    "Read",
    "read",
    ({ name, path }) => {
      const file = short(path);
      return `${file ? `“${file}”` : "a file"} of ${skill(name)}`;
    },
  ],
  fail: ["Ended", "end", "the step without an answer"],
  task: [
    "Did",
    "do",
    ({ navigation_goal, data_extraction_goal }) =>
      withText(
        "a task in the browser",
        filledIn(navigation_goal) ?? data_extraction_goal,
      ),
  ],
  login: ["Signed in", "sign in", ({ url }) => withHost("", "at", url).trim()],
  web_search: [
    "Searched",
    "search",
    ({ query }) => {
      const text = short(query);
      return text ? `the web for “${text}”` : "the web";
    },
  ],
  file_download: [
    "Downloaded",
    "download",
    ({ url }) => withHost("a file", "from", url),
  ],
  code: ["Ran", "run", "code"],
  text_prompt: [
    "Answered",
    "answer",
    ({ prompt }) => withText("a prompt", prompt),
  ],
  download_to_s3: ["Saved", "save", ({ url }) => fileName(url) ?? "a file"],
  upload_to_s3: UPLOAD,
  file_upload: UPLOAD,
  send_email: [
    "Sent",
    "send",
    ({ recipients }) => {
      const people = textsOf(recipients).join(", ");
      return people ? `an email to ${people}` : "an email";
    },
  ],
  file_url_parser: READ_FILE,
  pdf_parser: READ_FILE,
  wait: [
    "Waited",
    "wait",
    ({ wait_sec }) => (typeof wait_sec === "number" ? inWords(wait_sec) : null),
  ],
  http_request: ["Sent", "send", ({ url }) => withHost("a request", "to", url)],
  human_interaction: [
    "Asked",
    "ask",
    ({ instructions }) => withText("a person", instructions),
  ],
  print_page: ["Printed", "print", "the page"],
  pdf_fill: [
    "Filled in",
    "fill in",
    ({ file_url }) => fileName(file_url) ?? "a PDF",
  ],
  split_pdf: [
    "Split",
    "split",
    ({ file_url }) => fileName(file_url) ?? "a PDF",
  ],
  email_inbox: ["Looked", "look", "through the inbox"],
  data_export: [
    "Saved",
    "save",
    ({ file_name }) => `the data as ${short(file_name) ?? "a file"}`,
  ],
  google_sheets_read: ["Read", "read", "rows in Google Sheets"],
  google_sheets_write: ["Wrote", "write", "rows in Google Sheets"],
};

const APPS: Record<string, string> = {
  gmail: "Gmail",
  google_calendar: "Google Calendar",
  google_drive: "Google Drive",
  google_sheets: "Google Sheets",
  onedrive: "OneDrive",
  outlook: "Outlook",
  powerbi: "Power BI",
};

// An App Action is called "<app>__<action>". The name of the app follows each of these.
const APP_ACTS: Record<string, Act & { 2: string }> = {
  add_guests: ["Added", "add", "guests to an event in"],
  archive_email: ["Archived", "archive", "an email in"],
  create_event: ["Created", "create", "an event in"],
  create_file: ["Created", "create", "a file in"],
  create_folder: ["Created", "create", "a folder in"],
  download_files: ["Downloaded", "download", "files from"],
  download_from_drive: ["Downloaded", "download", "files from"],
  find_events: ["Looked", "look", "for events in"],
  get_event: ["Read", "read", "an event in"],
  label_email: ["Labeled", "label", "an email in"],
  list_folder: ["Listed", "list", "the files of a folder in"],
  mark_email_read: ["Marked", "mark", "an email as read in"],
  move_email: ["Moved", "move", "an email in"],
  move_file: ["Moved", "move", "a file in"],
  query: ["Ran", "run", "a query in"],
  read_file: ["Read", "read", "a file in"],
  read_inbox: ["Looked", "look", "through the inbox in"],
  read_rows: ["Read", "read", "rows in"],
  search: ["Looked", "look", "for files in"],
  send_email: ["Sent", "send", "an email with"],
  upload_files: ["Uploaded", "upload", "files to"],
  write_rows: ["Wrote", "write", "rows in"],
};

function actOf({ tool, block_type }: AgentStepTrailEntry["call"]): Act {
  const [app = "", action = ""] = tool.split("__");
  const appAct = APPS[app] && APP_ACTS[action];
  if (appAct) return [appAct[0], appAct[1], `${appAct[2]} ${APPS[app]}`];
  const known = ACTS[tool] ?? (block_type && ACTS[block_type]);
  if (known) return known;
  // The server can have a tool that this page does not know yet.
  if (tool !== "run_block") return ["Used", "use", `“${humanizeKey(tool)}”`];
  const title = block_type && workflowBlockTitle[block_type];
  return ["Ran", "run", title ? `“${title}”` : "a block"];
}

/** The name of a call on the run page: "File Parser", "Go to URL", and for an App Action its app, "Google Sheets". */
export function callName(call: AgentStepTrailEntry["call"]): string {
  const [app = ""] = call.tool.split("__");
  return APPS[app] ?? toolCallTitle(call);
}

/** What the agent gave a call first. An address keeps its secrets: "https://example.com/?item=••••". */
export function callSummary(call: AgentStepTrailEntry["call"]): string {
  const [[name, value] = ["", ""]] = toolCallArgumentFields(call);
  return /url$/.test(name) ? maskAddress(value, { pathTokens: true }) : value;
}

/** What a call did, for a call that brings no words of its own: "Opened example.com", "Tried to open example.com". */
export function agentCallWords(
  call: AgentStepTrailEntry["call"],
  status: Status,
): string {
  const [did, verb, what] = actOf(call);
  const start =
    status === Status.Completed
      ? did
      : status === Status.Skipped
        ? `Didn't ${verb}`
        : `Tried to ${verb}`;
  const rest =
    typeof what === "function" ? what(recordOf(parsedArguments(call))) : what;
  return rest ? `${start} ${rest}` : start;
}
