import type { KeyboardEvent } from "react";

export function skipHeldPress(event: KeyboardEvent) {
  if (event.repeat && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
  }
}
