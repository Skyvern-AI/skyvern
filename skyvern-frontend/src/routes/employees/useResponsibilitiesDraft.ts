import { toast } from "@/components/ui/use-toast";
import { useAskLater } from "@/routes/employees/conflictWords";
import {
  conflictingEmployee,
  employeeErrorMessage,
  type ResponsibilitiesRequest,
  saveResponsibilitiesOnPageExit,
  useSaveResponsibilities,
} from "@/routes/employees/employeesApi";
import {
  type DraftLine,
  linesWithText,
  sameLines,
} from "@/routes/employees/responsibilityLines";
import type { Employee } from "@/routes/employees/types";
import {
  asSaved,
  isUnsaved,
  readUnsaved,
  receive,
  stored,
  storeUnsaved,
  type UnsavedResponsibilities,
} from "@/routes/employees/unsavedResponsibilities";
import {
  type FocusEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

export function request(
  lines: DraftLine[],
  version: number,
): ResponsibilitiesRequest {
  return {
    expected_version: version,
    lines: lines.map(({ id, heading, text }) => ({ id, heading, text })),
  };
}

export function hasCursor(): boolean {
  const field = document.activeElement;
  return field instanceof HTMLElement && !!field.dataset.line;
}

export function useResponsibilitiesDraft(employee: Employee) {
  const { employee_id: employeeId, responsibilities, can_change } = employee;
  const { mutateAsync } = useSaveResponsibilities(employeeId);
  const [shown, setShown] = useState(() =>
    receive(
      (can_change && readUnsaved(employeeId)) || asSaved(responsibilities),
      responsibilities,
      false,
    ),
  );
  const state = useRef(shown);
  const newest = useRef(responsibilities);
  const mounted = useRef(true);
  const timer = useRef<number>();
  const edits = useRef(0);
  const running = useRef<Promise<boolean> | null>(null);
  const wanted = useRef(false);
  const later = useAskLater(employee, `/employees/train/${employeeId}`);
  const askLater = useRef(later);
  askLater.current = later;

  const update = useCallback(
    (next: UnsavedResponsibilities) => {
      state.current = next;
      if (can_change) storeUnsaved(employeeId, next);
      setShown(next);
    },
    [can_change, employeeId],
  );

  const refresh = useCallback(() => {
    if (running.current) return;
    const next = receive(state.current, newest.current, hasCursor());
    if (next !== state.current) update(next);
  }, [update]);

  const save = useCallback((): Promise<boolean> => {
    window.clearTimeout(timer.current);
    wanted.current = true;
    if (running.current) return running.current;
    if (state.current.theirs) return Promise.resolve(false);
    if (!isUnsaved(state.current)) return Promise.resolve(true);

    running.current = mutateAsync(async (put) => {
      try {
        while (wanted.current && isUnsaved(state.current)) {
          wanted.current = false;
          window.clearTimeout(timer.current);
          const { saved, mine, unanswered } = state.current;
          const sent = linesWithText(mine);
          let next: UnsavedResponsibilities;
          // Before the answer, because the page may be gone when it comes.
          update({ ...state.current, unanswered: [...unanswered, sent] });
          try {
            const answer = await put(request(sent, saved.version));
            next = stored(state.current, sent, answer.responsibilities);
          } catch (error) {
            const theirs = conflictingEmployee(error)?.responsibilities;
            if (theirs && theirs.version > saved.version) {
              next = receive(
                { ...state.current, unanswered },
                theirs,
                hasCursor(),
              );
              wanted.current = true;
            } else {
              next = receive(state.current, newest.current, hasCursor());
              if (!next.theirs) {
                const typedOn = !sameLines(
                  sent,
                  linesWithText(state.current.mine),
                );
                // With the old version, because a failed request proves no newer one.
                if (wanted.current && typedOn) continue;
                toast({
                  variant: "destructive",
                  title: "Couldn't save your changes",
                  description: employeeErrorMessage(error),
                });
                return false;
              }
            }
          }
          // A read may already have brought a newer version than this answer.
          update(receive(next, newest.current, hasCursor()));
          if (state.current.theirs) {
            if (!mounted.current) askLater.current(state.current.theirs);
            return false;
          }
        }
        return true;
      } finally {
        running.current = null;
        refresh();
      }
    });
    return running.current;
  }, [mutateAsync, refresh, update]);

  // What has just failed goes out again with the next change, not by itself.
  const saveNews = useCallback(() => {
    const { mine, unanswered } = state.current;
    const last = unanswered[unanswered.length - 1];
    if (running.current || !last || !sameLines(last, linesWithText(mine)))
      void save();
  }, [save]);

  const change = useCallback(
    (edit: (lines: DraftLine[]) => DraftLine[], lineDone = false) => {
      const next = edit(state.current.mine);
      if (next === state.current.mine) return;
      edits.current++;
      update({ ...state.current, mine: next });
      // A newer version that has waited for the cursor asks now.
      refresh();
      window.clearTimeout(timer.current);
      if (lineDone) void save();
      else timer.current = window.setTimeout(saveNews, 1000);
    },
    [refresh, save, saveNews, update],
  );

  const keepMine = useCallback(async () => {
    const { theirs, mine } = state.current;
    if (theirs) update({ ...asSaved(theirs, mine), mine });
    const atPress = edits.current;
    return (
      (await save()) &&
      edits.current === atPress &&
      !isUnsaved(state.current) &&
      sameLines(linesWithText(mine), state.current.saved.lines)
    );
  }, [save, update]);

  const takeTheirs = useCallback(() => {
    const { theirs, mine } = state.current;
    if (theirs) update(asSaved(theirs, mine));
  }, [update]);

  useEffect(() => {
    // An answer that the server gave earlier can come last.
    if (responsibilities.version > newest.current.version)
      newest.current = responsibilities;
    const { theirs } = state.current;
    refresh();
    // A newer version can also answer the question.
    if (theirs && !state.current.theirs) void save();
  }, [responsibilities, refresh, save]);

  useEffect(() => {
    mounted.current = true;
    update(state.current);
    // What an earlier visit left unsaved.
    void save();
    function onPageHide() {
      const { saved, mine, unanswered, theirs } = state.current;
      if (theirs || !isUnsaved(state.current)) return;
      const sent = linesWithText(mine);
      update({ ...state.current, unanswered: [...unanswered, sent] });
      saveResponsibilitiesOnPageExit(employeeId, request(sent, saved.version));
    }
    // "Back" can bring an old copy of this page. The tab knows what came after it.
    function onPageShow({ persisted }: PageTransitionEvent) {
      if (!persisted) return;
      const { saved, mine } = state.current;
      update((can_change && readUnsaved(employeeId)) || asSaved(saved, mine));
    }
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      mounted.current = false;
      window.removeEventListener("pageshow", onPageShow);
      // The tab may close before this save is done.
      void save().finally(() =>
        window.removeEventListener("pagehide", onPageHide),
      );
    };
  }, [can_change, employeeId, save, update]);

  const box = useMemo(
    () => ({
      onBlur({ relatedTarget, currentTarget }: FocusEvent) {
        // On the way to another line, no field has the cursor for a moment.
        if (!currentTarget.contains(relatedTarget)) refresh();
        saveNews();
      },
    }),
    [refresh, saveNews],
  );

  return {
    lines: shown.mine,
    theirs: shown.theirs,
    change,
    save,
    box,
    keepMine,
    takeTheirs,
  };
}
