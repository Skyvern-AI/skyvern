import { orderBranchesWithDefaultsLast } from "../../editor/nodes/ConditionalNode/branchDisplayUtils";
import type { WorkflowBlock } from "../../types/workflowTypes";
import type { BlockPromptField } from "./blockPrompts";

export type BlockCardPrompt = {
  fields: Array<BlockPromptField>;
  url: string | null;
  inlineLabels?: boolean;
};

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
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

// Credentials, secrets, connection ids, headers, request bodies and payloads are never read here.
function promptForType(block: WorkflowBlock): BlockCardPrompt | null {
  const none: BlockCardPrompt = { fields: [], url: null };
  switch (block.block_type) {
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
    case "powerbi_query":
      return { ...none, fields: fieldsOf(["Query", block.query]) };
    case "data_export":
      return { ...none, fields: fieldsOf(["Data", block.data]) };
    case "upload_to_s3":
      return { ...none, fields: fieldsOf(["Path", block.path]) };
    default:
      return null;
  }
}

// Null for block types whose card prompt still comes from the shared prompt fields.
export function definitionCardPrompt(
  block: WorkflowBlock,
): BlockCardPrompt | null {
  const prompt = promptForType(block);
  if (!prompt || prompt.fields.length > 0 || prompt.url) return prompt;
  return {
    ...prompt,
    inlineLabels: false,
    fields: fieldsOf(["Description", block.description]),
  };
}
