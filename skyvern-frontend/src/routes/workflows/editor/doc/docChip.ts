const docChipShape =
  "inline-flex min-w-0 max-w-full items-center gap-[5px] whitespace-nowrap rounded-md border py-0.5 pl-[7px] pr-[9px] text-[13px] outline-none focus-visible:ring-2 focus-visible:ring-ring";

export const docChipClass = `${docChipShape} border-border bg-slate-elevation1`;

export const docAddChipClass = `${docChipClass} border-dashed text-muted-foreground hover:bg-muted disabled:opacity-60 disabled:hover:bg-slate-elevation1`;

// Something already set on a new agent's starting rows; the border stays, transparent, so it sizes like the others.
export const docActiveChipClass = `${docChipShape} border-transparent bg-slate-elevation3 text-foreground hover:bg-slate-elevation4 data-[state=open]:bg-slate-elevation4`;
