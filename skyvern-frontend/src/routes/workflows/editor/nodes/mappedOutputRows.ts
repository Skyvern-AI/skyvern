import type { AppNode } from ".";
import {
  builtInBlockFor,
  fieldLabel,
  fieldSchema,
  findIntegrationAction,
  isIntegrationActionNode,
  schemaType,
  type IntegrationCatalogEntryWithActions,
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
    ...Object.entries(schema.properties).flatMap(([name, raw]) => {
      const field = fieldSchema(raw, schema.$defs);
      const example = field.examples?.[0];
      const first =
        schemaType(field) === "array"
          ? Object.entries(field.items?.properties ?? {})[0]
          : undefined;
      return [
        ...(first
          ? [
              {
                key: `${key}.${name}[0].${first[0]}`,
                group,
                label: `First item: ${fieldLabel(first[0], first[1])}`,
              },
            ]
          : []),
        {
          key: `${key}.${name}`,
          group,
          label:
            fieldLabel(name, field) +
            (schemaType(field) === "array" ? " (list)" : ""),
          detail:
            example == null
              ? field.description
              : `e.g. ${typeof example === "object" ? JSON.stringify(example) : String(example)}`,
        },
      ];
    }),
    { key, group, label: "Whole output", detail: "every field, as one value" },
  ];
}
