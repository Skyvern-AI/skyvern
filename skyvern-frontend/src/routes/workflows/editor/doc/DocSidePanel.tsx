import { useEffect, useRef } from "react";
import { Cross2Icon } from "@radix-ui/react-icons";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { BlockConfigForm } from "../panels/BlockConfigForm";
import { WorkflowSettingsEditor } from "../nodes/StartNode/WorkflowSettingsEditor";
import { isWorkflowBlockNode, type AppNode } from "../nodes";
import { blockTypeFromNode } from "../nodes/blockTypeFromNode";
import { WorkflowBlockIcon } from "../nodes/WorkflowBlockIcon";
import { workflowBlockTitle } from "../nodes/types";
import type { WorkflowBlockType } from "../../types/workflowTypes";
import { docLearnContent, type DocLearnContent } from "./docLearnContent";
import { docStepCaption, docStepTitle } from "./docStepRegistry";

export function DocSidePanel({
  tab,
  onTabChange,
  accountRequest,
  selectedStep,
  editable,
  settingsReadable,
  learn,
  onLearn,
  onClose,
}: {
  tab: string;
  onTabChange: (tab: string) => void;
  // A new object for each "Choose account".
  accountRequest: object | null;
  selectedStep?: AppNode;
  editable: boolean;
  settingsReadable: boolean;
  learn: DocLearnContent;
  onLearn: (content: DocLearnContent) => void;
  onClose: () => void;
}) {
  const selectedStepId = selectedStep?.id;
  const blockType = (
    selectedStep && isWorkflowBlockNode(selectedStep)
      ? selectedStep.type === "dataExport"
        ? "data_export"
        : blockTypeFromNode(selectedStep)
      : null
  ) as WorkflowBlockType | null;
  const panelRef = useRef<HTMLElement>(null);
  const tabsRef = useRef<HTMLDivElement>(null);
  const revealRef = useRef<ResizeObserver | null>(null);
  useEffect(() => {
    const frame = requestAnimationFrame(() =>
      panelRef.current
        ?.querySelector<HTMLButtonElement>('[role="tab"][data-state="active"]')
        ?.focus(),
    );
    return () => cancelAnimationFrame(frame);
  }, [selectedStepId, learn.id]);
  // The form still grows while its texts and its account list load, so one scroll would not hold.
  useEffect(() => {
    const panel = panelRef.current;
    const tabs = tabsRef.current;
    if (!accountRequest || !panel || !tabs) return;
    const observer = new ResizeObserver(() => {
      const field = panel
        .querySelector("[data-account-field]")
        ?.getBoundingClientRect();
      const top = tabs.getBoundingClientRect().bottom;
      const { bottom } = panel.getBoundingClientRect();
      if (field && (field.top < top || field.bottom > bottom))
        panel.scrollTop += (field.top + field.bottom - top - bottom) / 2;
    });
    observer.observe(panel.firstElementChild!);
    revealRef.current = observer;
    return () => observer.disconnect();
  }, [accountRequest]);
  const stopReveal = () => revealRef.current?.disconnect();
  return (
    <aside
      ref={panelRef}
      aria-label="Document panel"
      onWheel={stopReveal}
      onPointerDown={stopReveal}
      onKeyDown={stopReveal}
      className="absolute inset-0 z-20 overflow-y-auto bg-slate-elevation1 sm:relative sm:inset-auto sm:w-[22rem] sm:max-w-[36%] sm:shrink-0 sm:border-l sm:border-border"
    >
      <Tabs value={tab} onValueChange={onTabChange}>
        {/* Sticky: the panel scrolls as one, and a long settings form would carry the close control out of view. */}
        <div
          ref={tabsRef}
          className="sticky top-0 z-10 flex items-center gap-2 border-b border-border bg-slate-elevation1 px-4 py-2"
        >
          <TabsList>
            <TabsTrigger value="settings">Settings</TabsTrigger>
            <TabsTrigger value="learn">Learn</TabsTrigger>
          </TabsList>
          <button
            type="button"
            aria-label="Close document panel"
            title="Close (Esc)"
            onClick={onClose}
            className="ml-auto inline-flex items-center gap-1 rounded px-2 py-1 text-[13px] text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Cross2Icon aria-hidden className="size-4" />
            Close
          </button>
        </div>
        <TabsContent value="settings" className="px-4 pb-4">
          {selectedStep && (
            <div className="mb-4 min-w-0 text-sm" aria-label="Selected step">
              <div className="flex min-w-0 items-center gap-2">
                {blockType && (
                  <WorkflowBlockIcon
                    workflowBlockType={blockType}
                    className="size-4 shrink-0"
                  />
                )}
                <span className="shrink-0">
                  {selectedStep.type === "start"
                    ? "Agent settings"
                    : blockType
                      ? workflowBlockTitle[blockType]
                      : selectedStep.type}
                </span>
              </div>
              {selectedStep.type !== "start" && (
                <>
                  <p className="mt-1 truncate text-sm font-medium">
                    {docStepCaption(selectedStep) ?? docStepTitle(selectedStep)}
                  </p>
                  <p
                    className="truncate font-mono text-xs text-muted-foreground"
                    title={selectedStep.data.label}
                  >
                    {selectedStep.data.label}
                  </p>
                </>
              )}
            </div>
          )}
          {selectedStepId && editable ? (
            <BlockConfigForm key={selectedStepId} blockId={selectedStepId} />
          ) : selectedStepId &&
            selectedStep?.type === "start" &&
            settingsReadable ? (
            <WorkflowSettingsEditor blockId={selectedStepId} locked />
          ) : (
            <p className="text-sm text-muted-foreground">
              {selectedStepId
                ? selectedStep?.type === "start"
                  ? "Open Visual to inspect the agent’s settings."
                  : "Open Visual to inspect this step’s settings."
                : "Choose a step to edit its settings."}
            </p>
          )}
        </TabsContent>
        <TabsContent value="learn" className="px-4 pb-4">
          <h2 className="mb-3 text-lg font-semibold">{learn.title}</h2>
          <p className="whitespace-pre-wrap text-sm leading-6 text-muted-foreground">
            {learn.description}
          </p>
          <div className="mt-6 space-y-2">
            {docLearnContent
              .filter((content) => content.id !== learn.id)
              .map((content) => (
                <button
                  key={content.id}
                  type="button"
                  onClick={() => onLearn(content)}
                  className="block w-full rounded border-b border-border py-2 text-left text-sm outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {content.title}
                </button>
              ))}
          </div>
        </TabsContent>
      </Tabs>
    </aside>
  );
}
