import { useLayoutEffect, useState } from "react";
import { Theme, ThemeProviderContext } from "./themeProviderContext";
import { readStorage } from "@/util/readStorage";

const THEME_STORAGE_KEY = "skyvern-theme";

export type ThemeProviderProps = {
  children: React.ReactNode;
  defaultTheme?: Theme;
};

export function ThemeProvider({
  children,
  defaultTheme = "system",
  ...props
}: ThemeProviderProps) {
  const [pickedTheme, setPickedTheme] = useState(() =>
    readStorage(() => localStorage.getItem(THEME_STORAGE_KEY) as Theme | null),
  );
  const [pageTheme, setPageTheme] = useState<Theme | null>(
    // The page's own script can set a theme before the first frame.
    () =>
      (document.documentElement.dataset.pageTheme as Theme | undefined) ?? null,
  );
  const theme = pickedTheme ?? pageTheme ?? defaultTheme;

  useLayoutEffect(() => {
    const root = window.document.documentElement;
    root.classList.remove("light", "dark");

    if (theme === "system") {
      const systemTheme = window.matchMedia("(prefers-color-scheme: dark)")
        .matches
        ? "dark"
        : "light";

      root.classList.add(systemTheme);
      return;
    }

    root.classList.add(theme);
  }, [theme]);

  const value = {
    theme,
    setTheme: (theme: Theme) => {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
      setPickedTheme(theme);
    },
    setPageTheme,
  };

  return (
    <ThemeProviderContext.Provider {...props} value={value}>
      {children}
    </ThemeProviderContext.Provider>
  );
}
