import { useCallback, useState } from "react";

const ROWS_AT_A_TIME = 200;
const CELLS_AT_A_TIME = 20_000;

/** How many rows of a long list are drawn. The next ones follow when its end scrolls into view. */
export function useDrawnRows(width = 1) {
  const atATime = Math.max(
    1,
    Math.min(ROWS_AT_A_TIME, Math.floor(CELLS_AT_A_TIME / width)),
  );
  const [batches, setBatches] = useState(1);
  const drawMore = useCallback(() => setBatches((drawn) => drawn + 1), []);
  return { limit: batches * atATime, drawMore };
}
