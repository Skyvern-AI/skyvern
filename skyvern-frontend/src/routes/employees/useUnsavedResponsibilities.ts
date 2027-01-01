import {
  conflictingEmployee,
  type PutLines,
  showEmployeeError,
  useReadEmployeeAgain,
  useSaveResponsibilities,
} from "@/routes/employees/employeesApi";
import {
  type DraftLine,
  linesWithText,
  withSavedIds,
} from "@/routes/employees/responsibilityLines";
import { useAskLater } from "@/routes/employees/conflictWords";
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
  hasCursor,
  request,
} from "@/routes/employees/useResponsibilitiesDraft";
import {
  type FocusEvent,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";

// Nothing is saved before a click on "Save". Until then the words stay in the tab.
export function useUnsavedResponsibilities(employee: Employee) {
  const { employee_id: employeeId, responsibilities } = employee;
  const { mutateAsync, saving } = useSaveResponsibilities(employeeId);
  const readAgain = useReadEmployeeAgain(employeeId);
  const askLater = useAskLater(employee);
  const [shown, setShown] = useState<UnsavedResponsibilities>(
    () => readUnsaved(employeeId) ?? asSaved(responsibilities),
  );
  const state = useRef(shown);
  const newest = useRef(shown.theirs ?? responsibilities);
  const mounted = useRef(true);

  // Also for an answer that comes after somebody has left: the next visit starts
  // from the tab.
  function update(next: UnsavedResponsibilities) {
    const mine = withSavedIds(next.saved.lines, next.mine);
    state.current = { ...next, mine };
    storeUnsaved(employeeId, state.current);
    setShown(state.current);
  }

  function refresh() {
    // An answer that the server gave earlier can come last.
    if (responsibilities.version > newest.current.version)
      newest.current = responsibilities;
    // While a save runs, its answer comes first.
    if (saving) return;
    const next = receive(state.current, newest.current, hasCursor());
    if (next !== state.current) update(next);
  }

  async function send(put: PutLines, sent: DraftLine[], version: number) {
    try {
      const answer = (await put(request(sent, version))).responsibilities;
      const next = stored(state.current, sent, answer);
      update(next);
      return !isUnsaved(next);
    } catch (error) {
      const theirs = conflictingEmployee(error)?.responsibilities;
      if (!theirs) {
        showEmployeeError(error);
        return false;
      }
      const now = state.current;
      const unanswered = now.unanswered.slice(0, -1);
      const next = receive({ ...now, unanswered }, theirs, hasCursor());
      update(next);
      if (next.theirs) {
        if (!mounted.current) askLater(next.theirs);
      } else if (isUnsaved(next)) {
        // An earlier save of this page has arrived after all, this one hasn't.
        showEmployeeError(undefined);
      }
      return false;
    }
  }

  // Says if the server has stored the text of this click, and nothing new is unsaved.
  async function save() {
    const now = state.current;
    if (saving || !isUnsaved(now)) return false;
    // With somebody else's text on the page, this is "Keep my text".
    if (now.theirs)
      update({ ...asSaved(now.theirs, now.mine), mine: now.mine });
    const { saved, mine, unanswered } = state.current;
    const sent = linesWithText(mine);
    update({ saved, mine, unanswered: [...unanswered, sent] });
    // The answer may be lost, or late: somebody else may have saved since.
    return mutateAsync((put) => send(put, sent, saved.version)).finally(
      readAgain,
    );
  }

  function undo() {
    const { saved, mine, theirs } = state.current;
    update(asSaved(theirs ?? saved, mine));
  }

  function change(edit: (lines: DraftLine[]) => DraftLine[]) {
    const now = state.current;
    const mine = edit(now.mine);
    if (mine !== now.mine) update({ ...now, mine });
  }

  // Before the browser shows the page: a version that this person knows needs no box.
  useLayoutEffect(refresh);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    // "Back" can bring an old copy of this page. The tab knows what came after it.
    function onPageShow({ persisted }: PageTransitionEvent) {
      const { saved, mine } = state.current;
      if (persisted) update(readUnsaved(employeeId) ?? asSaved(saved, mine));
    }
    window.addEventListener("pageshow", onPageShow);
    return () => window.removeEventListener("pageshow", onPageShow);
  });

  const box = {
    onBlur({ relatedTarget, currentTarget }: FocusEvent) {
      // On the way to another line, no field has the cursor for a moment.
      if (!currentTarget.contains(relatedTarget)) refresh();
    },
  };

  return {
    lines: shown.mine,
    savedLines: shown.saved.lines,
    theirs: shown.theirs,
    unsaved: isUnsaved(shown),
    saving,
    change,
    save,
    undo,
    box,
  };
}
