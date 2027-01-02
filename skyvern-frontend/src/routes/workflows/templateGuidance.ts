import { isBrowserFetchableUrl } from "@/components/fileUploadLink";

import type { ParametersState } from "./editor/types";
import {
  WorkflowParameterValueType,
  type Parameter,
  type WorkflowApiResponse,
} from "./types/workflowTypes";
import { filenameForDownloadedFileUrl } from "./workflowRun/blockDownloadedFiles";
import { isSecretInput } from "./workflowRun/secretMarkers";

export const TEMPLATE_VIA = "template";
export const TEMPLATE_GUIDANCE_MESSAGE_ID = "template-guidance";
export const TEMPLATE_INPUTS_MESSAGE_ID = "template-inputs";

// Our own sample pages open without a login. Any other website may need the one that the agent asks for.
const SAMPLE_PAGES = "https://www.skyvern.com/demo/";

const SAMPLE_COMPANIES = [
  ["telecom/simple-portal/", "Ferrowline, our sample phone company"],
  ["retail/quote/", "Brindlecrate, our sample shop"],
  ["retail/shop/", "Brindlecrate, our sample shop"],
  ["retail/office-shop/", "Larkmere, our sample shop"],
  ["finance/company-register/", "Our sample company register"],
  ["licensing/board/", "Our sample license register"],
  ["healthcare/eligibility/", "Stavermoor Health, our sample insurer"],
  ["healthcare/payer-portal/", "Stavermoor Health, our sample insurer"],
  ["finance/sanctions/", "Our sample sanctions list"],
  ["retail/vendors/", "Brindlecrate, our sample shop"],
  ["retail/people/", "Brindlecrate, our sample shop"],
  ["county/office/", "Fennimarrow County, our sample county"],
  ["city/hall/", "The City of Wickerford, our sample city"],
  ["freight/tracking/", "Drovermoor Freight, our sample freight company"],
  ["government/parking/", "The City of Port Linnet, our sample city"],
  ["insurance/renewal/", "Fenwarrow Mutual, our sample insurer"],
  [
    "hiring/screening/",
    "Quennamoor Screening, our sample company for background checks",
  ],
  ["sales/crm/", "Martenfold, our sample sales tool"],
  ["utilities/power/", "Harrowmere Electric, our sample power company"],
  [
    "utilities/business-portal/",
    "Harrowmere Electric, our sample power company",
  ],
  ["healthcare/insurer-portal/", "Cobaltline, our sample portal for doctors"],
] as const;

// Also inside of a list, such as the products for a cart.
export function onSamplePage(values: unknown[]): boolean {
  return JSON.stringify(values).includes(`"${SAMPLE_PAGES}`);
}

// Whose sample page an example opens. With the person's own website the line is gone.
export function sampleCompany(value: string): string | undefined {
  return SAMPLE_COMPANIES.find(([page]) =>
    value.includes(SAMPLE_PAGES + page),
  )?.[1];
}

export function isLoginInput(parameter: Parameter): boolean {
  return (
    parameter.parameter_type === "credential" ||
    (parameter.parameter_type === "workflow" &&
      parameter.workflow_parameter_type ===
        WorkflowParameterValueType.CredentialId)
  );
}

// An input of texts, such as web addresses: the card shows one on each line.
export function isTextList(value: unknown): value is string[] {
  return (
    Array.isArray(value) && value.every((item) => typeof item === "string")
  );
}

export function fileNameOf(address: string): string {
  // These three storages keep a name as it was, so a "#" belongs to it. Any other address encodes it.
  const name = /^(s3|azure|gs):\/\//.test(address)
    ? address.slice(address.lastIndexOf("/") + 1)
    : filenameForDownloadedFileUrl(address);
  // Our upload puts an id in front.
  return name.replace(/^([\da-f-]{36}_)?file_\d+_/, "");
}

const PHOTO = /\.(avif|bmp|gif|heic|jfif|jpe?g|png|tiff?|webp)$/i;
const OTHER_FILE = /\.(csv|docx?|pdf|pptx?|txt|xlsx?|zip)$/i;
const PHOTOS_NAME = /(^|_)(images|photos|pictures)$/i;
const FILES_NAME = /(^|_)(attachments|documents|files|receipts)$/i;

function isFile(address: string): boolean {
  if (/^(s3|azure|gs|file):\/\//.test(address)) return true;
  const name = fileNameOf(address);
  return (
    isBrowserFetchableUrl(address) &&
    (PHOTO.test(name) || OTHER_FILE.test(name))
  );
}

export type FilesKind = "photos" | "files";

// A list of files, unlike one of web pages. Once they're all taken out, only the input's name still tells.
export function filesKind(
  key: string,
  addresses: string[],
): FilesKind | undefined {
  if (!addresses.every(isFile)) return undefined;
  if (addresses.length === 0) {
    if (PHOTOS_NAME.test(key)) return "photos";
    return FILES_NAME.test(key) ? "files" : undefined;
  }
  return addresses.every((address) => PHOTO.test(fileNameOf(address)))
    ? "photos"
    : "files";
}

// What a hidden input holds, or where one of our sample files stands, says nothing about the website that the agent
// opens.
export function opensSamplePage(parameters: ParametersState): boolean {
  return parameters.some(
    (parameter) =>
      parameter.parameterType === "workflow" &&
      !isSecretInput(parameter) &&
      parameter.dataType !== WorkflowParameterValueType.FileURL &&
      !(
        isTextList(parameter.defaultValue) &&
        filesKind(parameter.key, parameter.defaultValue)
      ) &&
      onSamplePage([parameter.defaultValue]),
  );
}

// "https://" alone is the start of an address, not one.
export function isNothingYet(text: string): boolean {
  return /^\s*(https?:\/\/)?\s*$/i.test(text);
}

// What the agent does, in its own words. The card below says the rest: "example values", or "2 to fill in".
export function buildTemplateGuidanceMessage(
  workflow: Pick<WorkflowApiResponse, "description" | "workflow_definition">,
  // On our original there is no chat yet.
  { original = false }: { original?: boolean } = {},
): string {
  const { parameters } = workflow.workflow_definition;
  const asksForLogin =
    !onSamplePage(
      parameters.map((parameter) =>
        parameter.parameter_type === "workflow"
          ? parameter.default_value
          : null,
      ),
    ) &&
    parameters.some(
      (parameter) =>
        isLoginInput(parameter) &&
        !(parameter.parameter_type === "workflow"
          ? parameter.default_value
          : parameter.parameter_type === "credential" &&
            parameter.credential_id),
    );
  return [
    workflow.description?.trim(),
    !original && asksForLogin && "Never share a password in chat.",
  ]
    .filter(Boolean)
    .join("\n\n");
}

export function withoutTemplateViaParam(search: string): string {
  const params = new URLSearchParams(search);
  if (params.get("via") !== TEMPLATE_VIA) {
    return search;
  }
  params.delete("via");
  const next = params.toString();
  return next ? `?${next}` : "";
}
