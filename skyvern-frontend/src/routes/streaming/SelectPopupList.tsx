import { useEffect, useRef, useState, type RefObject } from "react";
import { cn } from "@/util/utils";
import type { SelectPopup } from "./useCdpInput";

const MAX_LIST_HEIGHT = 320;
const EDGE_MARGIN = 4;
const TYPEAHEAD_RESET_MS = 1000;
// The stream container forwards wheel input to the remote page except from inside this list.
export const STREAM_POPUP_ATTRIBUTE = "data-stream-popup";

// Like Chrome's list: typed letters jump to the next enabled option starting with them.
function typeaheadMatch(
  popup: SelectPopup,
  active: number,
  typed: string,
): number | null {
  const count = popup.options.length;
  // Repeating one letter cycles through the options starting with it, as in Chrome.
  const search = Array.from(typed).every((c) => c === typed[0])
    ? typed[0]!
    : typed;
  const start = search.length === 1 ? active + 1 : active;
  for (let offset = 0; offset < count; offset++) {
    const position = (start + offset) % count;
    const option = popup.options[position]!;
    if (
      !option.disabled &&
      option.label.trim().toLowerCase().startsWith(search)
    ) {
      return position;
    }
  }
  return null;
}

function nextEnabled(
  popup: SelectPopup,
  from: number,
  step: 1 | -1,
): number | null {
  for (let i = from + step; i >= 0 && i < popup.options.length; i += step) {
    if (!popup.options[i]!.disabled) return i;
  }
  return null;
}

// Chrome's option list for a <select> never reaches the screencast, so this draws
// it over the frame at the select's position.
function SelectPopupList({
  popup,
  frameRef,
  aspectRatio,
  containerRef,
}: {
  popup: SelectPopup;
  frameRef: RefObject<HTMLDivElement>;
  aspectRatio: number;
  containerRef: RefObject<HTMLDivElement>;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const typedRef = useRef({ text: "", at: 0 });
  const [active, setActive] = useState(() =>
    Math.max(
      0,
      popup.options.findIndex((o) => o.index === popup.selectedIndex),
    ),
  );

  useEffect(() => {
    listRef.current?.focus();
  }, []);

  useEffect(() => {
    listRef.current
      ?.querySelector(`[data-position="${active}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const frame = frameRef.current;
  const container = containerRef.current;
  if (!frame || !container) {
    return null;
  }
  const boxRect = frame.getBoundingClientRect();
  const containerRect = container.getBoundingClientRect();
  // The frame is drawn object-contain, so the picture may be letterboxed inside its box.
  let frameWidth = boxRect.width;
  let frameHeight = boxRect.height;
  if (boxRect.width / boxRect.height > aspectRatio) {
    frameWidth = boxRect.height * aspectRatio;
  } else {
    frameHeight = boxRect.width / aspectRatio;
  }
  const frameLeft =
    boxRect.left - containerRect.left + (boxRect.width - frameWidth) / 2;
  const frameTop =
    boxRect.top - containerRect.top + (boxRect.height - frameHeight) / 2;
  const left = frameLeft + popup.rect.x * frameWidth;
  const selectTop = frameTop + popup.rect.y * frameHeight;
  const selectBottom = selectTop + popup.rect.height * frameHeight;
  const spaceBelow = containerRect.height - selectBottom - EDGE_MARGIN;
  const spaceAbove = selectTop - EDGE_MARGIN;
  const openBelow = spaceBelow >= Math.min(spaceAbove, MAX_LIST_HEIGHT);
  const maxHeight = Math.min(
    MAX_LIST_HEIGHT,
    openBelow ? spaceBelow : spaceAbove,
  );

  const choose = (position: number) => {
    const option = popup.options[position];
    if (option && !option.disabled) {
      popup.choose(option.index);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    // Keys belong to the list while it is open, not to the remote page.
    e.stopPropagation();
    e.preventDefault();
    if (e.key === "ArrowDown") {
      setActive((current) => nextEnabled(popup, current, 1) ?? current);
    } else if (e.key === "ArrowUp") {
      setActive((current) => nextEnabled(popup, current, -1) ?? current);
    } else if (e.key === "Home") {
      setActive((current) => nextEnabled(popup, -1, 1) ?? current);
    } else if (e.key === "End") {
      setActive(
        (current) => nextEnabled(popup, popup.options.length, -1) ?? current,
      );
    } else if (
      e.key === "Enter" ||
      (e.key === " " && Date.now() - typedRef.current.at >= TYPEAHEAD_RESET_MS)
    ) {
      choose(active);
    } else if (e.key === "Escape" || e.key === "Tab") {
      popup.dismiss();
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const now = Date.now();
      const typed = typedRef.current;
      typed.text =
        (now - typed.at < TYPEAHEAD_RESET_MS ? typed.text : "") +
        e.key.toLowerCase();
      typed.at = now;
      const match = typeaheadMatch(popup, active, typed.text);
      if (match !== null) setActive(match);
    }
  };

  return (
    <div
      ref={listRef}
      role="listbox"
      tabIndex={-1}
      aria-activedescendant={`select-popup-option-${active}`}
      data-testid="select-popup-list"
      {...{ [STREAM_POPUP_ATTRIBUTE]: "" }}
      className="absolute z-20 overflow-y-auto rounded-sm border border-slate-300 bg-white py-1 text-sm text-slate-900 shadow-lg outline-none"
      style={{
        left,
        minWidth: popup.rect.width * frameWidth,
        maxWidth: Math.max(frameLeft + frameWidth - left, 160),
        maxHeight,
        ...(openBelow
          ? { top: selectBottom }
          : { bottom: containerRect.height - selectTop }),
      }}
      onKeyDown={handleKeyDown}
      onKeyUp={(e) => e.stopPropagation()}
      onBlur={() => popup.dismiss()}
      // Keep focus on the list so the blur above only fires for clicks elsewhere.
      onMouseDown={(e) => e.preventDefault()}
    >
      {popup.options.map((option, position) => {
        const showGroup =
          option.group !== null &&
          option.group !== popup.options[position - 1]?.group;
        return (
          <div key={option.index}>
            {showGroup && (
              <div className="truncate px-2 py-0.5 font-semibold">
                {option.group}
              </div>
            )}
            <div
              id={`select-popup-option-${position}`}
              data-position={position}
              role="option"
              aria-selected={option.index === popup.selectedIndex}
              aria-disabled={option.disabled}
              className={cn(
                "cursor-default truncate px-2 py-0.5",
                option.group !== null && "pl-5",
                option.disabled
                  ? "text-slate-400"
                  : position === active && "bg-blue-600 text-white",
              )}
              onMouseEnter={() => !option.disabled && setActive(position)}
              onClick={() => choose(position)}
            >
              {option.label || " "}
            </div>
          </div>
        );
      })}
    </div>
  );
}

export { SelectPopupList };
