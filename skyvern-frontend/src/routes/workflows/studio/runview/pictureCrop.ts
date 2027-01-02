import type { ActionsApiResponse } from "@/api/types";
import { typedCode } from "./actionWords";
import type { HeroSelection } from "./HeroScreenshot";
import type { PageColumns } from "./usePageColumns";

export type Box = NonNullable<ActionsApiResponse["target_box"]>;
export type Size = Pick<Box, "width" | "height">;

// The newest picture of the step can stand in for an action's own only if nothing happened after it.
export function isLast(
  action: ActionsApiResponse,
  newestFirst: ActionsApiResponse[],
) {
  const newest = newestFirst.find(
    (item) =>
      item.action_id === action.action_id ||
      (item.action_type !== "complete" && item.action_type !== "terminate"),
  );
  return newest?.action_id === action.action_id;
}

export function actionShot(
  action: ActionsApiResponse,
  blockId: string,
  target = false,
  last = false,
): Extract<HeroSelection, { kind: "action" }> {
  return {
    kind: "action",
    artifactId:
      (target && action.target_screenshot_artifact_id) ||
      action.screenshot_artifact_id ||
      null,
    stepId: action.step_id,
    actionOrder: action.action_order,
    workflowRunBlockId: blockId,
    ownOnly: !last,
  };
}

// A shared whole page needs only one layer. Separate crops can have different rings.
export function groupPreviews(
  actions: ActionsApiResponse[],
  mainId: string | null,
  activeId?: string | null,
  kept: (string | undefined)[] = [],
) {
  const marked = actions.some(
    (a) => a.target_box && a.target_screenshot_artifact_id === mainId,
  );
  const active = Math.max(
    0,
    actions.findIndex((a) => a.action_id === activeId),
  );
  const previews = new Map<string, ActionsApiResponse>();
  let requested: string | undefined;
  actions.forEach((action, i) => {
    const target = action.target_box && action.target_screenshot_artifact_id;
    const page = action.screenshot_artifact_id;
    if (target ? target === mainId : page && page === mainId && !marked) return;
    const key = target || !page ? action.action_id : page;
    // Only the lines around the active one, and what still shows: a long form has hundreds.
    if (Math.abs(i - active) > 2 && !kept.includes(key)) return;
    previews.set(key, action);
    if (action.action_id === activeId) requested = key;
  });
  return { previews, requested };
}

export function marksOn(actions: ActionsApiResponse[], id: string, size: Size) {
  return actions.flatMap((action) => {
    const box = action.target_box;
    const picture = action.target_screenshot_artifact_id;
    if (
      !box ||
      picture !== id ||
      !(
        box.width > 0 &&
        box.height > 0 &&
        box.x >= 0 &&
        box.y >= 0 &&
        box.x + box.width <= size.width &&
        box.y + box.height <= size.height
      )
    )
      return [];
    const type: string = action.action_type;
    const pointer =
      type === "click" ||
      type === "left_mouse" ||
      type === "download_file" ||
      type === "checkbox";
    const field =
      type === "input_text" ||
      type === "paste_text" ||
      type === "verification_code" ||
      type === "select_option" ||
      type === "upload_file";
    const code = typedCode(action);
    return [{ ...box, id: action.action_id, pointer, field, code }];
  });
}

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(value, max));
}

export function pageCrop(
  size: Size,
  [left, right]: PageColumns,
  available: number,
  ratio: number,
): Box {
  const width = Math.min(
    size.width,
    Math.max(available / 0.75, (right - left + 2 / 30) * size.width),
  );
  const center = ((left + right) * size.width) / 2;
  return {
    x: clamp(center - width / 2, 0, size.width - width),
    y: 0,
    width,
    height: width / ratio,
  };
}

export function pictureCrop(
  size: Size,
  boxes: (Box & { pointer?: boolean; field?: boolean })[],
  available: number,
  ratio: number,
  mode: "action" | "group" | "login",
  [start, end]: PageColumns = [0, 1],
): Box | null {
  if (!boxes.length) return null;
  const group = mode !== "action";
  const login = mode === "login";
  const left = Math.min(...boxes.map((b) => b.x));
  const top = Math.min(...boxes.map((b) => b.y));
  const halfSizeWidth = available * 2;
  const fullRight = Math.max(...boxes.map((b) => b.x + b.width));
  const right =
    login || fullRight - left <= halfSizeWidth
      ? fullRight
      : Math.max(
          ...boxes.map(
            (b) => b.x + (b.field ? Math.min(260, b.width) : b.width),
          ),
        );
  const bottom = Math.max(...boxes.map((b) => b.y + b.height));
  const span = right - left;
  const tall = bottom - top;
  const scale = group
    ? boxes.length === 1
      ? 0.6
      : 0.75
    : clamp(32 / tall, 0.55, 0.75);
  const width = login
    ? Math.min(
        size.width,
        Math.max(available / 0.8, span + 96, (tall + 16) * ratio),
      )
    : Math.min(
        size.width,
        size.height * ratio,
        Math.max(
          available / scale,
          span + 96,
          group ? Math.min(span * 1.4, 760) : 0,
          group ? (tall + 96) * ratio : 0,
        ),
      );
  const height = width / ratio;
  const narrow = end - start < 0.58;
  const content = narrow ? (end - start) * size.width + 48 : 0.58 * size.width;
  const center = narrow ? ((start + end) * size.width) / 2 : size.width / 2;
  const column = Math.max(content, width);
  const columnLeft = center - column / 2;
  const want = (left + right - width) / 2;
  const margin = Math.min(narrow ? 24 : 48, (width - span) / 2);
  const x = clamp(
    clamp(want, columnLeft, columnLeft + column - width),
    right + margin - width,
    left - margin,
  );
  // What belongs to a pressed button stands above it: the name, the form.
  const press = !group && boxes.some((b) => b.pointer);
  const above = height * (press ? 0.8 : mode === "group" ? 0.65 : 0.62);
  const y =
    tall >= height
      ? top - 8
      : clamp((top + bottom) / 2 - above, bottom - height, top);
  // A website's header is whole in the picture, or not in it.
  const fromPageTop = y < 80 && bottom + 24 <= height;
  return {
    width,
    height,
    x: clamp(x, 0, size.width - width),
    y: fromPageTop ? 0 : clamp(y, 0, size.height - height),
  };
}
