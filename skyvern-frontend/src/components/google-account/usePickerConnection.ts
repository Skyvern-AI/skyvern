import { useEffect, useId, useRef } from "react";
import { create } from "zustand";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import {
  selectAutomaticEditsLocked,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";

type Provider = "google" | "microsoft";
type Start = { value: string; orgId: ReturnType<typeof useActiveOrgId> };
type SignIn = {
  // The step's account and workspace when the sign-in started.
  start: Start;
  // The account that the step got by itself since then.
  filled?: string;
  // The account that the sign-in brought.
  id?: string;
};

// By step, because the canvas and the document each show a picker of it, and a picker can close during a sign-in.
const useSignIns = create<Record<string, SignIn | undefined>>(() => ({}));

const keyOf = (provider: Provider, step: string) => `${provider}:${step}`;

function updateSignIn(key: string, change: Partial<SignIn>) {
  const signIn = useSignIns.getState()[key];
  if (signIn) useSignIns.setState({ [key]: { ...signIn, ...change } });
}

// The account of a sign-in may replace an automatic pick, but no choice of a person.
export function recordAutomaticPick(nodeId: string, credentialId: string) {
  updateSignIn(keyOf("google", nodeId), { filled: credentialId });
}

export function usePickerConnection({
  nodeId,
  value,
  onChange,
  isUsable,
  disabled = false,
  provider = "google",
  triggerForm = false,
}: {
  nodeId: string;
  value: string;
  onChange: (value: string) => void;
  // Whether the step can work with the account; undefined until the reloaded list has it.
  isUsable: (id: string) => boolean | undefined;
  disabled?: boolean;
  provider?: Provider;
  // Every trigger form has the same node id, so each form keeps its own sign-in.
  triggerForm?: boolean;
}) {
  const formId = useId();
  const key = keyOf(provider, triggerForm ? formId : nodeId);
  const signIn = useSignIns((all) => all[key]);
  const activeOrgId = useActiveOrgId();
  const editorLocked = useWorkflowYamlEditorStore(selectAutomaticEditsLocked);
  const waits = disabled || (!triggerForm && editorLocked);
  const usable = signIn?.id ? isUsable(signIn.id) : undefined;
  const select = useRef(onChange);
  select.current = onChange;
  const applied = useRef<{ start: Start; value: string }>();

  useEffect(() => {
    if (!signIn?.id) return;
    const { start, filled, id } = signIn;
    if (
      value === id ||
      usable === false ||
      activeOrgId !== start.orgId ||
      // A person, the YAML, or Ember gave the step another account in the meantime.
      (value !== start.value && value !== filled)
    ) {
      useSignIns.setState({ [key]: undefined });
      return;
    }
    if (!usable || waits) return;
    if (
      !triggerForm &&
      selectAutomaticEditsLocked(useWorkflowYamlEditorStore.getState())
    )
      return;
    // The stores below render the editor at once, before the step has its new account.
    if (applied.current?.start === start && applied.current.value === value)
      return;
    applied.current = { start, value };
    if (!triggerForm) useWorkflowSnapshotStore.getState().markUserEdit();
    select.current(id);
    if (!triggerForm) useWorkflowHasChangesStore.getState().setHasChanges(true);
  }, [signIn, usable, waits, value, activeOrgId, key, triggerForm]);

  const origin = useRef({ orgId: activeOrgId, nodeId });
  const finish = useRef<(id: string) => void>(() => {});
  // The account that a person chooses stays, also when a sign-in ends after that.
  const picked = () => useSignIns.setState({ [key]: undefined });
  return {
    // It returns the function that gives the step the new account, also after this picker is gone.
    begin: () => {
      const start = { value, orgId: activeOrgId };
      origin.current = { orgId: activeOrgId, nodeId };
      useSignIns.setState({ [key]: { start } });
      finish.current = (id: string) => {
        if (useSignIns.getState()[key]?.start === start)
          updateSignIn(key, { id });
      };
      return finish.current;
    },
    onConnected: (id: string) => finish.current(id),
    filled: (id: string) => updateSignIn(key, { filled: id }),
    picked,
    // For each account in the list: the select reports a change only, not that a person chose the same one again.
    itemProps: {
      onPointerUp: (event: React.PointerEvent) => {
        if (event.pointerType === "mouse" && !event.defaultPrevented) picked();
      },
      onClick: (event: React.MouseEvent) => {
        if (!event.defaultPrevented) picked();
      },
      onKeyDown: (event: React.KeyboardEvent) => {
        if (event.defaultPrevented) return;
        if (event.key === "Enter") picked();
        // Radix runs next and prevents Space only when it selects an item.
        if (event.key === " ") {
          queueMicrotask(() => {
            if (event.defaultPrevented) picked();
          });
        }
      },
    },
    // No automatic change now.
    waits,
    connecting: signIn?.id !== undefined,
    activeOrgId,
    isCurrent: () =>
      activeOrgId === origin.current.orgId && nodeId === origin.current.nodeId,
  };
}
