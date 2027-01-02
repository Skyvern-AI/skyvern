# Screenshot-led Debugging

## Capture points

- before the failing action
- immediately after the failing action
- after wait/validation conditions

## What to inspect

- visibility of target controls
- modal overlays blocking interaction
- error banners or toast messages
- unexpected route changes

## Fast loop

1. Capture screenshot.
2. Adjust one variable (prompt, wait, selector).
3. Rerun and compare screenshot delta.

## Compare a region after an action

Save a baseline, perform the action, then capture the same region again.

```bash
skyvern browser screenshot --selector '#cart' --output before.png
skyvern browser click --selector '#add-to-cart'
skyvern browser screenshot --selector '#cart' --baseline before.png --diff-output changes.png --json
```

Use distinct file paths and keep both images the same size. The CLI compares each
RGBA pixel locally. Read `data.changed`, `data.changed_pixels`, and `data.diff_percentage`
to see how much changed. `data.diff_bbox` gives the bounds in image pixels as
`[left, top, right, bottom]`, excluding the right and bottom edges, or `null` for a match.
The optional `--diff-output` mask shows changes in white on black.
Check the cart contents to confirm the action succeeded. Animations can also change pixels.
