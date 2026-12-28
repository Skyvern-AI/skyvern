import type { AppNode } from ".";
import {
  builtInBlockFor,
  fieldLabel,
  fieldSchema,
  findIntegrationAction,
  isIntegrationActionNode,
  schemaType,
  type IntegrationCatalogEntryWithActions,
  type JsonSchema,
} from "./IntegrationActionNode/types";

export function catalogActionForNode(
  node: AppNode | undefined,
  catalog: IntegrationCatalogEntryWithActions[] | undefined,
) {
  const found =
    node && isIntegrationActionNode(node)
      ? findIntegrationAction(
          catalog,
          node.data.integrationId,
          node.data.actionId,
        )
      : undefined;
  const candidates =
    node &&
    node.type !== "integrationAction" &&
    !(node.type === "emailInbox" && node.data.organizeAction)
      ? (catalog?.flatMap((entry) =>
          (entry.actions ?? []).flatMap((action) => {
            const builtIn = builtInBlockFor(action);
            return builtIn?.nodeType === node.type &&
              Object.entries(builtIn.data).every(
                ([key, value]) =>
                  (node.data as Record<string, unknown>)[key] === value,
              )
              ? [{ entry, action }]
              : [];
          }),
        ) ?? [])
      : [];
  const builtIn = candidates.length === 1 ? candidates[0] : undefined;
  return found ?? builtIn;
}

// How many lists deep the picker reaches: an email's fields, and its attachments' fields.
const MAX_LIST_DEPTH = 2;

// The first item of a list comes before the list, field by field, because a step usually needs one value.
function fieldRows(
  properties: Record<string, JsonSchema>,
  defs: Record<string, JsonSchema> | undefined,
  path: string,
  items: string[] = [],
): Array<{ key: string; label: string; detail?: string | null }> {
  return Object.entries(properties).flatMap(([name, raw]) => {
    const field = fieldSchema(raw, defs);
    const isList = schemaType(field) === "array";
    const item =
      isList && field.items ? fieldSchema(field.items, defs) : undefined;
    const example = field.examples?.[0];
    const place = items.map((title) => `first ${title}`).join(", ");
    const prefix =
      place && `${place.charAt(0).toUpperCase()}${place.slice(1)}: `;
    return [
      ...(item?.properties && items.length < MAX_LIST_DEPTH
        ? fieldRows(item.properties, defs, `${path}.${name}[0]`, [
            ...items,
            item.title?.toLowerCase() ?? "item",
          ])
        : []),
      {
        key: `${path}.${name}`,
        label: `${prefix}${fieldLabel(name, field)}${isList ? " (list)" : ""}`,
        detail:
          example == null
            ? field.description
            : `e.g. ${typeof example === "object" ? JSON.stringify(example) : String(example)}`,
      },
    ];
  });
}

export function outputRowsForKey(
  key: string,
  node: AppNode | undefined,
  catalog: IntegrationCatalogEntryWithActions[] | undefined,
): Array<{
  key: string;
  label: string;
  group?: string;
  detail?: string | null;
}> {
  const matched = catalogActionForNode(node, catalog);
  const schema = matched?.action.outputs;
  const group =
    node && node.type !== "start" && node.type !== "nodeAdder" && matched
      ? `${node.data.label} · ${matched.entry.name}: ${matched.action.name}`
      : key;
  if (!schema?.properties || !Object.keys(schema.properties).length)
    return schema?.title
      ? [{ key, group, label: schema.title }]
      : [{ key, label: key }];
  return [
    ...fieldRows(schema.properties, schema.$defs, key).map((row) => ({
      ...row,
      group,
    })),
    { key, group, label: "Whole output", detail: "every field, as one value" },
  ];
}
