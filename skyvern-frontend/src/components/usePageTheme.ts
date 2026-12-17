import { useLayoutEffect } from "react";
import type { Theme } from "./themeProviderContext";
import { useTheme } from "./useTheme";

export function usePageTheme(theme: Theme) {
  const { setPageTheme } = useTheme();
  useLayoutEffect(() => {
    setPageTheme(theme);
    return () => setPageTheme(null);
  }, [setPageTheme, theme]);
}
