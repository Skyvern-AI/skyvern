import { orderBranchesWithDefaultsLast } from "../../editor/nodes/ConditionalNode/branchDisplayUtils";
import type { FileUploadBlock, WorkflowBlock } from "../../types/workflowTypes";
import type { BlockPromptField } from "./blockPrompts";

export type BlockCardPrompt = {
  fields: Array<BlockPromptField>;
  url: string | null;
  settings?: Array<string>;
  headerRows?: Array<BlockCardRow>;
  // Two lines when collapsed, with blank lines skipped.
  briefFields?: boolean;
  inlineLabels?: boolean;
  settingsOnly?: boolean;
};

// A row with `summary` shows it in place of `value` until the rows are expanded.
export type BlockCardRow = {
  label: string;
  value: string;
  summary?: string;
  oneLine?: boolean;
  expandedOnly?: boolean;
};

export const STORAGE_LABEL: Record<FileUploadBlock["storage_type"], string> = {
  s3: "S3",
  azure: "Azure",
  google_drive: "Google Drive",
  sftp: "SFTP",
};

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function joinPresent(parts: Array<unknown>, separator: string): string | null {
  const present = parts.map(text).filter((part) => part !== null);
  return present.length > 0 ? present.join(separator) : null;
}

function sheetLocation(sheetName: unknown, range: unknown): string | null {
  const cells = text(range);
  return cells?.includes("!") ? cells : joinPresent([sheetName, cells], "!");
}

export const MASK = "••••";
const TEMPLATE_TOKEN = /\uE000\d+\uE000/;

function maskLiterals(value: string): string {
  return value
    .split(new RegExp(`(${TEMPLATE_TOKEN.source})`))
    .map((part) => (part === "" || TEMPLATE_TOKEN.test(part) ? part : MASK))
    .join("");
}

function maskParam(param: string): string {
  const equals = param.indexOf("=");
  if (equals < 0) return maskLiterals(param);
  return `${param.slice(0, equals + 1)}${maskLiterals(param.slice(equals + 1))}`;
}

function maskParams(params: string): string {
  return params.split("&").map(maskParam).join("&");
}

function isPathToken(literal: string): boolean {
  const mixed = /\d/.test(literal) && /[A-Za-z]/.test(literal);
  return (
    (/^[\w:-]{20,}$/.test(literal) &&
      mixed &&
      /[A-Z]/.test(literal) &&
      /[a-z]/.test(literal)) ||
    /^[0-9a-f]{32,}$/i.test(literal) ||
    (/^\w{24,}$/.test(literal) && mixed) ||
    /^eyJ[\w-]*\.[\w-]*\.[\w-]*$/.test(literal)
  );
}

function maskPathSegment(segment: string): string {
  const [head = "", ...params] = segment.split(";");
  const shownHead = head
    .split(new RegExp(`(${TEMPLATE_TOKEN.source})`))
    .map((part) => (isPathToken(part) ? MASK : part))
    .join("");
  return [shownHead, ...params.map(maskParam)].join(";");
}

const SCHEME = "[A-Za-z\uE000][\\w+.\\-\uE000]*:";
const USERINFO = new RegExp(`^((?:${SCHEME})?//)?([^/?#]*)@`);
const AUTHORITY = new RegExp(`^(?:${SCHEME})?//[^/?#]*`);

export function maskAddress(
  address: string,
  { pathTokens = false }: { pathTokens?: boolean } = {},
): string {
  const templates: Array<string> = [];
  let masked = address
    .trim()
    .replace(/\uE000/g, "")
    .replace(/\{\{[\s\S]*?\}\}/g, (template) => {
      templates.push(template);
      return `\uE000${templates.length - 1}\uE000`;
    });
  masked = masked.replace(
    USERINFO,
    (_, prefix: string | undefined, userinfo: string) =>
      `${prefix ?? ""}${maskLiterals(userinfo)}@`,
  );
  if (pathTokens) {
    const authority = AUTHORITY.exec(masked)?.[0] ?? "";
    masked =
      authority +
      masked
        .slice(authority.length)
        .replace(/^[^?#]*/, (path) =>
          path.split("/").map(maskPathSegment).join("/"),
        );
  }
  masked = masked.replace(
    /\?([^#]*)/,
    (_, query: string) => `?${maskParams(query)}`,
  );
  masked = masked.replace(
    /#([\s\S]*)$/,
    (_, fragment: string) => `#${maskParams(fragment)}`,
  );
  return masked.replace(/\uE000(\d+)\uE000/g, (_, index: string) => {
    const template = templates[Number(index)] ?? "";
    return /['"]/.test(template) ? MASK : template;
  });
}

function address(
  value: unknown,
  options?: { pathTokens?: boolean },
): string | null {
  const present = text(value);
  return present ? maskAddress(present, options) : null;
}

function addresses(value: unknown): Array<string> {
  return (Array.isArray(value) ? value : [])
    .map(text)
    .filter((entry) => entry !== null);
}

function addressRow(label: string, value: unknown): Array<BlockCardRow> {
  const list = addresses(value);
  return list.length > 0 ? [{ label, value: list.join(", ") }] : [];
}

// Collapsed, Cc and Bcc take one line each; once either holds several addresses they share one line of counts.
function copyRows(cc: unknown, bcc: unknown): Array<BlockCardRow> {
  const count = (list: Array<string>) =>
    `${list.length} ${list.length === 1 ? "address" : "addresses"}`;
  const lists = [
    { label: "Cc", list: addresses(cc) },
    { label: "Bcc", list: addresses(bcc) },
  ].filter(({ list }) => list.length > 0);
  const counted = lists.some(({ list }) => list.length > 1);
  return lists.map(({ label, list }, index) => ({
    label,
    value: list.join(", "),
    oneLine: true,
    ...(counted && index === 0
      ? {
          summary: lists
            .map((entry, at) =>
              at === 0
                ? count(entry.list)
                : `${entry.label} ${count(entry.list)}`,
            )
            .join(" · "),
        }
      : {}),
    ...(counted && index > 0 ? { expandedOnly: true } : {}),
  }));
}

const READABLE_HEADERS = new Set(["accept", "content-type"]);

function headerLines(headers: unknown): string | null {
  if (headers === null || typeof headers !== "object") return null;
  const lines = Object.entries(headers).flatMap(([name, value]) => {
    if (!name.trim()) return [];
    const shown =
      typeof value === "string" && READABLE_HEADERS.has(name.toLowerCase())
        ? value
        : MASK;
    return [`${name}: ${shown}`];
  });
  return lines.length > 0 ? lines.join("\n") : null;
}

function fieldsOf(
  ...entries: Array<[fieldLabel: string, value: unknown]>
): Array<BlockPromptField> {
  const fields: Array<BlockPromptField> = [];
  for (const [fieldLabel, value] of entries) {
    const prompt = text(value);
    if (prompt) fields.push({ fieldLabel, prompt });
  }
  return fields;
}

function uploadDestination(block: FileUploadBlock): string | null {
  switch (block.storage_type) {
    case "s3":
      return block.s3_bucket;
    case "azure":
      return block.azure_blob_container_name;
    case "google_drive":
      return block.google_drive_folder_id;
    case "sftp":
      return block.sftp_remote_path;
  }
}

// Credentials, secrets and connection ids are never read here; header values other than Accept and Content-Type are masked.
function promptForType(block: WorkflowBlock): BlockCardPrompt | null {
  const none: BlockCardPrompt = { fields: [], url: null };
  const settingsOnly = { ...none, settingsOnly: true };
  switch (block.block_type) {
    case "code":
      return { ...none, fields: fieldsOf(["Prompt", block.prompt]) };
    case "web_search":
      return {
        ...none,
        fields: fieldsOf(["Query", block.query], ["Prompt", block.prompt]),
      };
    case "for_loop":
      return {
        ...none,
        fields: fieldsOf([
          "Loops over",
          text(block.loop_variable_reference) ??
            (block.loop_over?.key ? `{{ ${block.loop_over.key} }}` : null),
        ]),
      };
    case "while_loop":
      return {
        ...none,
        fields: fieldsOf(["Condition", block.condition?.expression]),
      };
    case "conditional": {
      let conditions = 0;
      const fields = fieldsOf(
        ...orderBranchesWithDefaultsLast(block.branch_conditions ?? []).map(
          (branch): [string, unknown] =>
            branch.is_default
              ? [
                  "Otherwise",
                  text(branch.description) ??
                    (branch.next_block_label
                      ? `Go to ${branch.next_block_label}`
                      : "No target set"),
                ]
              : [
                  text(branch.criteria?.expression) && conditions++ > 0
                    ? "Else if"
                    : "If",
                  branch.criteria?.expression,
                ],
        ),
      );
      return { ...none, fields, inlineLabels: true };
    }
    case "terminate":
      return { ...none, fields: fieldsOf(["Reason", block.reason]) };
    case "computer_use":
      return { ...none, fields: fieldsOf(["Prompt", block.navigation_goal]) };
    case "powerbi_query":
      return { ...none, fields: fieldsOf(["Query", block.query]) };
    case "data_export":
      return { ...none, fields: fieldsOf(["Data", block.data]) };
    case "file_url_parser":
    case "pdf_parser":
      return { ...none, fields: fieldsOf(["File", address(block.file_url)]) };
    case "upload_to_s3":
      return { ...none, fields: fieldsOf(["Path", block.path]) };
    case "send_email":
      return {
        fields: fieldsOf(["Body", block.body]),
        briefFields: true,
        url: null,
        settings: [],
        headerRows: [
          ...addressRow("To", block.recipients),
          ...copyRows(block.cc, block.bcc),
          ...(text(block.subject)
            ? [{ label: "Subject", value: text(block.subject) as string }]
            : []),
        ],
      };
    case "http_request": {
      const method = text(block.method)?.toUpperCase();
      const url = address(block.url, { pathTokens: true });
      const headers = headerLines(block.headers);
      return {
        ...settingsOnly,
        headerRows: [
          ...(method ? [{ label: "Method", value: method }] : []),
          ...(url ? [{ label: "URL", value: url }] : []),
          ...(headers ? [{ label: "Headers", value: headers }] : []),
        ],
      };
    }
    case "google_sheets_read": {
      const location = sheetLocation(block.sheet_name, block.range);
      return {
        ...settingsOnly,
        url: address(block.spreadsheet_url),
        settings: location ? [`Read ${location}`] : [],
      };
    }
    case "google_sheets_write": {
      const verb = block.write_mode === "update" ? "Update" : "Append to";
      const location = sheetLocation(block.sheet_name, block.range);
      return {
        fields: fieldsOf(["Values", block.values]),
        url: address(block.spreadsheet_url),
        settings: location ? [`${verb} ${location}`] : [],
      };
    }
    case "wait":
      return {
        ...settingsOnly,
        settings:
          typeof block.wait_sec === "number" ? [`Wait ${block.wait_sec}s`] : [],
      };
    case "workflow_trigger": {
      const target = text(block.workflow_permanent_id);
      return {
        ...settingsOnly,
        settings: target
          ? [
              `Runs ${target}${block.wait_for_completion ? " · waits for completion" : ""}`,
            ]
          : [],
      };
    }
    case "integration_action": {
      const action = joinPresent(
        [block.integration_id, block.action_id],
        " · ",
      );
      return { ...settingsOnly, settings: action ? [action] : [] };
    }
    case "file_upload": {
      const usesPath =
        block.storage_type === "s3" || block.storage_type === "azure";
      const destination = address(
        joinPresent(
          [uploadDestination(block), usesPath ? block.path : null],
          "/",
        ),
      );
      const label = STORAGE_LABEL[block.storage_type];
      return {
        fields: fieldsOf(["Prompt", block.prompt]),
        url: null,
        settings: label
          ? [`Upload to ${label}${destination ? ` · ${destination}` : ""}`]
          : [],
      };
    }
    case "print_page": {
      const png = block.capture_format === "png";
      return {
        ...settingsOnly,
        settings: [
          [
            `Save page as ${png ? "PNG" : "PDF"}`,
            png ? null : text(block.format),
            !png && block.landscape ? "landscape" : null,
          ]
            .filter((part) => part !== null)
            .join(" · "),
        ],
      };
    }
    default:
      return null;
  }
}

// Null for block types whose card prompt still comes from the shared prompt fields.
export function definitionCardPrompt(
  block: WorkflowBlock,
): BlockCardPrompt | null {
  const prompt = promptForType(block);
  if (!prompt || prompt.fields.length > 0) return prompt;
  if ((prompt.settings?.length ?? 0) > 0) {
    return { ...prompt, settingsOnly: true };
  }
  if (prompt.url || (prompt.headerRows?.length ?? 0) > 0) return prompt;
  return {
    ...prompt,
    inlineLabels: false,
    settingsOnly: false,
    fields: fieldsOf(["Description", block.description]),
  };
}
