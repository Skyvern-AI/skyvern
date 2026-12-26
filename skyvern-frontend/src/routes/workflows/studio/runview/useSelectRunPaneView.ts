import { useCallback } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import {
  type RunPaneView,
  useRunPaneViewStore,
} from "@/store/useRunPaneViewStore";

import { toReadableSearch } from "../panes";
import { useStudioPanes } from "../useStudioPanes";

export function useSelectRunPaneView(): (view: RunPaneView) => void {
  const setView = useRunPaneViewStore((s) => s.setView);
  const location = useLocation();
  const navigate = useNavigate();
  const { openPane, resolveLivePanes } = useStudioPanes();
  return useCallback(
    (nextView: RunPaneView) => {
      setView(nextView);
      const next = new URLSearchParams(location.search);
      next.set("view", nextView);
      if (!resolveLivePanes().includes("overview")) openPane("overview");
      navigate({ search: toReadableSearch(next) }, { replace: true });
    },
    [location.search, navigate, openPane, resolveLivePanes, setView],
  );
}
