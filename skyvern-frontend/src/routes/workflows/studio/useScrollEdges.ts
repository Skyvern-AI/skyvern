import { useCallback, useEffect, useRef, useState } from "react";

const FADE_LEFT =
  "[mask-image:linear-gradient(to_right,transparent,#000_2.5rem)]";
const FADE_RIGHT =
  "[mask-image:linear-gradient(to_right,#000_calc(100%-2.5rem),transparent)]";
const FADE_BOTH =
  "[mask-image:linear-gradient(to_right,transparent,#000_2.5rem,#000_calc(100%-2.5rem),transparent)]";

/** Which edges of a scrolling element hide more content. Children that change with a key are measured anew. */
export function useScrollEdges(contentKey?: string) {
  const [el, setEl] = useState<HTMLDivElement | null>(null);
  const [edges, setEdges] = useState({
    left: false,
    right: false,
    bottom: false,
  });
  useEffect(() => {
    if (!el) return;
    const measure = () => {
      const left = el.scrollLeft > 1;
      const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 1;
      const bottom = el.scrollTop + el.clientHeight < el.scrollHeight - 1;
      setEdges((current) =>
        current.left === left &&
        current.right === right &&
        current.bottom === bottom
          ? current
          : { left, right, bottom },
      );
    };
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const observer =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(measure);
    observer?.observe(el);
    for (const child of el.children) observer?.observe(child);
    return () => {
      el.removeEventListener("scroll", measure);
      observer?.disconnect();
    };
  }, [el, contentKey]);
  // Radix reattaches this ref on every render, and setting state for the same node each time loops while a run loads.
  const attached = useRef<HTMLDivElement | null>(null);
  const ref = useCallback((node: HTMLDivElement | null) => {
    if (!node || node === attached.current) return;
    attached.current = node;
    setEl(node);
  }, []);
  return { ref, edges };
}

export function scrollFadeClass(edges: { left: boolean; right: boolean }) {
  return edges.left && edges.right
    ? FADE_BOTH
    : edges.left
      ? FADE_LEFT
      : edges.right
        ? FADE_RIGHT
        : null;
}
