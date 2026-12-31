import { useEffect } from "react";
import { useVisibleOnce } from "@/hooks/useVisibleOnce";

/** Calls `onReached` when the end of a list scrolls into view. Each new end needs its own key. */
export function ListEnd({ onReached }: { onReached: () => void }) {
  const { ref, visible } = useVisibleOnce<HTMLDivElement>();
  useEffect(() => {
    if (visible) onReached();
  }, [visible, onReached]);
  return <div ref={ref} className="h-px" />;
}

export function CutNote({ shown, total }: { shown: number; total: number }) {
  if (shown >= total) return null;
  return (
    <p className="pt-2 text-xs text-muted-foreground max-md:text-[13px]">
      The first {shown.toLocaleString("en-US")} of{" "}
      {total.toLocaleString("en-US")}
    </p>
  );
}
