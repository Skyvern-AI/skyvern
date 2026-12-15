// scrollIntoView also scrolls the page when it overflows the window, which shifts the whole studio and its canvas.
export function scrollToCenterInPane(element: Element | null | undefined) {
  let pane = element?.parentElement ?? null;
  while (
    pane &&
    !(
      pane.scrollHeight > pane.clientHeight &&
      /auto|scroll/.test(getComputedStyle(pane).overflowY)
    )
  ) {
    pane = pane.parentElement;
  }
  if (!element || !pane) return;
  const row = element.getBoundingClientRect();
  const box = pane.getBoundingClientRect();
  pane.scrollTop += row.top - box.top - (pane.clientHeight - row.height) / 2;
}
