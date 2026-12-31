import { createContext } from "react";

import { artifactIdFromContentUrl } from "@/api/artifactUrls";
import { statusIsFinalized } from "@/routes/tasks/types";
import { isRecord } from "@/util/utils";
import {
  isBlockItem,
  type WorkflowRunBlock,
  type WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type {
  Parameter,
  WorkflowBlock,
  WorkflowParameter,
} from "../../types/workflowTypes";
import { visitWorkflowBlocks } from "../../workflowBlockUtils";
import { isEmptyRunValue } from "../runProjections";
import {
  isCappedValue,
  isTruncationMarker,
} from "../../workflowRun/responseValueCaps";
import {
  isMaskedValue,
  isSecretInput,
  SECRET_PARAMETER_TYPES,
  sensitiveValueLeaves,
} from "../../workflowRun/secretMarkers";
import type { WorkflowRunOverviewActiveElement } from "../../workflowRun/WorkflowRunOverview";
import { MASK } from "./blockCardPrompt";
import { closeIfPdf, withDots } from "./filledPdf";

type RunParameterEntry = [string, unknown, WorkflowParameter?];

type PathSegment = string | number;

// Where a pill's value is shown: an Inputs row and the path inside it, or an Outputs path (section label, group titles, field path).
type PillTarget =
  | { view: "inputs"; key: string; path: Array<PathSegment> }
  | { view: "outputs"; blockId: string | null; path: Array<PathSegment> };

type RunValueSources = {
  workflowRunId: string | null;
  workflowId: string | null;
  workflowPermanentId: string | null;
  workflowTitle: string | null;
  browserSessionId: string | null;
  definitionParameters: Array<Parameter>;
  definitionBlocks: Array<WorkflowBlock>;
  timeline: Array<WorkflowRunTimelineItem>;
  activeItem: WorkflowRunOverviewActiveElement;
  // Labels of the block sections the Outputs tab renders.
  outputSections?: ReadonlySet<string>;
  runOutputs?: Record<string, unknown> | null;
  // Whether dots stand in place of what this step wrote into its file.
  hidesValuesOf?: (workflowRunBlockId: string) => boolean;
  showValue?: (target: PillTarget) => void;
};

type RunValueScope = Omit<RunValueSources, "activeItem" | "showValue"> & {
  inputs: Array<RunParameterEntry>;
  selectedBlock: WorkflowRunBlock | null;
};

type PillResolution =
  | { kind: "value"; text: string; mono: boolean; note: string | null }
  | { kind: "credential"; ids: Array<string> }
  | { kind: "hidden"; note: string }
  | { kind: "missing"; text: string }
  | { kind: "none" }
  | {
      kind: "expression";
      input: { key: string; resolution: PillResolution };
    };

const RunValueSourcesContext = createContext<RunValueSources | null>(null);

const VALUE_HEADING = "Value in this run";
const CREDENTIAL_HEADING = "Credential ID";
const CONFIGURED_CREDENTIALS_HEADING = "Configured credentials";
const CONFIGURED_CREDENTIALS_NOTE = "The run used one of these";
const HIDDEN_SECRET = "Secret or redacted value";
const HIDDEN_CREDENTIAL = "Credential values are never shown";
const HIDDEN_UNDECLARED = "Sensitivity unknown";
const HIDDEN_OTHER = "Value not shown";
const OUT_OF_SCOPE = "Not available for this block";
const TOO_LARGE = "Too large to show";
const CAPPED_NOTE = "Too large to show in full";
const MAX_TEXT_LENGTH = 500;

const hidden = (note: string): PillResolution => ({ kind: "hidden", note });
const missing = (text: string): PillResolution => ({ kind: "missing", text });
const NONE: PillResolution = { kind: "none" };
const credential = (ids: Array<string>): PillResolution => ({
  kind: "credential",
  ids,
});

function parseReference(reference: string): {
  root: string;
  path: Array<PathSegment> | null;
} {
  const trimmed = reference
    .trim()
    .replace(/^-\s+|\s+-$/g, "")
    .trim();
  const root = trimmed.match(/^[A-Za-z_]\w*/)?.[0] ?? "";
  if (!root) return { root, path: null };
  const path: Array<PathSegment> = [];
  let rest = trimmed.slice(root.length);
  while ((rest = rest.trimStart())) {
    const attribute = rest.match(/^\.\s*([A-Za-z_]\w*)/);
    const index = rest.match(/^\[\s*(\d+)\s*\]/) ?? rest.match(/^\.\s*(\d+)\b/);
    const key = rest.match(/^\[\s*(['"])(.*?)\1\s*\]/);
    if (attribute) {
      path.push(attribute[1]!);
      rest = rest.slice(attribute[0].length);
    } else if (index) {
      path.push(Number(index[1]));
      rest = rest.slice(index[0].length);
    } else if (key) {
      path.push(key[2]!);
      rest = rest.slice(key[0].length);
    } else {
      return { root, path: null };
    }
  }
  return { root, path };
}

const ABSENT = Symbol("absent");

function valueAtPath(
  value: unknown,
  path: Array<PathSegment>,
  // What stands in place of each part on the way.
  shown: (part: unknown) => unknown = (part) => part,
): unknown {
  let current = shown(value);
  for (const segment of path) {
    if (typeof segment === "number" && Array.isArray(current)) {
      if (segment >= current.length) return ABSENT;
      current = shown(current[segment]);
    } else if (
      isRecord(current) &&
      Object.prototype.hasOwnProperty.call(current, String(segment))
    ) {
      current = shown(current[String(segment)]);
    } else {
      return ABSENT;
    }
  }
  return current;
}

const URL_PATTERN = /^(?:https?|s3|file):\/\//i;
const UPLOADED_FILE_ID = /^file_\d{1,20}$/;

function fileName(url: string): string {
  try {
    const parsed = new URL(url);
    const segments = parsed.pathname.split("/").filter(Boolean);
    const last = segments[segments.length - 1];
    return last ? decodeURIComponent(last) : parsed.hostname;
  } catch {
    return url.split(/[?#]/)[0]!.split("/").filter(Boolean).pop() ?? "";
  }
}

// A stored file address carries a signature in its query string, so a link is shown by its file name only.
export function withFileNames(value: unknown): unknown {
  if (typeof value === "string") {
    return URL_PATTERN.test(value) ? fileName(value) : value;
  }
  if (Array.isArray(value)) return value.map(withFileNames);
  if (isRecord(value)) {
    if (typeof value.url === "string" && "filename" in value) {
      return typeof value.filename === "string" && value.filename
        ? value.filename
        : fileName(value.url);
    }
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, withFileNames(item)]),
    );
  }
  return value;
}

function isEmpty(value: unknown): boolean {
  return (
    value === null ||
    value === undefined ||
    value === "" ||
    (Array.isArray(value) && value.length === 0) ||
    (isRecord(value) && Object.keys(value).length === 0)
  );
}

function shownValue(
  value: unknown,
  scope: RunValueScope,
  { files }: { files: boolean },
): PillResolution {
  if (value === ABSENT) return NONE;
  if (isTruncationMarker(value)) return missing(TOO_LARGE);
  if (isMaskedValue(value, sensitiveInputLeaves(scope))) {
    return hidden(HIDDEN_SECRET);
  }
  if (isEmpty(value)) {
    return { kind: "value", text: "Empty", mono: false, note: null };
  }
  const shown = files ? withFileNames(value) : value;
  const full =
    typeof shown === "string" ? shown : JSON.stringify(shown, null, 2);
  return {
    kind: "value",
    text:
      full.length > MAX_TEXT_LENGTH
        ? `${full.slice(0, MAX_TEXT_LENGTH)}…`
        : full,
    mono: typeof shown === "object" && shown !== null,
    note: isCappedValue(value) ? CAPPED_NOTE : null,
  };
}

function sensitiveInputLeaves(scope: RunValueScope): Array<string> {
  return scope.inputs.flatMap(([, value, parameter]) =>
    isSecretInput(parameter) ? sensitiveValueLeaves(value) : [],
  );
}

function inputCredentialId(
  [, value, parameter]: RunParameterEntry,
  scope: RunValueScope,
): string | null {
  return parameter &&
    !isSecretInput(parameter) &&
    typeof value === "string" &&
    value.trim() &&
    !isMaskedValue(value, sensitiveInputLeaves(scope))
    ? value
    : null;
}

// The backend renders a vault id as a template, or swaps in the value of a parameter it names.
function literalCredentialId(
  value: string | null | undefined,
  scope: RunValueScope,
): string | null {
  return value &&
    value.trim() &&
    !/\{[{%#]/.test(value) &&
    !scope.definitionParameters.some((parameter) => parameter.key === value) &&
    !scope.inputs.some(([name]) => name === value) &&
    !isMaskedValue(value, sensitiveInputLeaves(scope))
    ? value
    : null;
}

const single = (id: string | null) => (id ? [id] : null);

// The primary mirrors resolve_credential_parameter_binding. The client cannot tell which pool member or fallback
// a run used, so every configured id is listed; one that cannot be read, or a primary the server blanked, hides the list.
function credentialIdsOf(
  parameter: Parameter,
  scope: RunValueScope,
): Array<string> | null {
  switch (parameter.parameter_type) {
    case "credential": {
      const bound = scope.inputs.find(
        ([name]) => name === parameter.credential_id,
      );
      if (!parameter.credential_id) return null;
      const ids = [
        bound
          ? inputCredentialId(bound, scope)
          : literalCredentialId(parameter.credential_id, scope),
        ...[
          ...(parameter.credential_ids ?? []),
          ...(parameter.fallback_credential_ids ?? []),
        ].map((id) => literalCredentialId(id, scope)),
      ];
      const read = ids.filter((id): id is string => id !== null);
      return read.length > 0 && read.length === ids.length
        ? [...new Set(read)]
        : null;
    }
    case "bitwarden_login_credential":
    case "bitwarden_credit_card_data":
      return single(literalCredentialId(parameter.bitwarden_item_id, scope));
    case "onepassword":
      return single(literalCredentialId(parameter.item_id, scope));
    default:
      return null;
  }
}

function resolveInput(
  entry: RunParameterEntry,
  path: Array<PathSegment>,
  scope: RunValueScope,
): PillResolution {
  const [, value, parameter] = entry;
  if (!parameter) return hidden(HIDDEN_UNDECLARED);
  if (parameter.workflow_parameter_type === "credential_id") {
    const id = inputCredentialId(entry, scope);
    return id ? credential([id]) : hidden(HIDDEN_CREDENTIAL);
  }
  if (isSecretInput(parameter)) return hidden(HIDDEN_SECRET);
  return shownValue(valueAtPath(value, path), scope, {
    files: parameter.workflow_parameter_type === "file_url",
  });
}

function timelineRows(
  items: Array<WorkflowRunTimelineItem>,
): Array<WorkflowRunBlock> {
  return items.flatMap((item) => [
    ...(isBlockItem(item) ? [item.block, ...(item.task_v2_blocks ?? [])] : []),
    ...timelineRows(item.children),
  ]);
}

const attemptOf = (row: WorkflowRunBlock) => row.attempt_number ?? 1;
const createdAt = (row: WorkflowRunBlock) => Date.parse(row.created_at);

function latest(rows: Array<WorkflowRunBlock>): WorkflowRunBlock | null {
  return rows.reduce<WorkflowRunBlock | null>(
    (best, row) => (!best || createdAt(row) > createdAt(best) ? row : best),
    null,
  );
}

// The row whose output the selected block read: its own iteration's sibling, else the latest earlier row.
function sourceRow(
  label: string,
  scope: RunValueScope,
): WorkflowRunBlock | null {
  const selected = scope.selectedBlock;
  const rows = timelineRows(scope.timeline).filter(
    (row) =>
      row.label === label &&
      (scope.workflowRunId === null ||
        row.workflow_run_id === scope.workflowRunId) &&
      (!selected ||
        (row.workflow_run_block_id !== selected.workflow_run_block_id &&
          attemptOf(row) === attemptOf(selected) &&
          createdAt(row) <= createdAt(selected))),
  );
  if (!selected) return latest(rows);
  const sibling = rows.filter(
    (row) =>
      row.parent_workflow_run_block_id ===
        selected.parent_workflow_run_block_id &&
      row.current_index === selected.current_index,
  );
  return latest(sibling.length ? sibling : rows);
}

function blockLabels(scope: RunValueScope): Set<string> {
  const labels = new Set<string>();
  visitWorkflowBlocks(scope.definitionBlocks, (block) => {
    labels.add(block.label);
  });
  for (const row of timelineRows(scope.timeline)) {
    if (row.label) labels.add(row.label);
  }
  return labels;
}

function resolveBlockOutput(
  label: string,
  asReference: boolean,
  path: Array<PathSegment>,
  scope: RunValueScope,
): PillResolution {
  const row = sourceRow(label, scope);
  if (!row) return NONE;
  let output: unknown = row.output;
  if (output === null || output === undefined) {
    return row.status && statusIsFinalized({ status: row.status })
      ? shownValue(valueAtPath(null, path), scope, { files: true })
      : NONE;
  }
  // build_block_result stores a string output as {"value": ...}; the run's outputs keep the string itself.
  const registered = scope.runOutputs?.[`${label}_output`];
  if (
    path.length === 0 &&
    typeof registered === "string" &&
    !isMaskedValue(registered) &&
    isRecord(output) &&
    Object.keys(output).length === 1 &&
    typeof output.value === "string"
  ) {
    output = output.value;
  }
  // `{{ label.output }}` reads the extracted information, as register_block_reference_variable aliases it.
  if (asReference && isRecord(output) && "extracted_information" in output) {
    output = { ...output, output: output.extracted_information };
  }
  const shown = shownValue(valueAtPath(output, path), scope, { files: true });
  if (
    shown.kind !== "value" ||
    !scope.hidesValuesOf?.(row.workflow_run_block_id)
  ) {
    return shown;
  }
  const closed = valueAtPath(output, path, closeIfPdf);
  // A closed PDF without form fields has other names for them.
  return shownValue(closed === ABSENT ? MASK : withDots(closed), scope, {
    files: true,
  });
}

function loopItem(scope: RunValueScope): unknown {
  const selected = scope.selectedBlock;
  if (!selected || selected.current_index === null) return ABSENT;
  const loop = timelineRows(scope.timeline).find(
    (row) =>
      row.workflow_run_block_id === selected.parent_workflow_run_block_id,
  );
  const values = loop?.loop_values;
  if (Array.isArray(values) && selected.current_index < values.length) {
    return values[selected.current_index];
  }
  return selected.current_value ?? ABSENT;
}

type RootSource =
  | { kind: "input"; entry: RunParameterEntry }
  | { kind: "block"; label: string; asReference: boolean }
  | { kind: "loop_index" }
  | { kind: "loop_item" }
  | { kind: "fixed"; resolution: PillResolution };

function classifyRoot(
  root: string,
  path: Array<PathSegment>,
  scope: RunValueScope,
): RootSource {
  const fixed = (resolution: PillResolution): RootSource => ({
    kind: "fixed",
    resolution,
  });
  const declared = scope.definitionParameters.find(
    (parameter) => parameter.key === root,
  );
  if (declared && SECRET_PARAMETER_TYPES.has(declared.parameter_type)) {
    const ids = credentialIdsOf(declared, scope);
    return fixed(ids ? credential(ids) : hidden(HIDDEN_CREDENTIAL));
  }
  if (declared?.parameter_type === "context") {
    return fixed(hidden(HIDDEN_OTHER));
  }
  const entry = scope.inputs.find(([name]) => name === root);
  if (entry) return { kind: "input", entry };
  if (declared?.parameter_type === "workflow") {
    return fixed(
      declared.workflow_parameter_type === "credential_id"
        ? hidden(HIDDEN_CREDENTIAL)
        : NONE,
    );
  }
  const runField = (value: string | null) =>
    fixed(
      path.length || value === null
        ? NONE
        : shownValue(value, scope, { files: false }),
    );
  switch (root) {
    case "current_index":
      return { kind: "loop_index" };
    case "current_value":
    case "current_item":
      return { kind: "loop_item" };
    case "workflow_run_id":
      return runField(scope.workflowRunId);
    case "workflow_id":
      return runField(scope.workflowId);
    case "workflow_permanent_id":
      return runField(scope.workflowPermanentId);
    case "workflow_title":
      return runField(scope.workflowTitle);
    case "browser_session_id":
      return runField(scope.browserSessionId);
    case "current_date":
      return fixed(NONE);
  }
  const labels = blockLabels(scope);
  if (labels.has(root)) {
    return { kind: "block", label: root, asReference: true };
  }
  const outputLabel = root.endsWith("_output") ? root.slice(0, -7) : null;
  if (
    outputLabel &&
    (labels.has(outputLabel) || declared?.parameter_type === "output")
  ) {
    return { kind: "block", label: outputLabel, asReference: false };
  }
  return fixed(NONE);
}

function referenceRoot(reference: string): string {
  return parseReference(reference).root;
}

function resolveRoot(
  root: string,
  path: Array<PathSegment>,
  scope: RunValueScope,
): PillResolution {
  const source = classifyRoot(root, path, scope);
  switch (source.kind) {
    case "input":
      return resolveInput(source.entry, path, scope);
    case "block":
      return resolveBlockOutput(source.label, source.asReference, path, scope);
    case "loop_index": {
      const index = scope.selectedBlock?.current_index;
      return path.length || index === null || index === undefined
        ? NONE
        : { kind: "value", text: String(index), mono: false, note: null };
    }
    case "loop_item":
      return shownValue(valueAtPath(loopItem(scope), path), scope, {
        files: true,
      });
    case "fixed":
      return source.resolution;
  }
}

function isOutOfScope(scope: RunValueScope): boolean {
  return Boolean(
    scope.selectedBlock &&
    scope.workflowRunId !== null &&
    scope.selectedBlock.workflow_run_id !== scope.workflowRunId,
  );
}

function resolveVariableRunValue(
  reference: string,
  scope: RunValueScope,
): PillResolution {
  if (isOutOfScope(scope)) return missing(OUT_OF_SCOPE);
  const { root, path } = parseReference(reference);
  const declared = scope.definitionParameters.find(
    (parameter) => parameter.key === root,
  );
  if (
    path !== null ||
    SECRET_PARAMETER_TYPES.has(declared?.parameter_type ?? "")
  ) {
    return resolveRoot(root, path ?? [], scope);
  }
  const entry = scope.inputs.find(([name]) => name === root);
  return entry
    ? {
        kind: "expression",
        input: { key: root, resolution: resolveInput(entry, [], scope) },
      }
    : NONE;
}

type RunFile = { name: string | null; address: string };

function fileInRecord(value: Record<string, unknown>): RunFile | null {
  const address = value.url ?? value.s3uri ?? value.artifact_url;
  const name = value.filename ?? value.file_name;
  return typeof address === "string" && address
    ? { address, name: typeof name === "string" && name ? name : null }
    : null;
}

function fileInValue(value: unknown): RunFile | null {
  if (typeof value === "string") {
    return value.trim() ? { address: value.trim(), name: null } : null;
  }
  if (Array.isArray(value)) return fileInValue(value[0]);
  if (!isRecord(value)) return null;
  // The server reads a downloaded file before any other address in the value.
  return (
    fileInValue(value.downloaded_files) ??
    fileInRecord(value) ??
    fileInValue(value.downloaded_file_urls ?? value.value)
  );
}

// The address of a stored file does not tell its name. The block that made the file does.
function nameInTimeline(
  address: string,
  { timeline }: RunValueScope,
): string | null {
  const id = artifactIdFromContentUrl(address);
  if (!id) return null;
  return (
    timelineRows(timeline)
      .flatMap(({ output }) =>
        isRecord(output)
          ? [output, output.downloaded_files, output.documents].flat()
          : [],
      )
      .map((item) => (isRecord(item) ? fileInRecord(item) : null))
      .find((file) => artifactIdFromContentUrl(file?.address) === id)?.name ??
    null
  );
}

function nameInAddress(address: string): string | null {
  const name = artifactIdFromContentUrl(address)
    ? new URL(address).searchParams.get("artifact_name")
    : // Our storage puts an id before the name of an uploaded file.
      fileName(address).replace(/^file_\d+(?:_|$)/, "");
  return name || null;
}

/** The file that a block's setting named in this run. Null when that is a secret, or no file. */
function resolveRunFile(setting: string, scope: RunValueScope): RunFile | null {
  if (isOutOfScope(scope)) return null;
  const text = setting.trim();
  const readValue = (): unknown => {
    if (URL_PATTERN.test(text)) return text.includes("{{") ? null : text;
    const { root, path } = parseReference(
      /^\{\{([\s\S]*)\}\}$/.exec(text)?.[1] ?? text,
    );
    if (!path) return null;
    const source = classifyRoot(root, path, scope);
    switch (source.kind) {
      case "input": {
        const [, value, parameter] = source.entry;
        return !parameter ||
          isSecretInput(parameter) ||
          parameter.workflow_parameter_type === "credential_id"
          ? null
          : valueAtPath(value, path);
      }
      case "block": {
        const output = sourceRow(source.label, scope)?.output;
        return valueAtPath(
          source.asReference &&
            isRecord(output) &&
            "extracted_information" in output
            ? { ...output, output: output.extracted_information }
            : output,
          path,
        );
      }
      case "loop_item":
        return valueAtPath(loopItem(scope), path);
      default:
        return UPLOADED_FILE_ID.test(text) ? text : null;
    }
  };
  const found = fileInValue(readValue());
  if (!found) return null;
  const { address } = found;
  const file = {
    address,
    name:
      found.name ?? nameInTimeline(address, scope) ?? nameInAddress(address),
  };
  return isMaskedValue(file, sensitiveInputLeaves(scope)) ? null : file;
}

const isLoopRow = (row: WorkflowRunBlock) =>
  row.block_type === "for_loop" || row.block_type === "while_loop";

// The Outputs tab nests a block run inside a loop under the loop's section and an "Iteration N" group.
function outputPaths(
  row: WorkflowRunBlock,
  scope: RunValueScope,
): Array<Array<string>> {
  if (!row.label) return [];
  const rows = timelineRows(scope.timeline);
  const nested = [row.label];
  let child = row;
  for (;;) {
    const parent = rows.find(
      (candidate) =>
        candidate.workflow_run_block_id === child.parent_workflow_run_block_id,
    );
    if (!parent?.label || !isLoopRow(parent) || child.current_index === null) {
      break;
    }
    nested.unshift(parent.label, `Iteration ${child.current_index + 1}`);
    child = parent;
  }
  return nested.length > 1 ? [nested, [row.label]] : [nested];
}

function outputsTarget(
  paths: Array<Array<string>>,
  blockId: string | null,
  fieldPath: Array<PathSegment>,
  scope: RunValueScope,
): PillTarget | null {
  const path = paths.find((candidate) =>
    scope.outputSections?.has(candidate[0]!),
  );
  if (!path) return null;
  return { view: "outputs", blockId, path: [...path, ...fieldPath] };
}

// A pill whose hover says Hidden opens nothing. A credential whose ID the hover shows still opens its row.
function hidesValue(resolution: PillResolution): boolean {
  const shown =
    resolution.kind === "expression"
      ? resolution.input?.resolution
      : resolution;
  return shown?.kind === "hidden";
}

function resolvePillTarget(
  reference: string,
  scope: RunValueScope,
): PillTarget | null {
  if (isOutOfScope(scope)) return null;
  if (hidesValue(resolveVariableRunValue(reference, scope))) return null;
  const { root, path } = parseReference(reference);
  const inputTarget = (
    entry: RunParameterEntry | undefined,
    inner: Array<PathSegment>,
  ): PillTarget | null =>
    entry && !isEmptyRunValue(entry[1])
      ? { view: "inputs", key: entry[0], path: inner }
      : null;
  if (path === null) {
    return inputTarget(
      scope.inputs.find(([name]) => name === root),
      [],
    );
  }
  const source = classifyRoot(root, path, scope);
  switch (source.kind) {
    case "input":
      return inputTarget(source.entry, path);
    case "block": {
      const row = sourceRow(source.label, scope);
      if (!row) return null;
      const [first, ...rest] = path;
      const fieldPath =
        typeof first !== "string"
          ? []
          : [
              source.asReference && first === "output"
                ? "extracted_information"
                : first,
              ...rest,
            ];
      return outputsTarget(
        outputPaths(row, scope),
        row.workflow_run_block_id,
        fieldPath,
        scope,
      );
    }
    case "loop_index":
    case "loop_item": {
      const selected = scope.selectedBlock;
      if (!selected || selected.current_index === null) return null;
      const loop = timelineRows(scope.timeline).find(
        (row) =>
          row.workflow_run_block_id === selected.parent_workflow_run_block_id,
      );
      if (!loop) return null;
      const iteration = `Iteration ${selected.current_index + 1}`;
      return outputsTarget(
        outputPaths(loop, scope).map((loopPath) => [...loopPath, iteration]),
        null,
        [],
        scope,
      );
    }
    case "fixed":
      return null;
  }
}

export {
  CONFIGURED_CREDENTIALS_HEADING,
  CONFIGURED_CREDENTIALS_NOTE,
  CREDENTIAL_HEADING,
  nameInAddress,
  referenceRoot,
  RunValueSourcesContext,
  resolvePillTarget,
  resolveRunFile,
  resolveVariableRunValue,
  VALUE_HEADING,
  type PillResolution,
  type PillTarget,
  type RunParameterEntry,
  type RunValueScope,
  type RunValueSources,
};
