import { createContext } from "react";

export type Theme = "dark" | "light" | "system";

type ThemeProviderState = {
  theme: Theme;
  setTheme: (theme: Theme) => void;
  /** The theme of the open page, used until the person picks a theme. */
  setPageTheme: (theme: Theme | null) => void;
};

const initialState: ThemeProviderState = {
  theme: "dark",
  setTheme: () => null,
  setPageTheme: () => null,
};

export const ThemeProviderContext =
  createContext<ThemeProviderState>(initialState);
