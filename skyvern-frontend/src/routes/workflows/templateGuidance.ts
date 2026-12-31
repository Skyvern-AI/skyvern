import {
  WorkflowParameterValueType,
  type Parameter,
  type WorkflowApiResponse,
} from "./types/workflowTypes";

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
