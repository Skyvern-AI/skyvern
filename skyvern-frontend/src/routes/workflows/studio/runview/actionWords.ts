import { getReadableActionType, type ActionsApiResponse } from "@/api/types";
import { statusIsAFailureType } from "@/routes/tasks/types";
import { isRecord } from "@/util/utils";
import { getActionDisplayStatus } from "../../components/actionStatus";
import type { WorkflowBlockType } from "../../types/workflowTypes";
import { taskV3CallText } from "../../workflowBlockUtils";
import { isMaskedValue } from "../../workflowRun/secretMarkers";
import { maskAddress } from "./blockCardPrompt";
import { hostOf, inWords, textOf } from "./blockResult";

export const HIDDEN = "••••••••";
const WITHHELD = "Input value withheld.";
const markers =
  /\*{5,}|\[REDACTED_SECRET[^\]\n]*\]|\[redacted\]|placeholder_[a-z0-9]{4}|<redacted (?:otp|input) value>/gi;

export function safeWords(value: unknown): string | null {
  const text = textOf(value);
  if (!text) return null;
  if (
    isMaskedValue(text.trim()) ||
    text.includes(WITHHELD) ||
    text.match(markers)
  )
    return HIDDEN;
  return text.replace(/https?:\/\/[^\s"<>]+/gi, (url) =>
    maskAddress(url, { pathTokens: true }),
  );
}

export function safeSentence(value: unknown) {
  return safeWords(
    textOf(value)
      ?.replace(/Input value withheld\./g, "")
      .replace(markers, HIDDEN)
      .trim(),
  );
}

export function canCopy(value: string) {
  return !value.includes("••••");
}

// The agent types a saved login's code by its placeholder.
const savedCode = /^placeholder_[a-z0-9]+_totp$/i;

export function typedCode(action: ActionsApiResponse) {
  return (
    action.action_type === "verification_code" ||
    action.text === "<redacted otp value>" ||
    savedCode.test(action.text ?? "")
  );
}

// The server hides a saved login. A password from an ordinary input arrives as it was typed.
const passwordName =
  /passw|passcode|passphrase|kennwort|mot de passe|contraseñ|senha|wachtwoord/i;

// "Confirm" alone doesn't say what goes in.
const repeatName = /^(?:confirm|repeat|re-?enter|re-?type|verify|again)$/i;

function intoPasswordField(action: ActionsApiResponse, name: string | null) {
  const { target } = action;
  if (
    target?.kind === "password" ||
    action.skyvern_element_data?.attributes?.type === "password"
  )
    return true;
  if (target && !target.name) return false;
  return passwordName.test(
    name && !repeatName.test(name)
      ? name
      : [action.intention, action.reasoning].filter(Boolean).join(" "),
  );
}

function hideTyped(text: string | null, typed: string | null) {
  if (!text || !typed) return text;
  return text.split(typed).reduce((before, after) => {
    // A short value can also be a part of another word.
    const inWord =
      typed.length < 4 &&
      (/[\p{L}\p{N}]$/u.test(before) || /^[\p{L}\p{N}]/u.test(after));
    return before + (inWord ? typed : HIDDEN) + after;
  });
}

// A cached script puts these words in front of its prompt, a field's name in capitals, or a selector.
const scripted = /^Script execution(?:: |$)/;

function reasonOf({ reasoning, intention }: ActionsApiResponse) {
  if (!reasoning || !scripted.test(reasoning)) return reasoning;
  if (intention?.trim()) return intention;
  const label = reasoning.replace(scripted, "");
  return /^[\p{Lu}\p{N}][\p{L}\p{N} ]*$/u.test(label) ? label : null;
}

const verbs: Record<string, [string, string, string | null]> = {
  click: ["Clicked", "click", "on the page"],
  hover: ["Hovered over", "hover over", "an item"],
  input_text: ["Typed", "type", "text"],
  paste_text: ["Pasted", "paste", "text"],
  clear: ["Cleared", "clear", "a text field"],
  select_option: ["Picked", "pick", "an option"],
  upload_file: ["Added", "add", "a file"],
  download_file: ["Downloaded", "download", "a file"],
  goto_url: ["Opened", "open", "a page"],
  complete: ["Finished", "finish", null],
  sign_in: ["Signed in", "sign in", null],
  terminate: ["Stopped", "stop", null],
  wait: ["Waited", "wait", "for the page"],
  solve_captcha: ["Ran", "run", "the captcha solver"],
  extract: ["Read", "read", "the page"],
  reload_page: ["Reloaded", "reload", "the page"],
  keypress: ["Pressed", "press", "a key"],
  scroll: ["Scrolled", "scroll", "the page"],
  move: ["Moved", "move", "the mouse"],
  null_action: ["Took", "take", "a picture of the page"],
  verification_code: ["Typed", "type", "the code"],
  drag: ["Dragged", "drag", "an item"],
  close_page: ["Closed", "close", "a tab"],
  new_tab: ["Opened", "open", "a tab"],
  switch_tab: ["Switched", "switch", "to another tab"],
  go_back: ["Went", "go", "back a page"],
  go_forward: ["Went", "go", "forward a page"],
  execute_js: ["Ran", "run", "a script on the page"],
};

function duration({ started_at, finished_at }: ActionsApiResponse) {
  if (!started_at || !finished_at) return null;
  const seconds = Math.round(
    (Date.parse(finished_at) - Date.parse(started_at)) / 1000,
  );
  return seconds >= 0 ? inWords(seconds) : null;
}

function navigationError(response: string | null) {
  const text = response?.trim();
  if (!text) return null;
  const status = text.match(/\bHTTP\s+([45]\d\d)\b/i)?.[1];
  if (status) return `The website answered with error ${status}.`;
  if (
    /^(?:https?:\/\/|about:|HTTP\b|same page\b|page changed\b|dead end\b)|->|\(HTTP\b/i.test(
      text,
    ) ||
    !/^\p{L}.*\s\p{L}/su.test(text)
  )
    return null;
  return safeSentence(text);
}

function actionError(
  action: ActionsApiResponse,
  recorded: boolean,
  taskV3: boolean,
  secret: boolean,
) {
  const reasons = (Array.isArray(action.errors) ? action.errors : [])
    .map((e) => safeSentence(e?.reasoning))
    .filter(Boolean)
    .join("\n");
  if (reasons) return reasons;
  // A failed fill quotes what it typed.
  if (recorded && !secret && !typedCode(action))
    return safeSentence(action.response);
  if (taskV3 && action.action_type === "goto_url")
    return navigationError(action.response);
  return null;
}

function actionVerb(type: string, status: string, failed: boolean) {
  const forms = verbs[type];
  if (!Array.isArray(forms)) return getReadableActionType(type);
  const [past, base] = forms;
  if (failed) return "Tried to " + base;
  if (status === "skipped") return "Didn't " + base;
  if (["pending", "created", "queued", "running"].includes(status))
    return base.charAt(0).toUpperCase() + base.slice(1);
  return past;
}

function openedSite(action: ActionsApiResponse) {
  const site = safeWords(action.opened_site)?.trim();
  if (site) return hostOf(site) ?? site;
  // Older rows of an account without recordings name it only in the response.
  return safeWords(hostOf(action.response?.split(" ")[0]));
}

export function actionWords(
  action: ActionsApiResponse,
  blockType: WorkflowBlockType,
) {
  const type: string = action.action_type;
  const failed =
    statusIsAFailureType(action) && type !== "terminate" && type !== "wait";
  const skipped = action.status === "skipped";
  const code = typedCode(action);
  const { target } = action;
  const targetName = safeWords(target?.name);
  const phrase = target && !targetName ? target.phrase : null;
  const click =
    type === "click" || type === "left_mouse" || type === "checkbox";
  const taskV3 = taskV3CallText(action.description) !== null;
  // V3 records a page transition in response, even when the input was empty.
  const recorded =
    !taskV3 &&
    (action.created_by === "script" ||
      (isRecord(action.output) && "code_line" in action.output));
  const typing = type === "input_text" || type === "paste_text";
  const field =
    code || typing || type === "select_option" || type === "upload_file";
  // A file field's name often says only how to add a file, such as "Choose file".
  const rawName =
    field && !code && type !== "upload_file" && !phrase
      ? (targetName ?? safeWords(action.input_or_select_context?.field))
      : null;
  const name = rawName?.replace(/[:*\s]+$/, "").trim() || null;
  const withheld =
    code ||
    action.reasoning?.trim() === WITHHELD ||
    (typing &&
      !action.text &&
      (isMaskedValue(action.response) || isMaskedValue(action.reasoning)));
  const clear = typing && taskV3 && action.text === "" && !withheld;
  const secret =
    typing &&
    !clear &&
    (blockType === "login" || intoPasswordField(action, name));
  const typed = secret
    ? (textOf(action.text) ?? textOf(action.response))
    : null;
  const reason = hideTyped(safeSentence(reasonOf(action)), typed);
  // A row from before its target was saved says only in this sentence what the action was on.
  const sentence =
    taskV3 && !target && !code && !clear && type !== "goto_url"
      ? hideTyped(safeSentence(action.intention), typed)
      : null;
  const terminal = type === "complete" || type === "terminate";
  let verbType = type;
  if (code) verbType = "verification_code";
  else if (clear) verbType = "clear";
  else if (click) verbType = "click";
  else if (type === "complete" && blockType === "login") verbType = "sign_in";
  const verb = actionVerb(verbType, action.status, failed);
  const response = recorded && !failed ? safeWords(action.response) : null;
  let value: string | null = null;
  let fallback = verbs[verbType]?.[2] ?? null;
  if (code) {
    value = HIDDEN;
  } else if (clear) {
    value = name;
  } else if (typing) {
    value = withheld || secret ? HIDDEN : (safeWords(action.text) ?? response);
  } else if (type === "select_option") {
    value =
      safeWords(action.option?.label) ??
      safeWords(action.option?.value) ??
      response;
  } else if (click || type === "hover" || type === "drag") {
    value = targetName;
    fallback = phrase ?? (type === "checkbox" ? "a checkbox" : fallback);
  } else if (type === "upload_file" || type === "download_file") {
    value = safeWords(action.file_name);
  } else if (type === "goto_url") {
    value = openedSite(action);
  } else if (type === "keypress") {
    value = safeWords(action.pressed_key);
  } else if (type === "wait") {
    const seconds = action.wait_seconds;
    fallback =
      (seconds != null && Number.isFinite(seconds) && seconds >= 0
        ? safeWords(inWords(seconds))
        : duration(action)) ?? fallback;
  }
  return {
    verbType,
    verb,
    value,
    fallback,
    captchaTime:
      type === "solve_captcha" && !failed && !skipped ? duration(action) : null,
    field,
    fieldName: clear ? null : name,
    fieldPhrase:
      field && !code && !clear && !name && type !== "upload_file"
        ? phrase
        : null,
    kind: target?.kind ?? (type === "checkbox" ? "checkbox" : undefined),
    click,
    code,
    secret,
    terminal,
    failed,
    skipped,
    indicator: skipped
      ? action.status
      : failed || type === "terminate"
        ? getActionDisplayStatus(action)
        : null,
    reason,
    sentence,
    error: failed
      ? hideTyped(actionError(action, recorded, taskV3, secret), typed)
      : null,
    copy: typing && !clear && value && canCopy(value) ? value : null,
    preposition: type === "select_option" ? "in" : "into",
    leadWithReason: terminal || (click && !value && !sentence),
    showReason:
      !terminal &&
      !code &&
      !sentence &&
      type !== "goto_url" &&
      !(field ? name : value),
  };
}

export type ActionWords = ReturnType<typeof actionWords>;

const httpError = /^The website answered with (error [45]\d\d)\.$/;

export function listLine(words: ActionWords) {
  const {
    verbType: type,
    verb,
    value,
    fieldName,
    fallback,
    error,
    reason,
  } = words;
  if (
    words.sentence ||
    !Array.isArray(verbs[type]) ||
    type === "execute_js" ||
    type === "null_action"
  )
    return null;
  if (!value && !fieldName) {
    if (type === "goto_url" || type === "keypress") return null;
    if ((words.click || type === "hover" || type === "drag") && !words.kind)
      return null;
    if (words.field && type !== "clear" && type !== "upload_file") return null;
  }

  const label = words.code ? "Code" : fieldName;
  const fieldFirst = !!(label && value && !words.failed && !words.skipped);
  const parts: { text: string; strong: boolean }[] = [];
  if (label && fieldFirst) {
    parts.push({
      text: label.endsWith("?") ? label : label + ":",
      strong: false,
    });
  } else {
    parts.push({ text: verb, strong: words.terminal });
    if (fallback && (!value || words.code))
      parts.push({
        text: fallback,
        strong: type === "wait" && fallback !== verbs.wait?.[2],
      });
  }
  if (value) parts.push({ text: value, strong: true });
  if (fieldName && !fieldFirst) {
    parts.push(
      { text: words.preposition, strong: false },
      { text: fieldName, strong: true },
    );
  }
  const text = parts.map((part) => part.text).join(" ");
  return {
    parts,
    fieldFirst,
    text: error ? text + " → " + error : text,
    error: error?.replace(httpError, "$1"),
    reason,
  };
}

export function actionLine(words: ActionWords, previousReason: string | null) {
  const {
    verb,
    value,
    fieldName,
    reason,
    sentence,
    fallback,
    failed,
    terminal,
    code,
  } = words;
  if (sentence && !value)
    return {
      label: sentence,
      detail: null,
      note: failed ? words.error : null,
    };
  const useVerb = failed || words.skipped;
  const label = useVerb ? verb : code ? "Code" : (fieldName ?? verb);
  let detail = terminal ? reason : (value ?? fallback);
  if (fieldName && useVerb)
    detail = [detail, words.preposition, fieldName].join(" ");
  const note = failed
    ? (words.error ?? sentence)
    : (sentence ??
      (words.showReason && reason !== previousReason ? reason : null));
  return { label, detail, note };
}
