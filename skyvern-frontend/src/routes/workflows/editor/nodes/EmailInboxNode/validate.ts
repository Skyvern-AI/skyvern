import type { EmailInboxNode } from "./types";

const missing = (value: string): boolean => !value.trim();

export function validateEmailInboxNode(node: EmailInboxNode): Array<string> {
  const errors: Array<string> = [];
  const { label } = node.data;
  if (missing(node.data.emailClient)) {
    errors.push(`${label}: Email client is required.`);
  }
  // The step itself says a saved old account no longer works; it must not block saving the workflow.
  if (
    node.data.credentialSource !== "nango" &&
    missing(node.data.credentialId)
  ) {
    errors.push(`${label}: Email account is required.`);
  }
  return errors;
}
