import type { BranchCondition } from "../types/workflowTypes";
import {
  blockFieldDefaults,
  shouldOmitForComparison,
} from "../util/compareBlocks";

type Settings = Record<string, unknown>;

/** The settings of a step or an input that the editor does not write as they were loaded. */
export type LoadedSettings = {
  /** The type, and for an email step also its mailbox and action. Another kind takes none of these settings. */
  kind: Settings;
  /** What an input points at in its vault. */
  vaultItem: Settings;
  /** Settings that nobody sees in the editor. */
  unshown: Settings;
  /**
   * Settings that the editor shows and writes in a form of its own (null as "", a list as text): `saved` as they
   * were loaded, `written` as they go out while nobody edits them.
   */
  rewrittenSettings: { saved: Settings; written: Settings };
};

const TYPE_KEYS = ["block_type", "parameter_type", "workflow_parameter_type"];

// The server accepts some settings of an email step for one mailbox or one action only.
const EMAIL_KIND_KEYS: Record<string, Array<string>> = {
  email_inbox: ["email_client", "credential_source", "organize_action"],
  send_email: ["transport", "credential_source"],
};

const VAULT_ITEM_KEYS = [
  "vault_id",
  "item_id",
  "bitwarden_collection_id",
  "url_parameter_key",
];

// The canvas decides these, and `parameters` is the server's own copy of the inputs named in parameter_keys.
const NEVER_CARRIED = new Set([
  ...TYPE_KEYS,
  "key",
  "label",
  "loop_blocks",
  "next_block_label",
  "parameters",
]);

// Fields the save rewrites on purpose: web search folds legacy error codes into the new ones. A new save-time
// migration must add its fields here too.
const SAVE_MIGRATED_FIELDS: Record<string, Array<string>> = {
  web_search: [
    "error_code_mapping",
    "no_results_error_code",
    "no_match_error_code",
  ],
};

const isServerObject = (value: unknown) =>
  typeof value === "object" && value !== null && "parameter_type" in value;

const hasDefaultBranch = (branches: unknown) =>
  Array.isArray(branches) &&
  branches.some((branch: BranchCondition) => branch.is_default);

/** Whether a step is stored without an Else. The editor shows one there all the same. */
export const isStoredWithoutElse = (loaded: LoadedSettings | undefined) => {
  const branches = loaded?.rewrittenSettings.saved.branch_conditions;
  return branches !== undefined && !hasDefaultBranch(branches);
};

// A title has no field: the one that the editor writes is the label.
const isShown = (written: Settings, key: string) =>
  written[key] !== undefined && key !== "title";

const isSame = (a: unknown, b: unknown) =>
  JSON.stringify(a) === JSON.stringify(b);

const pick = (settings: Settings, keys: Array<string>): Settings =>
  Object.fromEntries(keys.map((key) => [key, settings[key]]));

const kindOf = (settings: Settings): Settings =>
  Object.fromEntries(
    [...TYPE_KEYS, ...(EMAIL_KIND_KEYS[String(settings.block_type)] ?? [])].map(
      (key) => [key, settings[key] ?? null],
    ),
  );

// With an item id, the server ignores the collection and the URL of a Bitwarden login.
const vaultItemOf = (settings: Settings): Settings => {
  const keys = settings.bitwarden_item_id
    ? ["bitwarden_item_id"]
    : VAULT_ITEM_KEYS;
  return pick(
    settings,
    keys.filter((key) => settings[key]),
  );
};

// The server sends what a loop goes over as a whole input or output, the save writes its name.
const loopSource = (settings: Settings) =>
  settings.loop_over_parameter_key ??
  (settings.loop_over as { key?: string } | null | undefined)?.key;

function comparable(settings: Settings, key: string, saved: Settings): unknown {
  const value = settings[key];
  switch (key) {
    case "title":
      return value === settings.label ? undefined : value;
    // The canvas shows the source's name where a loop has no reference, and that name follows a rename. The server
    // goes over a reference in another way (it does not unwrap a step's result), so the name alone is no edit.
    case "loop_variable_reference":
      return value === loopSource(settings) ? undefined : value;
    case "default_value":
      return typeof value === "number" || typeof value === "boolean"
        ? String(value)
        : value;
    // The server refuses an export without a schema, so the default one the editor shows stays once export is on.
    case "export_data_schema":
      return settings.export_enabled ? undefined : value;
    // Every save makes new branch ids, and an Else that only the editor shows is no edit.
    case "branch_conditions":
      return (value as Array<BranchCondition> | undefined)
        ?.filter(
          (branch) =>
            hasDefaultBranch(saved.branch_conditions) ||
            !branch.is_default ||
            (branch.next_block_label != null &&
              branch.next_block_label !== settings.next_block_label),
        )
        .map((branch) => ({
          ...branch,
          id: undefined,
          next_block_label: undefined,
        }));
    default:
      return value;
  }
}

export function loadedSettingsOf(
  saved: Settings,
  written: Settings,
): LoadedSettings | undefined {
  if (TYPE_KEYS.some((key) => saved[key] !== written[key])) return undefined;
  const defaults = blockFieldDefaults(saved.block_type);
  const migrated = SAVE_MIGRATED_FIELDS[String(saved.block_type)] ?? [];
  const keys = Object.keys(saved).filter((key) => {
    if (
      NEVER_CARRIED.has(key) ||
      migrated.includes(key) ||
      shouldOmitForComparison(key)
    )
      return false;
    const value = saved[key];
    if (written[key] === undefined)
      return !(
        value == null ||
        isServerObject(value) ||
        isSame(value, defaults[key])
      );
    // An empty model is dropped on purpose.
    if (key === "model" && isSame(value, { model_name: "" })) return false;
    if (key === "branch_conditions" && !hasDefaultBranch(value)) return true;
    return !isSame(
      comparable(saved, key, saved),
      comparable(written, key, saved),
    );
  });
  if (keys.length === 0) return undefined;
  const rewritten = keys.filter((key) => isShown(written, key));
  return {
    kind: kindOf(written),
    vaultItem: vaultItemOf(written),
    unshown: pick(
      saved,
      keys.filter((key) => !isShown(written, key)),
    ),
    rewrittenSettings: {
      saved: pick(saved, rewritten),
      written: Object.fromEntries(
        rewritten.map((key) => [key, comparable(written, key, saved)]),
      ),
    },
  };
}

/** Adds the settings of a stored step that `built` leaves out. */
export function withLeftOutSettings<T extends Settings>(
  built: T,
  stored: Settings | undefined,
): T {
  return {
    ...built,
    ...(stored && loadedSettingsOf(stored, { ...built })?.unshown),
  };
}

/** Puts back every loaded setting that nobody edited since. */
export function restoreLoadedSettings<T extends Settings>(
  built: T,
  loaded: LoadedSettings | undefined,
  stored?: Settings,
): T {
  const settings: Settings = built;
  if (!loaded || !isSame(kindOf(settings), loaded.kind)) return built;
  const { saved, written } = loaded.rewrittenSettings;
  const unedited = [
    ...Object.entries(loaded.unshown).filter(
      ([key]) => !isShown(settings, key),
    ),
    ...Object.entries(saved).filter(([key]) =>
      isSame(comparable(settings, key, saved), written[key]),
    ),
  ].filter(
    ([key, value]) =>
      // The canvas shows an unmarked skyvern-1.0 as Default. The server can refuse a save that adds one, so only a
      // step that is stored with it keeps it: not a copy, and not a step that only a restored version has.
      (key !== "engine" ||
        (value === stored?.engine &&
          settings.block_type === stored?.block_type)) &&
      // The panel of an input does not show its address for one-time codes, and another vault item has another one.
      (key !== "totp_identifier" ||
        isSame(vaultItemOf(settings), loaded.vaultItem)),
  );
  const restored: Settings = { ...built, ...Object.fromEntries(unedited) };
  const branches = settings.branch_conditions as
    | Array<BranchCondition>
    | undefined;
  if (branches) {
    restored.branch_conditions = (
      restored.branch_conditions as Array<BranchCondition>
    ).map((branch, index) => ({
      ...branch,
      next_block_label: branches[index]!.next_block_label,
    }));
  }
  return restored as T;
}

/**
 * After a save, only the loaded settings that the server still holds stay. Otherwise a later edit back to the value
 * that was loaded first would count as no edit, and an approval that somebody gave and took away would come back.
 */
export function forgetSavedEdits<T extends { loadedSettings?: LoadedSettings }>(
  data: T,
  stored: Settings | undefined,
): T {
  const loaded = data.loadedSettings;
  if (!loaded || !stored) return data;
  const { saved, written } = loaded.rewrittenSettings;
  const kept = Object.keys(saved).filter((key) =>
    isSame(comparable(stored, key, saved), comparable(saved, key, saved)),
  );
  const rewrittenSettings = {
    saved: pick(saved, kept),
    written: pick(written, kept),
  };
  // With another condition, an Else that only the editor shows still isn't stored.
  const key = "branch_conditions";
  if (
    isStoredWithoutElse(loaded) &&
    !kept.includes(key) &&
    !hasDefaultBranch(stored[key])
  ) {
    rewrittenSettings.saved[key] = stored[key];
    rewrittenSettings.written[key] = comparable(stored, key, stored);
  }
  const loadedSettings: LoadedSettings = {
    ...loaded,
    unshown: pick(
      loaded.unshown,
      Object.keys(loaded.unshown).filter((key) =>
        isSame(stored[key], loaded.unshown[key]),
      ),
    ),
    rewrittenSettings,
  };
  return isSame(loadedSettings, loaded) ? data : { ...data, loadedSettings };
}
