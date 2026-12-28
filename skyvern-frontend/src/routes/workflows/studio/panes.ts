export type StudioPaneId =
  | "ember"
  | "editor"
  | "browser"
  | "overview"
  | "triggers";

export const SYSTEM_RUN_FOCUS_PARAM = "wrs";
export const EMBER_RUN_FOCUS = "ember";
// Both values mark an Ember-owned focus, whichever one a link was written with.
const EMBER_RUN_FOCUS_MARKERS = new Set(["copilot", "ember"]);

// While Ember acts in a page between runs, SYSTEM_RUN_FOCUS_PARAM holds that
// browser's session id in place of EMBER_RUN_FOCUS.
export function emberBrowserFocusSessionId(
  params: URLSearchParams,
): string | null {
  const value = params.get(SYSTEM_RUN_FOCUS_PARAM);
  return value && !EMBER_RUN_FOCUS_MARKERS.has(value) ? value : null;
}

export const STUDIO_PANE_IDS: readonly StudioPaneId[] = [
  "ember",
  "editor",
  "browser",
  "overview",
  "triggers",
];

export const STUDIO_PANES_PARAM = "panes";
export const STUDIO_CHAT_PARAM = "chat";

// Accepted forever on parse so pre-rename ?panes= links keep working; the
// canonical id is what serializes back out.
const STUDIO_PANE_ID_ALIASES: Record<string, StudioPaneId> = {
  run: "overview",
  timeline: "overview",
  copilot: "ember",
};

export const CREATE_STUDIO_PANES: readonly StudioPaneId[] = [
  "ember",
  "browser",
];
export const DEFAULT_STUDIO_PANES: readonly StudioPaneId[] = [
  "ember",
  "editor",
];

// The run surfaces: cold-entry run-class views open exactly these, and in-app
// run starts (full run or block ▶) append them to whatever is already open —
// appends never rearrange or close panes. Order is text left, screen right.
export const RUN_APPEND_PANES: readonly StudioPaneId[] = [
  "overview",
  "browser",
];

// The desktop app injects this handler. There the debug browser and machine runs
// are on screen already, so the Browser pane only opens when asked for.
export function inDesktopApp(): boolean {
  const webkit = (
    window as { webkit?: { messageHandlers?: { skyvernAssist?: unknown } } }
  ).webkit;
  return Boolean(webkit?.messageHandlers?.skyvernAssist);
}

export function withoutDesktopAppBrowser(
  panes: readonly StudioPaneId[],
): StudioPaneId[] {
  return inDesktopApp()
    ? panes.filter((pane) => pane !== "browser")
    : [...panes];
}

export function runAppendPanes(): StudioPaneId[] {
  return withoutDesktopAppBrowser(RUN_APPEND_PANES);
}

// Panes that mutate the workflow (Ember builds, Editor saves), as opposed to
// the ones that only watch a run. The top bar keys its authoring controls off
// this, and it is also what a deleted agent blocks.
export const WORKFLOW_AUTHORING_PANES: readonly StudioPaneId[] = [
  "ember",
  "editor",
];

export function isAuthoringLayout(panes: readonly StudioPaneId[]): boolean {
  return panes.some((id) => WORKFLOW_AUTHORING_PANES.includes(id));
}

export function panesWithoutDeletedBlocked(
  panes: readonly StudioPaneId[],
): StudioPaneId[] {
  return panes.filter((id) => !WORKFLOW_AUTHORING_PANES.includes(id));
}

// Ember / Editor / Overview share one narrow floor; the browser viewport
// keeps a little more room. The stage clamps shared links and nudges on
// over-tight opens against these numbers (fitPanesToWidth below), and divider
// resizes clamp against them too.
export const STUDIO_PANE_MIN_WIDTH: Record<StudioPaneId, number> = {
  ember: 260,
  editor: 260,
  browser: 300,
  overview: 260,
  triggers: 300,
};

// Stage chrome for the fit math; must match the stage p-3 and the divider
// width (the resize dividers are the inter-pane gap) in StudioShell.tsx.
export const STUDIO_STAGE_PADDING_PX = 24;
export const STUDIO_STAGE_GAP_PX = 12;

// The Doc reads as prose, so the Editor keeps more room while it shows the Doc.
export const STUDIO_DOC_MIN_WIDTH = 360;
// A pane collapsed to make room for the Doc keeps this strip in its slot.
export const STUDIO_PANE_STRIP_WIDTH_PX = 36;
// Panes give way to the Doc in this order; the Editor never collapses.
const DOC_COLLAPSE_ORDER: readonly StudioPaneId[] = [
  "triggers",
  "browser",
  "overview",
  "ember",
];

// Panes to collapse into strips so the Editor's Doc keeps STUDIO_DOC_MIN_WIDTH.
// Stops as soon as the row fits, or when nothing else can give way.
export function panesCollapsedForDoc(
  panes: readonly StudioPaneId[],
  stageWidth: number,
): StudioPaneId[] {
  if (stageWidth <= 0 || !panes.includes("editor")) {
    return [];
  }
  const collapsed: StudioPaneId[] = [];
  const fits = () => {
    const laid = panes.filter((id) => !collapsed.includes(id));
    const total =
      laid.reduce(
        (sum, id) =>
          sum +
          (id === "editor" ? STUDIO_DOC_MIN_WIDTH : STUDIO_PANE_MIN_WIDTH[id]),
        0,
      ) +
      collapsed.length * (STUDIO_PANE_STRIP_WIDTH_PX + STUDIO_STAGE_GAP_PX) +
      STUDIO_STAGE_GAP_PX * (laid.length - 1) +
      STUDIO_STAGE_PADDING_PX;
    return total <= stageWidth;
  };
  for (const id of DOC_COLLAPSE_ORDER) {
    if (fits()) break;
    if (panes.includes(id)) collapsed.push(id);
  }
  return collapsed;
}

function isStudioPaneId(value: string): value is StudioPaneId {
  return (STUDIO_PANE_IDS as readonly string[]).includes(value);
}

export function panesListEqual(
  a: readonly StudioPaneId[],
  b: readonly StudioPaneId[],
): boolean {
  return a.length === b.length && a.every((id, index) => id === b[index]);
}

export function panesFitWidth(
  panes: readonly StudioPaneId[],
  stageWidth: number,
): boolean {
  if (panes.length === 0) {
    return true;
  }
  const total =
    panes.reduce((sum, id) => sum + STUDIO_PANE_MIN_WIDTH[id], 0) +
    STUDIO_STAGE_PADDING_PX +
    STUDIO_STAGE_GAP_PX * (panes.length - 1);
  return total <= stageWidth;
}

// Degrade an over-wide open list to its longest leading prefix that fits at
// min-widths; the first pane always survives so a link never lands on nothing.
export function fitPanesToWidth(
  panes: readonly StudioPaneId[],
  stageWidth: number,
): StudioPaneId[] {
  const kept: StudioPaneId[] = [];
  for (const id of panes) {
    if (!panesFitWidth([...kept, id], stageWidth)) {
      break;
    }
    kept.push(id);
  }
  if (kept.length === 0 && panes.length > 0) {
    kept.push(panes[0]!);
  }
  return kept;
}

// Ordered open-pane list from an explicit ?panes= value; unknown entries and
// duplicates are dropped. null means the param was absent (callers fall back to
// the deep-link mapping); an empty value is an explicit "no panes open".
export function parsePanesParam(raw: string | null): StudioPaneId[] | null {
  if (raw === null) {
    return null;
  }
  const result: StudioPaneId[] = [];
  for (const token of raw.split(",")) {
    const name = token.trim();
    const id = STUDIO_PANE_ID_ALIASES[name] ?? name;
    if (isStudioPaneId(id) && !result.includes(id)) {
      result.push(id);
    }
  }
  return result;
}

export function panesFromDeepLink(
  params: {
    runId: string | null;
    active: string | null;
    blockLabel: string | null;
    systemFocus?: boolean;
  },
  defaultPanes: readonly StudioPaneId[] = DEFAULT_STUDIO_PANES,
): StudioPaneId[] {
  return (params.runId || params.active) && !params.systemFocus
    ? runAppendPanes()
    : withoutDesktopAppBrowser(defaultPanes);
}

export function resolveOpenPanes(
  search: string,
  defaultPanes: readonly StudioPaneId[] = DEFAULT_STUDIO_PANES,
): StudioPaneId[] {
  const params = new URLSearchParams(search);
  const explicit = parsePanesParam(params.get(STUDIO_PANES_PARAM));
  let panes =
    explicit ??
    panesFromDeepLink(
      {
        runId: params.get("wr"),
        active: params.get("active"),
        blockLabel: params.get("bl"),
        systemFocus: params.has(SYSTEM_RUN_FOCUS_PARAM),
      },
      defaultPanes,
    );
  const view = params.get("view");
  const requiredPane = view === "recording" ? "browser" : "overview";
  // "code" is a removed view; its old links still open the Overview pane, which shows the timeline.
  const hasContentView =
    view !== null &&
    [
      "recording",
      "timeline",
      "outputs",
      "inputs",
      "api",
      "results",
      "code",
    ].includes(view);
  if (params.get("embed") === "true") {
    if (hasContentView) return [requiredPane];
    panes =
      explicit?.length &&
      explicit.every((id) => id === "browser" || id === "overview")
        ? explicit
        : [requiredPane];
  }
  if (hasContentView) {
    panes = [requiredPane, ...panes.filter((id) => id !== requiredPane)];
  }
  return panes;
}

// Every pane opened during this visit, in layout order, with each closed pane
// kept just before the open pane that followed it when it closed.
export function rememberPaneSlots(
  slots: readonly StudioPaneId[],
  panes: readonly StudioPaneId[],
): StudioPaneId[] {
  const anchored = new Map<StudioPaneId, StudioPaneId[]>();
  const trailing: StudioPaneId[] = [];
  slots.forEach((id, index) => {
    if (panes.includes(id)) return;
    const anchor = slots.slice(index + 1).find((next) => panes.includes(next));
    if (anchor === undefined) {
      trailing.push(id);
    } else {
      anchored.set(anchor, [...(anchored.get(anchor) ?? []), id]);
    }
  });
  return [
    ...panes.flatMap((id) => [...(anchored.get(id) ?? []), id]),
    ...trailing,
  ];
}

// Close panes splice; open panes return to their remembered slot, or append
// when this visit has no slot for them. List order is the layout order.
export function togglePane(
  panes: readonly StudioPaneId[],
  id: StudioPaneId,
  slots: readonly StudioPaneId[] = [],
): StudioPaneId[] {
  return panes.includes(id)
    ? panes.filter((p) => p !== id)
    : withPaneOpen(panes, id, slots);
}

export function withPaneOpen(
  panes: readonly StudioPaneId[],
  id: StudioPaneId,
  slots: readonly StudioPaneId[] = [],
): StudioPaneId[] {
  if (panes.includes(id)) return [...panes];
  const slot = slots.indexOf(id);
  const before =
    slot === -1
      ? undefined
      : slots.slice(slot + 1).find((next) => panes.includes(next));
  if (before === undefined) return [...panes, id];
  const index = panes.indexOf(before);
  return [...panes.slice(0, index), id, ...panes.slice(index)];
}

export function withPanesOpen(
  panes: readonly StudioPaneId[],
  ids: readonly StudioPaneId[],
): StudioPaneId[] {
  return ids.reduce<StudioPaneId[]>(
    (acc, id) => withPaneOpen(acc, id),
    [...panes],
  );
}

export function withPaneClosed(
  panes: readonly StudioPaneId[],
  id: StudioPaneId,
): StudioPaneId[] {
  return panes.filter((p) => p !== id);
}
// Commas are legal unencoded in query values and parse back identically; keep
// ?panes=ember,browser readable no matter which writer serialized last.
export function toReadableSearch(params: URLSearchParams): string {
  const raw = params.toString().replace(/%2C/g, ",");
  return raw ? `?${raw}` : "";
}

// The pane layout keys the focused run off ?wr=; the short /runs/{wr} URL carries
// it in the path instead, so pane RESOLUTION runs against a search that reflects
// that run. This is never written back — the address bar stays paramless.
export function searchWithRunReference(
  search: string,
  runId: string | undefined,
): string {
  if (!runId) {
    return search;
  }
  const params = new URLSearchParams(search);
  if (params.has("wr")) {
    return search;
  }
  params.set("wr", runId);
  // This run came from outside the query, so it is the user's, not an Ember
  // focus. Any marker left in the search belongs to a run that is gone —
  // keeping it would pin a genuine run view to the edit class.
  params.delete(SYSTEM_RUN_FOCUS_PARAM);
  return toReadableSearch(params);
}
