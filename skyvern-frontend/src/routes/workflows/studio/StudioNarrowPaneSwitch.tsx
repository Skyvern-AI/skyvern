import {
  EMBER_ATTENTION_LABEL,
  useEmberHeaderStore,
} from "@/store/useEmberHeaderStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { cn } from "@/util/utils";

import { paneLabel, paneMeta } from "./paneMeta";
import { type StudioPaneId } from "./panes";
import { StudioPaneAttentionDot } from "./StudioPaneAttentionDot";

/** Phone-width pane switch: the studio shows one pane, this picks which. */
export function StudioNarrowPaneSwitch({
  ids,
  shown,
  onShow,
}: {
  ids: readonly StudioPaneId[];
  shown: StudioPaneId | undefined;
  onShow: (id: StudioPaneId) => void;
}) {
  const browserActivity = useStudioBrowserStore((s) => s.hasUnseenActivity);
  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const emberAttention = useEmberHeaderStore((s) => s.attention);
  return (
    <nav
      aria-label="Pane switch"
      data-studio-pane-switch
      className="flex shrink-0 items-center gap-1 border-t border-border bg-slate-elevation2 px-2 pb-[max(0.375rem,env(safe-area-inset-bottom))] pt-1.5"
    >
      {ids.map((id) => {
        const { icon: Icon } = paneMeta(id, computer);
        const active = id === shown;
        // Only another pane's news needs a dot; the shown pane says it itself.
        const activity = id === "browser" && browserActivity && !active;
        const awaiting = id === "ember" && !active ? emberAttention : null;
        return (
          <button
            key={id}
            type="button"
            aria-pressed={active}
            aria-label={
              activity
                ? `${paneLabel(id, computer)}, new activity`
                : awaiting
                  ? `Ember, ${EMBER_ATTENTION_LABEL[awaiting]}`
                  : undefined
            }
            onClick={() => onShow(id)}
            className={cn(
              "inline-flex h-11 min-w-0 flex-1 flex-col items-center justify-center gap-1 rounded-md px-1 text-[11px] font-medium leading-tight",
              "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              active
                ? "bg-accent text-foreground"
                : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
            )}
          >
            <span className="relative inline-flex">
              <Icon className="size-4 shrink-0" aria-hidden />
              {activity ? (
                <StudioPaneAttentionDot
                  tone="activity"
                  title={`New ${paneLabel(id, computer).toLowerCase()} activity`}
                />
              ) : awaiting ? (
                <StudioPaneAttentionDot
                  tone="waiting"
                  title={`Ember, ${EMBER_ATTENTION_LABEL[awaiting]}`}
                />
              ) : null}
            </span>
            <span className="max-w-full truncate">
              {paneLabel(id, computer)}
            </span>
          </button>
        );
      })}
    </nav>
  );
}
