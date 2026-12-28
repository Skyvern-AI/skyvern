import { useSyncExternalStore } from "react";

const desktop =
  typeof window === "undefined"
    ? undefined
    : window.matchMedia?.("(min-width: 768px)");

function subscribe(onChange: () => void) {
  desktop?.addEventListener("change", onChange);
  return () => desktop?.removeEventListener("change", onChange);
}

export function useIsBelowMd() {
  return useSyncExternalStore(
    subscribe,
    () => desktop?.matches === false,
    () => false,
  );
}
