/** Edge-to-edge horizontal scrolling for phone rows. */
const PHONE_SCROLL_ROW =
  "max-md:-mx-4 max-md:w-[calc(100%+2rem)] max-md:flex-nowrap max-md:overflow-x-auto max-md:px-4 max-md:[scrollbar-width:none] max-md:[&::-webkit-scrollbar]:hidden max-md:[&>*]:shrink-0";
const PHONE_FILTER_ROW =
  PHONE_SCROLL_ROW + " max-md:[&>button]:h-10 max-md:[&>button]:rounded-full";

/** Add to a Switch: its tap area grows to 44 px on a phone; the drawn switch stays the same. */
const PHONE_SWITCH_HIT_AREA =
  "max-md:relative max-md:after:absolute max-md:after:-inset-x-1.5 max-md:after:-inset-y-3.5";

function phoneStatusLabel(status: string): string {
  const text = status.replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export {
  PHONE_SCROLL_ROW,
  PHONE_FILTER_ROW,
  PHONE_SWITCH_HIT_AREA,
  phoneStatusLabel,
};
