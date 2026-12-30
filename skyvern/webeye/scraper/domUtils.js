// we only use chromium browser for now
let browserNameForWorkarounds = "chromium";

let _jsConsoleLog = console?.log ?? function () {}; // prevent no console.log error
let _jsConsoleError = console?.error ?? _jsConsoleLog;
let _jsConsoleWarn = console?.warn ?? _jsConsoleLog;

class SafeCounter {
  constructor() {
    this.value = 0;
    this.lock = Promise.resolve();
  }

  async add() {
    await this.lock;
    this.lock = new Promise((resolve) => {
      this.value += 1;
      resolve();
    });
    return this.value;
  }

  async get() {
    await this.lock;
    return this.value;
  }
}

// Commands for manipulating rects.
// Want to debug this? Run chromium, go to sources, and create a new snippet with the code in domUtils.js
class Rect {
  // Create a rect given the top left and bottom right corners.
  static create(x1, y1, x2, y2) {
    return {
      bottom: y2,
      top: y1,
      left: x1,
      right: x2,
      width: x2 - x1,
      height: y2 - y1,
    };
  }

  static copy(rect) {
    return {
      bottom: rect.bottom,
      top: rect.top,
      left: rect.left,
      right: rect.right,
      width: rect.width,
      height: rect.height,
    };
  }

  // Translate a rect by x horizontally and y vertically.
  static translate(rect, x, y) {
    if (x == null) x = 0;
    if (y == null) y = 0;
    return {
      bottom: rect.bottom + y,
      top: rect.top + y,
      left: rect.left + x,
      right: rect.right + x,
      width: rect.width,
      height: rect.height,
    };
  }

  // Determine whether two rects overlap.
  static intersects(rect1, rect2) {
    return (
      rect1.right > rect2.left &&
      rect1.left < rect2.right &&
      rect1.bottom > rect2.top &&
      rect1.top < rect2.bottom
    );
  }

  static equals(rect1, rect2) {
    for (const property of [
      "top",
      "bottom",
      "left",
      "right",
      "width",
      "height",
    ]) {
      if (rect1[property] !== rect2[property]) return false;
    }
    return true;
  }
}

class DomUtils {
  static elementListCache = [];
  static visibleClientRectCache = new WeakMap();
  //
  // Bounds the rect by the current viewport dimensions. If the rect is offscreen or has a height or
  // width < 3 then null is returned instead of a rect.
  //
  static cropRectToVisible(rect) {
    const boundedRect = Rect.create(
      Math.max(rect.left, 0),
      Math.max(rect.top, 0),
      rect.right,
      rect.bottom,
    );
    if (
      boundedRect.top >= window.innerHeight - 4 ||
      boundedRect.left >= window.innerWidth - 4
    ) {
      return null;
    } else {
      return boundedRect;
    }
  }

  // add cache to optimize performance
  static getVisibleClientRect(element, testChildren = false) {
    // check cache
    const cacheKey = `${testChildren}`;
    if (DomUtils.visibleClientRectCache.has(element)) {
      const elementCache = DomUtils.visibleClientRectCache.get(element);
      if (elementCache.has(cacheKey)) {
        _jsConsoleLog("hit cache to get the rect of element");
        return elementCache.get(cacheKey);
      }
    }

    // Note: this call will be expensive if we modify the DOM in between calls.
    let clientRect;
    const clientRects = (() => {
      const result = [];
      for (clientRect of element.getClientRects()) {
        result.push(Rect.copy(clientRect));
      }
      return result;
    })();

    // Inline elements with font-size: 0px; will declare a height of zero, even if a child with
    // non-zero font-size contains text.
    let isInlineZeroHeight = function () {
      const elementComputedStyle = getElementComputedStyle(element, null);
      const isInlineZeroFontSize =
        0 ===
          elementComputedStyle?.getPropertyValue("display").indexOf("inline") &&
        elementComputedStyle?.getPropertyValue("font-size") === "0px";
      // Override the function to return this value for the rest of this context.
      isInlineZeroHeight = () => isInlineZeroFontSize;
      return isInlineZeroFontSize;
    };

    let result = null;

    for (clientRect of clientRects) {
      // If the link has zero dimensions, it may be wrapping visible but floated elements. Check for
      // this.
      let computedStyle;
      if ((clientRect.width === 0 || clientRect.height === 0) && testChildren) {
        for (const child of Array.from(element.children)) {
          computedStyle = getElementComputedStyle(child, null);
          if (!computedStyle) {
            continue;
          }
          // Ignore child elements which are not floated and not absolutely positioned for parent
          // elements with zero width/height, as long as the case described at isInlineZeroHeight
          // does not apply.
          // NOTE(mrmr1993): This ignores floated/absolutely positioned descendants nested within
          // inline children.
          const position = computedStyle.getPropertyValue("position");
          if (
            computedStyle.getPropertyValue("float") === "none" &&
            !["absolute", "fixed"].includes(position) &&
            !(
              clientRect.height === 0 &&
              isInlineZeroHeight() &&
              0 === computedStyle.getPropertyValue("display").indexOf("inline")
            )
          ) {
            continue;
          }
          const childClientRect = this.getVisibleClientRect(child, true);
          if (
            childClientRect === null ||
            childClientRect.width < 3 ||
            childClientRect.height < 3
          )
            continue;
          result = childClientRect;
          break;
        }
        if (result) break;
      } else {
        clientRect = this.cropRectToVisible(clientRect);

        if (
          clientRect === null ||
          clientRect.width < 3 ||
          clientRect.height < 3
        )
          continue;

        // eliminate invisible elements (see test_harnesses/visibility_test.html)
        computedStyle = getElementComputedStyle(element, null);
        if (!computedStyle) {
          continue;
        }
        if (computedStyle.getPropertyValue("visibility") !== "visible")
          continue;

        result = clientRect;
        break;
      }
    }

    // cache result
    if (!DomUtils.visibleClientRectCache.has(element)) {
      DomUtils.visibleClientRectCache.set(element, new Map());
    }
    DomUtils.visibleClientRectCache.get(element).set(cacheKey, result);

    return result;
  }

  // clear cache
  static clearVisibleClientRectCache() {
    DomUtils.visibleClientRectCache = new WeakMap();
  }

  static getViewportTopLeft() {
    const box = document.documentElement;
    const style = getComputedStyle(box);
    const rect = box.getBoundingClientRect();
    if (
      style &&
      style.position === "static" &&
      !/content|paint|strict/.test(style.contain || "")
    ) {
      // The margin is included in the client rect, so we need to subtract it back out.
      const marginTop = parseInt(style.marginTop);
      const marginLeft = parseInt(style.marginLeft);
      return {
        top: -rect.top + marginTop,
        left: -rect.left + marginLeft,
      };
    } else {
      const { clientTop, clientLeft } = box;
      return {
        top: -rect.top - clientTop,
        left: -rect.left - clientLeft,
      };
    }
  }
}

class QuadTreeNode {
  constructor(bounds, maxElements = 10, maxDepth = 4) {
    this.bounds = bounds; // {x, y, width, height}
    this.maxElements = maxElements;
    this.maxDepth = maxDepth;
    this.elements = [];
    this.children = null;
    this.depth = 0;
  }

  insert(element) {
    if (!this.contains(element.rect)) {
      return false;
    }

    if (this.children === null && this.elements.length < this.maxElements) {
      this.elements.push(element);
      return true;
    }

    if (this.children === null) {
      this.subdivide();
    }

    for (const child of this.children) {
      if (child.insert(element)) {
        return true;
      }
    }

    this.elements.push(element);
    return true;
  }

  subdivide() {
    const x = this.bounds.x;
    const y = this.bounds.y;
    const w = this.bounds.width / 2;
    const h = this.bounds.height / 2;

    this.children = [
      new QuadTreeNode(
        { x, y, width: w, height: h },
        this.maxElements,
        this.maxDepth,
      ),
      new QuadTreeNode(
        { x: x + w, y, width: w, height: h },
        this.maxElements,
        this.maxDepth,
      ),
      new QuadTreeNode(
        { x, y: y + h, width: w, height: h },
        this.maxElements,
        this.maxDepth,
      ),
      new QuadTreeNode(
        { x: x + w, y: y + h, width: w, height: h },
        this.maxElements,
        this.maxDepth,
      ),
    ];

    for (const child of this.children) {
      child.depth = this.depth + 1;
    }
  }

  contains(rect) {
    return (
      rect.left >= this.bounds.x &&
      rect.right <= this.bounds.x + this.bounds.width &&
      rect.top >= this.bounds.y &&
      rect.bottom <= this.bounds.y + this.bounds.height
    );
  }

  query(rect) {
    const result = [];
    this.queryRecursive(rect, result);
    return result;
  }

  queryRecursive(rect, result) {
    if (!this.intersects(rect)) {
      return;
    }

    result.push(...this.elements);

    if (this.children) {
      for (const child of this.children) {
        child.queryRecursive(rect, result);
      }
    }
  }

  intersects(rect) {
    return (
      rect.left < this.bounds.x + this.bounds.width &&
      rect.right > this.bounds.x &&
      rect.top < this.bounds.y + this.bounds.height &&
      rect.bottom > this.bounds.y
    );
  }
}

// from playwright
function getElementComputedStyle(element, pseudo) {
  return element.ownerDocument && element.ownerDocument.defaultView
    ? element.ownerDocument.defaultView.getComputedStyle(element, pseudo)
    : undefined;
}

// from playwright: https://github.com/microsoft/playwright/blob/1b65f26f0287c0352e76673bc5f85bc36c934b55/packages/playwright-core/src/server/injected/domUtils.ts#L76-L98
function isElementStyleVisibilityVisible(element, style) {
  style = style ?? getElementComputedStyle(element);
  if (!style) return true;
  // Element.checkVisibility checks for content-visibility and also looks at
  // styles up the flat tree including user-agent ShadowRoots, such as the
  // details element for example.
  // All the browser implement it, but WebKit has a bug which prevents us from using it:
  // https://bugs.webkit.org/show_bug.cgi?id=264733
  // @ts-ignore
  if (
    Element.prototype.checkVisibility &&
    browserNameForWorkarounds !== "webkit"
  ) {
    if (!element.checkVisibility()) return false;
  } else {
    // Manual workaround for WebKit that does not have checkVisibility.
    const detailsOrSummary = element.closest("details,summary");
    if (
      detailsOrSummary !== element &&
      detailsOrSummary?.nodeName === "DETAILS" &&
      !detailsOrSummary.open
    )
      return false;
  }
  if (style.visibility !== "visible") return false;

  // TODO: support style.clipPath and style.clipRule?
  // if element is clipped with rect(0px, 0px, 0px, 0px), it means it's invisible on the page
  // FIXME: need a better algorithm to calculate the visible rect area, using (right-left)*(bottom-top) from rect(top, right, bottom, left)
  if (
    style.clip === "rect(0px, 0px, 0px, 0px)" ||
    style.clip === "rect(1px, 1px, 1px, 1px)"
  ) {
    return false;
  }

  return true;
}

function hasASPClientControl() {
  return typeof ASPxClientControl !== "undefined";
}

// Check if element is only visible on hover (e.g., hover-only buttons)
function isHoverOnlyElement(element) {
  // Check for common hover-only patterns in class names
  const className = element.className?.toString() ?? "";
  const parentClassName = element.parentElement?.className?.toString() ?? "";

  // Common hover-only class patterns
  if (
    className.includes("hover-") ||
    className.includes("-hover") ||
    parentClassName.includes("hover-") ||
    parentClassName.includes("-hover")
  ) {
    return true;
  }

  // Check if parent has hover-related attributes or classes that might reveal this element
  let parent = element.parentElement;
  let depth = 0;
  // Cap recursion to avoid walking the entire tree and bloating prompts
  const maxDepth = 5;
  while (parent && parent !== document.body && depth < maxDepth) {
    const parentClass = parent.className?.toString() ?? "";
    if (
      parentClass.includes("hover") ||
      parentClass.includes("card") ||
      parentClass.includes("item")
    ) {
      // This element might be revealed on parent hover
      return true;
    }
    parent = parent.parentElement;
    depth += 1;
  }

  return false;
}

// Walks ancestors looking for one whose own scrollLeft is non-zero AND that
// is itself a horizontal scroll container (overflow-x: auto or scroll). Used
// by isElementVisible to keep cells of horizontally scrolled data grids in
// the element tree even when the current scroll position has pushed them
// outside the viewport horizontally.
function hasHorizontallyScrolledAncestor(element) {
  let parent = element.parentElement;
  while (parent) {
    if (parent.scrollLeft && parent.scrollLeft !== 0) {
      const parentStyle = getElementComputedStyle(parent);
      if (parentStyle) {
        const overflowX = parentStyle.overflowX;
        if (overflowX === "auto" || overflowX === "scroll") {
          return true;
        }
      }
    }
    parent = parent.parentElement;
  }
  return false;
}

// from playwright: https://github.com/microsoft/playwright/blob/1b65f26f0287c0352e76673bc5f85bc36c934b55/packages/playwright-core/src/server/injected/domUtils.ts#L100-L119
// NOTE: According this logic, some elements with aria-hidden won't be considered as invisible. And the result shows they are indeed interactable.
function isElementVisible(element, seen) {
  // Break the option/checkbox→parent ↔ display:contents→child recursion cycle
  // that would otherwise overflow the call stack.
  if (seen && seen.has(element)) {
    return false;
  }
  const tagLower = element.tagName.toLowerCase();

  // Web Component libraries often hide native form inputs inside shadow DOM
  // with CSS while rendering a styled overlay.
  if (
    element.getRootNode() instanceof ShadowRoot &&
    (tagLower === "input" ||
      tagLower === "textarea" ||
      tagLower === "select") &&
    !element.disabled
  ) {
    if (tagLower !== "input" || element.type !== "hidden") {
      // Skip force-visible when the dropdown host/trigger is closed.
      const host = element.getRootNode().host;
      const hostClosed = host && host.getAttribute("aria-expanded") === "false";
      if (!hostClosed) {
        // Only suppress combobox/filter inputs whose sibling trigger is closed —
        // regular text inputs next to an unrelated closed element stay visible.
        const isFilter = element.getAttribute("role") === "combobox";
        const prevSibling = element.previousElementSibling;
        const siblingClosed =
          isFilter &&
          prevSibling &&
          prevSibling.getAttribute("aria-expanded") === "false";
        if (!siblingClosed) {
          return true;
        }
      }
    }
  }

  // TODO: This is a hack to not check visibility for option elements
  // because they are not visible by default. We check their parent instead for visibility.
  if (
    tagLower === "option" ||
    (tagLower === "input" &&
      (element.type === "radio" || element.type === "checkbox"))
  ) {
    if (!element.parentElement) {
      return false;
    }
    const pathSeen = seen ? new Set(seen) : new Set();
    pathSeen.add(element);
    return isElementVisible(element.parentElement, pathSeen);
  }

  const className = element.className ? element.className.toString() : "";
  if (
    className.includes("select2-offscreen") ||
    className.includes("select2-hidden") ||
    className.includes("ui-select-offscreen")
  ) {
    return false;
  }

  const style = getElementComputedStyle(element);
  if (!style) return true;
  if (style.display === "contents") {
    // display:contents is not rendered itself, but its child nodes are.
    const pathSeen = seen ? new Set(seen) : new Set();
    pathSeen.add(element);
    // pathSeen is shared across siblings; safe because each recursion copies it.
    for (let child = element.firstChild; child; child = child.nextSibling) {
      if (
        child.nodeType === 1 /* Node.ELEMENT_NODE */ &&
        isElementVisible(child, pathSeen)
      )
        return true;
      if (child.nodeType === 3 /* Node.TEXT_NODE */ && isVisibleTextNode(child))
        return true;
    }
    return false;
  }
  if (!isElementStyleVisibilityVisible(element, style)) return false;
  const rect = element.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) {
    // Check if this element might be visible on hover before marking as invisible
    if (isHoverOnlyElement(element)) {
      return true;
    }
    // Icon buttons using ::before/::after pseudo-content may have zero rect
    // when positioned outside their parent. Only bypass if cursor:pointer is own, not inherited.
    if (
      style.cursor === "pointer" &&
      hasBeforeOrAfterPseudoContent(element) &&
      (!element.parentElement ||
        getElementComputedStyle(element.parentElement)?.cursor !== "pointer")
    ) {
      return true;
    }
    return false;
  }

  // if the center point of the element is not in the page, we tag it as an non-interactable element
  // FIXME: sometimes there could be an overflow element blocking the default scrolling, making Y coordinate be wrong. So we currently only check for X
  const center_x = (rect.left + rect.width) / 2 + window.scrollX;
  if (center_x < 0) {
    // The element's center lies left of the viewport. If it sits inside a
    // horizontally scrolled container, it is still part of the page — just
    // outside the current scroll window. Keeping it in the element tree
    // lets the LLM see columns that the user could reveal by scrolling. We
    // still drop elements without a scrolled ancestor (e.g. accessibility
    // skip links positioned at left: -9999px).
    if (hasHorizontallyScrolledAncestor(element)) {
      return true;
    }
    return false;
  }
  // const center_y = (rect.top + rect.height) / 2 + window.scrollY;
  // if (center_x < 0 || center_y < 0) {
  //   return false;
  // }

  return true;
}

// from playwright: https://github.com/microsoft/playwright/blob/1b65f26f0287c0352e76673bc5f85bc36c934b55/packages/playwright-core/src/server/injected/domUtils.ts#L121-L127
function isVisibleTextNode(node) {
  // https://stackoverflow.com/questions/1461059/is-there-an-equivalent-to-getboundingclientrect-for-text-nodes
  const range = node.ownerDocument.createRange();
  range.selectNode(node);
  const rect = range.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) {
    return false;
  }

  // if the center point of the element is not in the page, we tag it as an non-interactable element
  // FIXME: sometimes there could be an overflow element blocking the default scrolling, making Y coordinate be wrong. So we currently only check for X
  const center_x = (rect.left + rect.width) / 2 + window.scrollX;
  if (center_x < 0) {
    return false;
  }
  // const center_y = (rect.top + rect.height) / 2 + window.scrollY;
  // if (center_x < 0 || center_y < 0) {
  //   return false;
  // }
  return true;
}

// from playwright: https://github.com/microsoft/playwright/blob/d685763c491e06be38d05675ef529f5c230388bb/packages/playwright-core/src/server/injected/domUtils.ts#L37-L44
function parentElementOrShadowHost(element) {
  if (element.parentElement) return element.parentElement;
  if (!element.parentNode) return;
  if (
    element.parentNode.nodeType === 11 /* Node.DOCUMENT_FRAGMENT_NODE */ &&
    element.parentNode.host
  )
    return element.parentNode.host;
}

// from playwright: https://github.com/microsoft/playwright/blob/d685763c491e06be38d05675ef529f5c230388bb/packages/playwright-core/src/server/injected/domUtils.ts#L46-L52
function enclosingShadowRootOrDocument(element) {
  let node = element;
  while (node.parentNode) node = node.parentNode;
  if (
    node.nodeType === 11 /* Node.DOCUMENT_FRAGMENT_NODE */ ||
    node.nodeType === 9 /* Node.DOCUMENT_NODE */
  )
    return node;
}

// from playwright: https://github.com/microsoft/playwright/blob/d685763c491e06be38d05675ef529f5c230388bb/packages/playwright-core/src/server/injected/injectedScript.ts#L799-L859
function expectHitTarget(hitPoint, targetElement) {
  const roots = [];

  // Get all component roots leading to the target element.
  // Go from the bottom to the top to make it work with closed shadow roots.
  let parentElement = targetElement;
  while (parentElement) {
    const root = enclosingShadowRootOrDocument(parentElement);
    if (!root) break;
    roots.push(root);
    if (root.nodeType === 9 /* Node.DOCUMENT_NODE */) break;
    parentElement = root.host;
  }

  // Hit target in each component root should point to the next component root.
  // Hit target in the last component root should point to the target or its descendant.
  let hitElement;
  for (let index = roots.length - 1; index >= 0; index--) {
    const root = roots[index];
    // All browsers have different behavior around elementFromPoint and elementsFromPoint.
    // https://github.com/w3c/csswg-drafts/issues/556
    // http://crbug.com/1188919
    const elements = root.elementsFromPoint(hitPoint.x, hitPoint.y);
    const singleElement = root.elementFromPoint(hitPoint.x, hitPoint.y);
    if (
      singleElement &&
      elements[0] &&
      parentElementOrShadowHost(singleElement) === elements[0]
    ) {
      const style = getElementComputedStyle(singleElement);
      if (style?.display === "contents") {
        // Workaround a case where elementsFromPoint misses the inner-most element with display:contents.
        // https://bugs.chromium.org/p/chromium/issues/detail?id=1342092
        elements.unshift(singleElement);
      }
    }
    if (
      elements[0] &&
      elements[0].shadowRoot === root &&
      elements[1] === singleElement
    ) {
      // Workaround webkit but where first two elements are swapped:
      // <host>
      //   #shadow root
      //     <target>
      // elementsFromPoint produces [<host>, <target>], while it should be [<target>, <host>]
      // In this case, just ignore <host>.
      elements.shift();
    }
    const innerElement = elements[0];
    if (!innerElement) break;
    hitElement = innerElement;
    if (index && innerElement !== roots[index - 1].host) break;
  }

  // Check whether hit target is the target or its descendant.
  const hitParents = [];
  while (hitElement && hitElement !== targetElement) {
    hitParents.push(hitElement);
    hitElement = parentElementOrShadowHost(hitElement);
  }
  if (hitElement === targetElement) return null;

  return hitParents[0] || document.documentElement;
}

function getChildElements(element) {
  if (element.childElementCount !== 0) {
    return Array.from(element.children);
  } else {
    return [];
  }
}

function isParent(parent, child) {
  return parent.contains(child);
}

function isSibling(el1, el2) {
  return el1.parentElement === el2.parentElement;
}

function getBlockElementUniqueID(element) {
  const rect = element.getBoundingClientRect();

  const hitElement = expectHitTarget(
    {
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2,
    },
    element,
  );

  if (!hitElement) {
    return ["", false];
  }

  return [hitElement.getAttribute("unique_id") ?? "", true];
}

function isHidden(element) {
  const style = getElementComputedStyle(element);
  if (style?.display === "none") {
    return true;
  }
  if (element.hidden) {
    if (
      style?.cursor === "pointer" &&
      element.tagName.toLowerCase() === "input" &&
      (element.type === "submit" || element.type === "button")
    ) {
      // there are cases where the input is a "submit" button and the cursor is a pointer but the element has the hidden attr.
      // such an element is not really hidden
      return false;
    }
    return true;
  }
  return false;
}

function isHiddenOrDisabled(element) {
  return isHidden(element) || element.disabled;
}

// Report an open ARIA popup trigger so one scrolling screenshot can skip scrolling while it is
// open. Combobox / menu / listbox / dialog / grid / tree popups (portal-rendered date/list
// pickers) usually render in a portal that dismisses on scroll, which the post-action
// and next-scrape screenshots would otherwise trigger before the agent can act on the popup.
const ARIA_POPUP_HASPOPUP_VALUES = new Set([
  "true",
  "listbox",
  "menu",
  "dialog",
  "grid",
  "tree",
]);

function isAriaPopupElementVisible(element) {
  if (isHidden(element)) return false;
  const style = getElementComputedStyle(element);
  if (style) {
    if (style.visibility === "hidden" || style.visibility === "collapse") {
      return false;
    }
    const opacity = parseFloat(style.opacity);
    if (!Number.isNaN(opacity) && opacity === 0) return false;
    if (style.contentVisibility === "hidden") return false;
  }
  // Native flat-tree check: Element.checkVisibility (Chromium) rejects an element hidden by an
  // ancestor's display / content-visibility, or a UA shadow root (e.g. a closed <details>), up the
  // flat tree — which the light-DOM parentElement walk below cannot see. WebKit (checkVisibility
  // bug) and unit mocks fall through to the manual walk.
  if (!isElementStyleVisibilityVisible(element, style)) return false;
  // WebKit-safe, mockable fallback: display / opacity / content-visibility do not propagate to a
  // descendant's own computed style, so walk the FULL ancestor chain to reject a hidden portal (a
  // hidden ancestor can sit at any depth — no arbitrary cap). A visited Set (identity) guards a
  // malformed/cyclic parentElement chain: each ancestor is inspected at most once, so traversal
  // terminates in O(distinct ancestors) even on a pathological DOM.
  let ancestor = element.parentElement;
  const seenAncestors = new Set();
  while (ancestor && !seenAncestors.has(ancestor)) {
    seenAncestors.add(ancestor);
    if (ancestor.hidden) return false;
    const ancestorStyle = getElementComputedStyle(ancestor);
    if (ancestorStyle) {
      if (ancestorStyle.display === "none") return false;
      if (
        ancestorStyle.visibility === "hidden" ||
        ancestorStyle.visibility === "collapse"
      ) {
        return false;
      }
      const ancestorOpacity = parseFloat(ancestorStyle.opacity);
      if (!Number.isNaN(ancestorOpacity) && ancestorOpacity === 0) return false;
      if (ancestorStyle.contentVisibility === "hidden") return false;
    }
    ancestor = ancestor.parentElement;
  }
  return true;
}

// aria-controls / aria-owns are whitespace-separated IDREF lists; resolve them against the
// light DOM only (IDREF resolution does not cross shadow boundaries). Returns the resolved
// targets plus hadIdref: whether the trigger named at least one non-empty IDREF. A trigger that
// named an IDREF but resolved nothing is a popup unmounted on close (dangling), which the caller
// must distinguish from a trigger with no aria-controls at all (a portal wired without one).
function resolveAriaPopupTargets(trigger) {
  const targets = [];
  let hadIdref = false;
  for (const attr of ["aria-controls", "aria-owns"]) {
    const raw = trigger.getAttribute(attr);
    if (!raw) continue;
    for (const id of raw.split(/\s+/)) {
      if (!id) continue;
      hadIdref = true;
      const target = document.getElementById(id);
      if (target) targets.push(target);
    }
  }
  return { targets, hadIdref };
}

// A box paints an area only if its border box has positive width/height AND intersects the viewport
// (shared by the trigger gate and the target rendered-area gate below). checkVisibility() and style
// visibility pass for zero-area / transform:scale(0) / clipped elements, so geometry must be checked
// separately or a target that renders nothing would false-positive as an open popup.
function hasPositiveViewportArea(element) {
  const rect = element.getBoundingClientRect();
  return (
    rect.width > 0 &&
    rect.height > 0 &&
    rect.bottom > 0 &&
    rect.right > 0 &&
    rect.top < window.innerHeight &&
    rect.left < window.innerWidth
  );
}

const CLIPPING_OVERFLOW_VALUES = new Set(["hidden", "clip", "scroll", "auto"]);

function clipsOverflow(style) {
  if (!style) return false;
  return (
    CLIPPING_OVERFLOW_VALUES.has(style.overflow) ||
    CLIPPING_OVERFLOW_VALUES.has(style.overflowX) ||
    CLIPPING_OVERFLOW_VALUES.has(style.overflowY)
  );
}

// A descendant is clipped to nothing if a clipping-overflow ancestor between it and `boundary`
// (inclusive) has zero on-screen area, so a zero-size scroll/hidden container swallows it. Identity
// Set guards a malformed/cyclic chain; the walk stops at `boundary` (the resolved target).
function isClippedByZeroAreaAncestor(descendant, boundary) {
  let ancestor = descendant.parentElement;
  const seen = new Set();
  while (ancestor && !seen.has(ancestor)) {
    seen.add(ancestor);
    if (
      clipsOverflow(getElementComputedStyle(ancestor)) &&
      !hasPositiveViewportArea(ancestor)
    ) {
      return true;
    }
    if (ancestor === boundary) break;
    ancestor = ancestor.parentElement;
  }
  return false;
}

// A resolved aria-controls target counts as an open popup only if it actually paints an area: its
// own border box paints, or — when the target is a zero-area container that does NOT clip its
// overflow (an overflow:visible portal mount point) — a genuinely rendered, visible descendant
// escapes it. A zero-area target that clips its overflow (or has no rendered descendant) paints
// nothing, so a stale aria-expanded=true trigger pointing at it is treated as closed. The subtree
// walk needs no depth/count cap: a DOM subtree is finite and an identity Set visits each node once.
function ariaPopupTargetHasRenderedArea(target) {
  if (hasPositiveViewportArea(target)) return true;
  if (clipsOverflow(getElementComputedStyle(target))) return false;
  const stack = Array.from(target.children || []);
  const seen = new Set();
  while (stack.length) {
    const descendant = stack.pop();
    if (!descendant || seen.has(descendant)) continue;
    seen.add(descendant);
    if (
      isAriaPopupElementVisible(descendant) &&
      hasPositiveViewportArea(descendant) &&
      !isClippedByZeroAreaAncestor(descendant, target)
    ) {
      return true;
    }
    for (const child of descendant.children || []) stack.push(child);
  }
  return false;
}

// Returns structural (non-PII) details of the first open ARIA popup trigger, or null. On a trigger
// with no aria-controls/aria-owns at all, none-resolving => open (a sibling portal not wired via
// aria-controls). On a trigger that named an IDREF: any resolved target visible+painting => open,
// otherwise closed — a present-but-dangling IDREF is a popup unmounted on close, not an open one.
// Scans the light DOM only, so triggers inside shadow roots are not detected. role / aria-haspopup
// are page-controlled: only the matched allowlisted token is returned so arbitrary attacker-authored
// attribute text never reaches telemetry.
function getOpenAriaPopupTrigger() {
  const candidates = document.querySelectorAll('[aria-expanded="true"]');
  for (const trigger of candidates) {
    const role = (trigger.getAttribute("role") || "").toLowerCase();
    const hasPopup = (
      trigger.getAttribute("aria-haspopup") || ""
    ).toLowerCase();
    const roleMatched = role === "combobox";
    const hasPopupMatched = ARIA_POPUP_HASPOPUP_VALUES.has(hasPopup);
    if (!roleMatched && !hasPopupMatched) {
      continue;
    }
    if (!isAriaPopupElementVisible(trigger)) continue;
    if (!hasPositiveViewportArea(trigger)) continue;

    const { targets, hadIdref } = resolveAriaPopupTargets(trigger);
    // No aria-controls/aria-owns at all => portal fallback (open). A named IDREF that resolves
    // nothing => dangling => closed (falls through to targets.some over an empty list). A resolved
    // target counts only if it is visible AND paints an area, so a stale trigger pointing at a
    // zero-area/clipped target is treated as closed.
    const open =
      !hadIdref ||
      targets.some(
        (target) =>
          isAriaPopupElementVisible(target) &&
          ariaPopupTargetHasRenderedArea(target),
      );
    if (!open) continue;

    return {
      role: roleMatched ? "combobox" : null,
      hasPopup: hasPopupMatched ? hasPopup : null,
      tag: trigger.tagName ? trigger.tagName.toLowerCase() : null,
      controlsResolved: targets.length,
    };
  }
  return null;
}

function isScriptOrStyle(element) {
  const tagName = element.tagName.toLowerCase();
  return tagName === "script" || tagName === "style";
}

function isReadonlyElement(element) {
  if (element.readOnly) {
    return true;
  }

  if (element.hasAttribute("readonly")) {
    return true;
  }

  if (element.hasAttribute("aria-readonly")) {
    // only aria-readonly="false" should be considered as "not readonly"
    return (
      element.getAttribute("aria-readonly").toLowerCase().trim() !== "false"
    );
  }

  return false;
}

function isDropdownRelatedElement(element) {
  const tagName = element.tagName?.toLowerCase();
  if (tagName === "select") {
    return true;
  }

  const role = element.getAttribute("role")?.toLowerCase();
  if (role === "option" || role === "listbox") {
    return true;
  }

  return false;
}

function hasAngularClickBinding(element) {
  return (
    element.hasAttribute("ng-click") || element.hasAttribute("data-ng-click")
  );
}

function hasWidgetRole(element) {
  const role = element.getAttribute("role");
  if (!role) {
    return false;
  }
  // https://developer.mozilla.org/en-US/docs/Web/Accessibility/ARIA/Roles#2._widget_roles
  // Not all roles make sense for the time being so we only check for the ones that do
  if (role.toLowerCase().trim() === "textbox") {
    return !isReadonlyElement(element);
  }

  const widgetRoles = [
    "button",
    "link",
    "checkbox",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "radio",
    "tab",
    "combobox",
    "searchbox",
    "slider",
    "spinbutton",
    "switch",
    "gridcell",
    "option",
  ];
  return widgetRoles.includes(role.toLowerCase().trim());
}

function isTableRelatedElement(element) {
  const tagName = element.tagName.toLowerCase();
  return [
    "table",
    "caption",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "colgroup",
    "col",
  ].includes(tagName);
}

function isDOMNodeRepresentDiv(element) {
  if (element?.tagName?.toLowerCase() !== "div") {
    return false;
  }
  const style = getElementComputedStyle(element);
  const children = getChildElements(element);
  // flex usually means there are multiple elements in the div as a line or a column
  // if the children elements are not just one, we should keep it in the HTML tree to represent a tree structure
  if (style?.display === "flex" && children.length > 1) {
    return true;
  }
  return false;
}

function isHoverPointerElement(element, hoverStylesMap) {
  const tagName = element.tagName.toLowerCase();
  // SVG className is an SVGAnimatedString; read .baseVal so class matching works
  // for SVG targets (its toString() is "[object SVGAnimatedString]", not the classes).
  const rawClassName = element.className;
  const elementClassName =
    typeof rawClassName === "string"
      ? rawClassName
      : (rawClassName?.baseVal ?? "");
  const elementCursor = getElementComputedStyle(element)?.cursor;
  if (elementCursor === "pointer") {
    return true;
  }

  // Check if element has hover styles that change cursor to pointer
  // This is to handle the case where an element's cursor is "auto", but resolves to "pointer" on hover
  if (elementCursor === "auto" || elementCursor === "default") {
    // TODO: we need a better algorithm to match the selector with better performance
    for (const [selector, styles] of hoverStylesMap) {
      let shouldMatch = false;
      for (const className of element.classList) {
        if (selector.includes(className)) {
          shouldMatch = true;
          break;
        }
      }
      if (shouldMatch || selector.includes(tagName)) {
        if (element.matches(selector) && styles.cursor === "pointer") {
          return true;
        }
      }
    }
  }

  // FIXME: hardcode to fix the bug about hover style now
  if (elementClassName.includes("hover:cursor-pointer")) {
    return true;
  }

  return false;
}

function isInteractableInput(element, hoverStylesMap) {
  const tagName = element.tagName.toLowerCase();
  if (tagName !== "input") {
    // let other checks decide
    return false;
  }
  // Browsers default to "text" when the type is not set or is invalid
  // Here's the list of valid types: https://developer.mozilla.org/en-US/docs/Web/HTML/Element/input#input_types
  // Examples of unrecognized types that we've seen and caused issues because we didn't mark them interactable:
  // "city", "state", "zip", "country"
  // That's the reason I (Kerem) removed the valid input types check
  var type = element.getAttribute("type")?.toLowerCase().trim() ?? "text";
  return isHoverPointerElement(element, hoverStylesMap) || type !== "hidden";
}

function isDatepickerNavigationElement(element) {
  if (element.tagName.toLowerCase() !== "th") {
    return false;
  }

  const classNames = (element.className?.toString().toLowerCase() ?? "")
    .split(/\s+/)
    .filter(Boolean);
  const ariaDisabled =
    element.getAttribute?.("aria-disabled")?.toLowerCase() === "true";
  if (element.disabled || ariaDisabled || classNames.includes("disabled")) {
    return false;
  }

  let current = element.parentElement;
  let hasDatepickerAncestor = false;
  const maxDatepickerAncestorDepth = 25;
  for (let depth = 0; current && depth < maxDatepickerAncestorDepth; depth++) {
    const ancestorClassNames = (
      current.className?.toString().toLowerCase() ?? ""
    )
      .split(/\s+/)
      .filter(Boolean);
    if (
      ancestorClassNames.some(
        (name) =>
          name === "datepicker" ||
          name.startsWith("datepicker-") ||
          name === "bootstrap-datepicker",
      )
    ) {
      hasDatepickerAncestor = true;
      break;
    }
    current = current.parentElement;
  }
  if (!hasDatepickerAncestor) {
    return false;
  }

  if (
    classNames.some((name) =>
      ["prev", "next", "datepicker-switch"].includes(name),
    )
  ) {
    return true;
  }

  const text = (element.textContent || "").trim();
  return ["«", "»", "‹", "›"].includes(text);
}

function isDataTablesSelectCheckboxCell(element) {
  // jQuery DataTables' Select extension renders each row's selection control as a
  // <td class="select-checkbox"> whose click is delegated on the ancestor table, so
  // the cell carries no directly-bound handler for the other checks to detect.
  if (element.tagName.toLowerCase() !== "td") {
    return false;
  }
  const classNames = (element.className?.toString().toLowerCase() ?? "")
    .split(/\s+/)
    .filter(Boolean);
  return classNames.includes("select-checkbox");
}

function isKendoDropdownValueTrigger(element) {
  // Kendo UI renders a DropDownList's selected value as
  // <span class="k-input-value-text"> and delegates open/close on the widget
  // wrapper. When the wrapper exposes no combobox role, button toggle, or pointer
  // cursor, none of the other checks surface any node of the widget, so the value
  // span is the only aim-able trigger for opening the menu. A well-formed picker's
  // value span is already interactable via its role/cursor, so this only recovers
  // the wrongly-hidden case.
  if (element.tagName.toLowerCase() !== "span") {
    return false;
  }
  const classNames = (element.className?.toString().toLowerCase() ?? "")
    .split(/\s+/)
    .filter(Boolean);
  if (!classNames.includes("k-input-value-text")) {
    // An unset picker emits no value-text child and renders its placeholder straight
    // into <span class="k-input-inner">, leaving that span the only aim-able trigger.
    // The .k-picker scope keeps this off a ComboBox, whose wrapper carries k-input and
    // whose inner is an <input>; a surviving value-text child is the trigger instead, so
    // the inner stands down rather than nesting a second one.
    if (!classNames.includes("k-input-inner")) {
      return false;
    }
    if (!element.closest?.(".k-picker")) {
      return false;
    }
    if (element.querySelector?.(".k-input-value-text")) {
      return false;
    }
  }
  // Fail closed on a disabled or readonly widget: a readonly picker never binds its open
  // handler either, so surfacing one would hand the planner an unclickable target.
  if (element.closest?.('[aria-disabled="true"], .k-disabled')) {
    return false;
  }
  const picker = element.closest?.(".k-picker");
  const pickerClassNames = (picker?.className?.toString().toLowerCase() ?? "")
    .split(/\s+/)
    .filter(Boolean);
  // Kendo stamps aria-readonly="false" on editable pickers, so check the exact value.
  if (
    picker?.getAttribute?.("aria-readonly") === "true" ||
    pickerClassNames.includes("k-readonly")
  ) {
    return false;
  }
  return true;
}

function isValidCSSSelector(selector) {
  try {
    document.querySelector(selector);
    return true;
  } catch (e) {
    return false;
  }
}

function isInteractable(element, hoverStylesMap) {
  if (!isElementVisible(element)) {
    return false;
  }

  if (isHidden(element)) {
    return false;
  }

  if (isScriptOrStyle(element)) {
    return false;
  }

  if (hasWidgetRole(element)) {
    return true;
  }

  // element with pointer-events: none should not be considered as interactable
  // but for elements which are disabled, we should not use this logic to test the interactable
  // https://developer.mozilla.org/en-US/docs/Web/CSS/pointer-events#none
  const elementPointerEvent = getElementComputedStyle(element)?.pointerEvents;
  if (elementPointerEvent === "none" && !element.disabled) {
    // Some CTAs stay hidden until the parent is hovered
    // When we can infer that the element is revealed on hover, keep it interactable so the agent
    // has a chance to hover the parent before clicking.
    if (!isHoverOnlyElement(element)) {
      return false;
    }
  }

  if (isInteractableInput(element, hoverStylesMap)) {
    return true;
  }

  const tagName = element.tagName.toLowerCase();
  if (isDatepickerNavigationElement(element)) {
    return true;
  }

  if (isDataTablesSelectCheckboxCell(element)) {
    return true;
  }

  if (isKendoDropdownValueTrigger(element)) {
    return true;
  }

  if (tagName === "html") {
    return false;
  }

  if (tagName === "iframe") {
    return false;
  }

  if (tagName === "frameset") {
    return false;
  }

  if (tagName === "frame") {
    return false;
  }

  if (tagName === "a" && element.href) {
    return true;
  }

  // Check if the option's parent (select) is hidden or disabled
  if (tagName === "option" && isHiddenOrDisabled(element.parentElement)) {
    return false;
  }

  if (
    tagName === "button" ||
    tagName === "select" ||
    tagName === "option" ||
    tagName === "textarea"
  ) {
    return true;
  }

  if (tagName === "label" && element.control && !element.control.disabled) {
    return true;
  }

  if (
    element.hasAttribute("onclick") ||
    element.isContentEditable ||
    element.hasAttribute("jsaction")
  ) {
    return true;
  }

  const className = element.className?.toString() ?? "";

  if (tagName === "div" || tagName === "span") {
    if (hasAngularClickBinding(element)) {
      return true;
    }
    if (className.includes("blinking-cursor")) {
      return true;
    }
    // https://www.oxygenxml.com/dita/1.3/specs/langRef/technicalContent/svg-container.html
    // svg-container is usually used for clickable elements that wrap SVGs
    if (className.includes("svg-container")) {
      return true;
    }
  }

  // support listbox and options underneath it
  // div element should be checked here before the css pointer
  if (
    (tagName === "ul" || tagName === "div") &&
    element.hasAttribute("role") &&
    element.getAttribute("role").toLowerCase() === "listbox"
  ) {
    return true;
  }
  if (
    (tagName === "li" || tagName === "div") &&
    element.hasAttribute("role") &&
    element.getAttribute("role").toLowerCase() === "option"
  ) {
    return true;
  }

  if (
    tagName === "li" &&
    (className.includes("ui-menu-item") ||
      className.includes("dropdown-item") ||
      className === "option" ||
      className.includes("rddlItem"))
  ) {
    return true;
  }

  // google map address auto complete
  // https://developers.google.com/maps/documentation/javascript/place-autocomplete#style-autocomplete
  // demo: https://developers.google.com/maps/documentation/javascript/examples/places-autocomplete-addressform
  if (
    tagName === "div" &&
    className.includes("pac-item") &&
    element.closest('div[class*="pac-container"]')
  ) {
    return true;
  }

  if (
    tagName === "div" &&
    element.hasAttribute("aria-disabled") &&
    element.getAttribute("aria-disabled").toLowerCase() === "false"
  ) {
    return true;
  }

  if (tagName === "span" && element.closest('div[id*="dropdown-container"]')) {
    return true;
  }

  // FIXME: maybe we need to enable the pointer check for all elements?
  if (
    tagName === "div" ||
    tagName === "img" ||
    tagName === "span" ||
    tagName === "a" ||
    tagName === "i" ||
    tagName === "li" ||
    tagName === "p" ||
    tagName === "td" ||
    tagName === "svg" ||
    tagName === "strong" ||
    tagName === "h1" ||
    tagName === "h2" ||
    tagName === "h3" ||
    tagName === "h4" ||
    // sometime it's a customized element like <my-login-button>, we should check pointer style
    tagName.includes("button") ||
    tagName.includes("select") ||
    tagName.includes("option") ||
    tagName.includes("textarea")
  ) {
    if (isHoverPointerElement(element, hoverStylesMap)) {
      return true;
    }
  }

  if (hasASPClientControl() && tagName === "tr") {
    return true;
  }

  if (tagName === "div" && element.hasAttribute("data-selectable")) {
    return true;
  }

  try {
    if (window.jQuery && window.jQuery._data) {
      const events = window.jQuery._data(element, "events");
      if (events && "click" in events) {
        return true;
      }
    }
  } catch (e) {
    _jsConsoleError("Error getting jQuery click events:", e);
  }

  try {
    if (hasAngularClickEvent(element)) {
      return true;
    }
  } catch (e) {
    _jsConsoleError("Error checking angular click event:", e);
  }

  // consider <div tabindex="0"> as interactable
  if (
    tagName.toLowerCase() === "div" &&
    element.hasAttribute("tabindex") &&
    element.getAttribute("tabindex").toLowerCase() === "0"
  ) {
    return true;
  }

  return false;
}

function isScrollable(element) {
  const scrollHeight = element.scrollHeight || 0;
  const clientHeight = element.clientHeight || 0;
  const scrollWidth = element.scrollWidth || 0;
  const clientWidth = element.clientWidth || 0;

  const hasScrollableContent =
    scrollHeight > clientHeight || scrollWidth > clientWidth;
  const hasScrollableOverflow = isScrollableOverflow(element);
  return hasScrollableContent && hasScrollableOverflow;
}

function isScrollableOverflow(element) {
  const style = getElementComputedStyle(element);
  if (!style) {
    return false;
  }
  return (
    style.overflow === "auto" ||
    style.overflow === "scroll" ||
    style.overflowX === "auto" ||
    style.overflowX === "scroll" ||
    style.overflowY === "auto" ||
    style.overflowY === "scroll"
  );
}

function isDatePickerSelector(element) {
  const tagName = element.tagName.toLowerCase();
  if (
    tagName === "button" &&
    element.getAttribute("data-testid")?.includes("date")
  ) {
    return true;
  }
  return false;
}

const isComboboxDropdown = (element) => {
  if (element.tagName.toLowerCase() !== "input") {
    return false;
  }
  const role = element.getAttribute("role")
    ? element.getAttribute("role").toLowerCase()
    : "";
  const haspopup = element.getAttribute("aria-haspopup")
    ? element.getAttribute("aria-haspopup").toLowerCase()
    : "";
  const readonly =
    element.getAttribute("readonly") &&
    element.getAttribute("readonly").toLowerCase() !== "false";
  const controls = element.hasAttribute("aria-controls");
  return role && haspopup && controls && readonly;
};

const isDivComboboxDropdown = (element) => {
  const tagName = element.tagName.toLowerCase();
  if (tagName !== "div") {
    return false;
  }
  const role = element.getAttribute("role")
    ? element.getAttribute("role").toLowerCase()
    : "";
  const haspopup = element.getAttribute("aria-haspopup")
    ? element.getAttribute("aria-haspopup").toLowerCase()
    : "";
  const controls = element.hasAttribute("aria-controls");
  return role === "combobox" && controls && haspopup;
};

const isDropdownButton = (element) => {
  const tagName = element.tagName.toLowerCase();
  const type = element.getAttribute("type")
    ? element.getAttribute("type").toLowerCase()
    : "";
  const haspopup = element.getAttribute("aria-haspopup")
    ? element.getAttribute("aria-haspopup").toLowerCase()
    : "";
  const hasExpanded = element.hasAttribute("aria-expanded");
  return (
    tagName === "button" &&
    type === "button" &&
    (hasExpanded || haspopup === "listbox")
  );
};

const isSelect2Dropdown = (element) => {
  const tagName = element.tagName.toLowerCase();
  const className = element.className?.toString() ?? "";
  const role = element.getAttribute("role")
    ? element.getAttribute("role").toLowerCase()
    : "";

  if (tagName === "a") {
    return className.includes("select2-choice");
  }

  if (tagName === "span") {
    return className.includes("select2-selection") && role === "combobox";
  }

  return false;
};

const isSelect2MultiChoice = (element) => {
  return (
    element.tagName.toLowerCase() === "input" &&
    (element.className?.toString() ?? "").includes("select2-input")
  );
};

const isReactSelectDropdown = (element) => {
  return (
    element.tagName.toLowerCase() === "input" &&
    (element.className?.toString() ?? "").includes("select__input") &&
    element.getAttribute("role") === "combobox"
  );
};

function isReadonlyInputDropdown(element) {
  const className = element.className?.toString() ?? "";
  return (
    element.tagName.toLowerCase() === "input" &&
    className.includes("custom-select") &&
    isReadonlyElement(element)
  );
}

function hasNgAttribute(element) {
  if (!element.attributes[Symbol.iterator]) {
    return false;
  }

  for (let attr of element.attributes) {
    if (attr.name.startsWith("ng-")) {
      return true;
    }
  }
  return false;
}

// TODO: it's a hack, should continue to optimize it
function hasAngularClickEvent(element) {
  const ctx = element.__ngContext__;
  const tView = ctx && ctx[1];
  if (!tView || !Array.isArray(tView.data)) {
    return false;
  }

  const tagName = element.tagName.toLowerCase();
  if (!tagName) {
    _jsConsoleLog("Element has no tag name: ", element);
    return false;
  }

  for (const tNode of tView.data) {
    if (!tNode || typeof tNode !== "object") continue;
    if (tNode.type !== 0 && tNode.type !== 2) continue; // 0: Element, 2: Container
    if (tNode.value && tagName !== tNode.value.toLowerCase()) continue;
    if (!Array.isArray(tNode.attrs)) continue;
    if (tNode.attrs.includes("click")) {
      return true;
    }
  }

  return false;
}

function isAngularMaterial(element) {
  if (!element.attributes[Symbol.iterator]) {
    return false;
  }

  for (let attr of element.attributes) {
    if (attr.name.startsWith("mat")) {
      return true;
    }
  }
  return false;
}

const isAngularDropdown = (element) => {
  if (!hasNgAttribute(element)) {
    return false;
  }

  if (element.type?.toLowerCase() === "search") {
    return false;
  }

  const tagName = element.tagName.toLowerCase();
  if (tagName === "input" || tagName === "span") {
    const ariaLabel = element.hasAttribute("aria-label")
      ? element.getAttribute("aria-label").toLowerCase()
      : "";
    return ariaLabel.includes("select") || ariaLabel.includes("choose");
  }

  return false;
};

const isAngularMaterialDatePicker = (element) => {
  if (!isAngularMaterial(element)) {
    return false;
  }

  const tagName = element.tagName.toLowerCase();
  if (tagName !== "input") return false;

  return (
    (element.closest("mat-datepicker") ||
      element.closest("mat-formio-date")) !== null
  );
};

function getPseudoContent(element, pseudo) {
  const pseudoStyle = getElementComputedStyle(element, pseudo);
  if (!pseudoStyle) {
    return null;
  }
  const content = pseudoStyle
    .getPropertyValue("content")
    .replace(/"/g, "")
    .trim();

  if (content === "none" || !content) {
    return null;
  }

  return content;
}

function hasBeforeOrAfterPseudoContent(element) {
  return (
    getPseudoContent(element, "::before") != null ||
    getPseudoContent(element, "::after") != null
  );
}

const checkParentClass = (className) => {
  const targetParentClasses = ["field", "entry"];
  for (let i = 0; i < targetParentClasses.length; i++) {
    if (className.includes(targetParentClasses[i])) {
      return true;
    }
  }
  return false;
};

function removeMultipleSpaces(str) {
  // Optimization: check for empty values early
  if (!str || str.length === 0) {
    return str;
  }

  // Optimization: check if contains multiple spaces to avoid unnecessary regex replacement
  if (
    str.indexOf("  ") === -1 &&
    str.indexOf("\t") === -1 &&
    str.indexOf("\n") === -1
  ) {
    return str;
  }

  return str.replace(/\s+/g, " ");
}

function cleanupText(text) {
  // Optimization: check for empty values early to avoid unnecessary processing
  if (!text || text.length === 0) {
    return "";
  }

  // Optimization: use more efficient string replacement
  let cleanedText = text;

  // Remove specific SVG error message
  if (cleanedText.includes("SVGs not supported by this browser.")) {
    cleanedText = cleanedText.replace(
      "SVGs not supported by this browser.",
      "",
    );
  }

  // Optimization: combine space processing and trim operations
  return removeMultipleSpaces(cleanedText).trim();
}

const checkStringIncludeRequire = (str) => {
  return (
    str.toLowerCase().includes("*") ||
    str.toLowerCase().includes("✱") ||
    str.toLowerCase().includes("require")
  );
};

const checkRequiredFromStyle = (element) => {
  const afterCustomStyle = getElementComputedStyle(element, "::after");
  if (afterCustomStyle) {
    const afterCustom = afterCustomStyle
      .getPropertyValue("content")
      .replace(/"/g, "");
    if (checkStringIncludeRequire(afterCustom)) {
      return true;
    }
  }

  if (!element.className || typeof element.className !== "string") {
    return false;
  }

  return element.className.toLowerCase().includes("require");
};

function checkDisabledFromStyle(element) {
  const className = (element.className?.toString() ?? "").toLowerCase();
  if (className.includes("react-datepicker__day--disabled")) {
    return true;
  }
  return false;
}

function getVisibleText(element) {
  let visibleText = [];

  function collectVisibleText(node) {
    if (
      node.nodeType === Node.TEXT_NODE &&
      isElementVisible(node.parentElement)
    ) {
      const trimmedText = node.data.trim();
      if (trimmedText.length > 0) {
        visibleText.push(trimmedText);
      }
    } else if (node.nodeType === Node.ELEMENT_NODE && isElementVisible(node)) {
      for (let child of node.childNodes) {
        collectVisibleText(child);
      }
    }
  }

  collectVisibleText(element);
  return visibleText.join(" ");
}

// only get text from element itself
function getElementText(element) {
  if (element.nodeType === Node.TEXT_NODE) {
    return element.data.trim();
  }

  // Web components can render values as bare text nodes directly in an open
  // shadow root; the Element walker only recurses shadow Element children, so
  // fold those text nodes here. Direct children only — no <slot>, since
  // slotted content lives in light DOM.
  const sources = element.shadowRoot
    ? [element.childNodes, element.shadowRoot.childNodes]
    : [element.childNodes];

  const visibleText = [];
  for (const childNodes of sources) {
    for (let i = 0; i < childNodes.length; i++) {
      const node = childNodes[i];
      if (node.nodeType === Node.TEXT_NODE) {
        const nodeText = node.data.trim();
        if (nodeText.length > 0) {
          visibleText.push(nodeText);
        }
      }
    }
  }

  return visibleText.length > 0 ? visibleText.join(";") : "";
}

function getSelectOptions(element, maxOptions = Infinity) {
  const options = element.options;
  const count = Math.min(options.length, maxOptions);
  const selectOptions = [];

  for (let i = 0; i < count; i++) {
    const option = options[i];
    selectOptions.push({
      optionIndex: option.index,
      text: removeMultipleSpaces(option.textContent),
      value: removeMultipleSpaces(option.value),
    });
  }

  const selectedOption = element.querySelector("option:checked");
  if (!selectedOption) {
    return [selectOptions, ""];
  }

  return [selectOptions, removeMultipleSpaces(selectedOption.textContent)];
}

function getDOMElementBySkyvenElement(elementObj) {
  // if element has shadowHost set, we need to find the shadowHost element first then find the element
  if (elementObj.shadowHost) {
    let shadowHostEle = document.querySelector(
      `[unique_id="${elementObj.shadowHost}"]`,
    );
    if (!shadowHostEle) {
      _jsConsoleLog(
        "Could not find shadowHost element with unique_id: ",
        elementObj.shadowHost,
      );
      return null;
    }
    return shadowHostEle.shadowRoot.querySelector(
      `[unique_id="${elementObj.id}"]`,
    );
  }

  return document.querySelector(`[unique_id="${elementObj.id}"]`);
}

if (window.elementIdCounter === undefined) {
  window.elementIdCounter = new SafeCounter();
}

const UNIQUE_ID_CHARACTERS =
  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
const UNIQUE_ID_COUNTER_LENGTH = 3;

// The frame index in base 62 that starts every id this window mints, or null while it has no frame index.
// Every window's counter starts at 1, so one character modulo 62 would give frame 62 the main frame's ids.
function uniqueIdFramePrefix() {
  const base = UNIQUE_ID_CHARACTERS.length;
  let frameIndex = window.GlobalSkyvernFrameIndex;
  if (frameIndex === undefined || frameIndex < 0) return null;
  let prefix = UNIQUE_ID_CHARACTERS[frameIndex % base];
  frameIndex = Math.floor(frameIndex / base);
  // The page can overwrite the global: Infinity would never floor to 0, so the loop stops past safe integers.
  while (Number.isSafeInteger(frameIndex) && frameIndex > 0) {
    prefix = UNIQUE_ID_CHARACTERS[frameIndex % base] + prefix;
    frameIndex = Math.floor(frameIndex / base);
  }
  return prefix;
}

// generate a unique id for the element: the frame prefix, then the last 3 characters from the counter
async function uniqueId() {
  const characters = UNIQUE_ID_CHARACTERS;
  const base = characters.length;

  const extraCharacters = "~!@#$%^&*()-_+=";
  const extraBase = extraCharacters.length;

  let result = uniqueIdFramePrefix();
  if (result === null) {
    const randomIndex = Math.floor(Math.random() * extraBase);
    result = extraCharacters[randomIndex];
  }

  const countPart =
    (await window.elementIdCounter.add()) % (base * base * base);
  const c2 = Math.floor(countPart / (base * base));
  result += characters[c2];
  const c3 = Math.floor(countPart / base) % base;
  result += characters[c3];
  const c4 = countPart % base;
  result += characters[c4];

  return result;
}

// The shape of an id a frame below index 238,328 minted. Other values are left alone: the page's own, and the
// symbol-led ids a window mints while it has no frame index.
const MINTED_UNIQUE_ID = /^[A-Za-z0-9]{4,6}$/;

// A child document can hold copies of nodes another frame already tagged, so a minted id is kept only when
// this window minted it; a node the page moves between frames is given a new id once.
async function ownUniqueId(element) {
  const existing = element.getAttribute("unique_id");
  const prefix = uniqueIdFramePrefix();
  if (
    existing &&
    (prefix === null ||
      !MINTED_UNIQUE_ID.test(existing) ||
      existing.slice(0, -UNIQUE_ID_COUNTER_LENGTH) === prefix)
  ) {
    return existing;
  }
  const fresh = await uniqueId();
  element.setAttribute("unique_id", fresh);
  return fresh;
}

const ENRICHED_ELEMENT_TEXT_LIMIT = 120;

function truncateEnrichedText(value) {
  const text = (value || "").replace(/\s+/g, " ").trim();
  if (!text) {
    return "";
  }
  return text.length > ENRICHED_ELEMENT_TEXT_LIMIT
    ? text.slice(0, ENRICHED_ELEMENT_TEXT_LIMIT) + "..."
    : text;
}

function textFromElementIds(ids) {
  if (!ids) {
    return "";
  }
  return ids
    .split(/\s+/)
    .map((id) => {
      const ref = document.getElementById(id);
      return ref ? ref.innerText || ref.textContent || "" : "";
    })
    .join(" ");
}

function resolveErrorText(element) {
  const errMsgId = element.getAttribute("aria-errormessage");
  if (errMsgId) {
    const text = truncateEnrichedText(textFromElementIds(errMsgId));
    if (text) {
      return text;
    }
  }
  const describedBy = element.getAttribute("aria-describedby");
  if (describedBy) {
    return truncateEnrichedText(textFromElementIds(describedBy));
  }
  return "";
}

function enrichValidationState(attrs, element, elementTagNameLower) {
  if (window.GlobalEnableEnrichedElementTree !== true) {
    return;
  }

  if (attrs["aria-invalid"] !== undefined) {
    const ariaInvalid = attrs["aria-invalid"];
    if (
      ariaInvalid === false ||
      (typeof ariaInvalid === "string" && ariaInvalid.toLowerCase() === "false")
    ) {
      delete attrs["aria-invalid"];
    } else if (
      ariaInvalid === true ||
      (typeof ariaInvalid === "string" &&
        ["true", "grammar", "spelling"].includes(ariaInvalid.toLowerCase()))
    ) {
      attrs["aria-invalid"] = true;
      attrs["invalid"] = true;
    }
  }

  if (element.validity && element.validity.valid === false) {
    attrs["invalid"] = true;
    if (element.type !== "password" && !isOtpInputValueSecret(element)) {
      const validationMessage = truncateEnrichedText(element.validationMessage);
      if (validationMessage) {
        attrs["validationMessage"] = validationMessage;
      }
    }
  }

  const errorText = resolveErrorText(element);
  if (errorText) {
    attrs["errorText"] = errorText;
  }
}

// Destination-fact capture state (SKY-12875): OFF by default, switched on per build by
// buildTreeFromBody only when the browser action policy is observing. Incremental builds,
// single-element parses and tree-from-element never enable it.
var __captureDestinationFacts = false;
var __destinationFactBudget = 0;
// Whether a build already owns the capture flag and the budget. Guards against a nested,
// page-triggered buildTreeFromBody replenishing an active build's bound; see that function.
var __destinationBuildActive = false;

// Serialized overhead of one attached fact ({"kind":...,"url":null,"method":"get"} plus its
// element-id key). Charging only url.length let 15,000 url-less facts through for 615,000 bytes:
// an opaque fact is cheap, not free, and the budget bounds the PAYLOAD, not one field of it.
const DESTINATION_FACT_OVERHEAD = 56;

// Deduct a cost from the per-build budget, or refuse and zero it. Zeroing on exhaustion is what
// makes buildElementObject's guard skip every later element in the build outright.
//
// The injection wrapper exports every top-level declaration onto globalThis, so a hostile page
// can call this directly while a build is awaiting. The cost is therefore validated, not trusted:
// a negative cost ADDS budget (spend(-Infinity) sets it to Infinity and erases both the
// resolution and the payload bound), and NaN poisons every later comparison into passing, since
// `x < NaN` is false. Only a finite, non-negative charge may proceed; anything else zeroes the
// budget, which is the fail-closed direction — a build captures fewer facts, never more.
function spendDestinationBudget(cost) {
  if (!(Number.isFinite(cost) && cost >= 0)) {
    __destinationFactBudget = 0;
    return false;
  }
  if (__destinationFactBudget < cost) {
    __destinationFactBudget = 0;
    return false;
  }
  __destinationFactBudget -= cost;
  return true;
}

// Charge one fact against the per-build budget, or return null to attach nothing.
function chargeDestinationBudget(facts) {
  if (!facts) return null;
  const cost =
    DESTINATION_FACT_OVERHEAD +
    (typeof facts.url === "string" ? facts.url.length : 0);
  return spendDestinationBudget(cost) ? facts : null;
}

function normalizeFormMethod(raw) {
  if (typeof raw !== "string") return "get";
  const method = raw.toLowerCase();
  return method === "post" || method === "dialog" ? method : "get";
}

// Destination facts for the browser action firewall (SKY-12875): where would interacting with
// this element send data? They are captured in the MAIN WORLD and are TAMPERABLE: hostile page
// code can forge or suppress them, so they can be FALSE TELEMETRY. They may DENY or NARROW a
// decision, but must never establish ALLOWED or authorization. Python strips them from element
// dicts at the SkyvernFrame boundary. Malformed, clobbered, or throwing input fails closed:
// null means "no destination structure"; url:null means unresolved; both are INCOMPLETE.
function buildDestinationFacts(element, tagNameLower) {
  try {
    const doc = element.ownerDocument;
    // Length caps bound the RESOLVED value, not just the raw attribute: 4096 compact raw chars
    // resolve to ~9x that once percent-encoded, and the fact is duplicated into every owned
    // control — an O(controls x resolved-length) amplification. Over-cap degrades to opaque.
    const bounded = (value) =>
      typeof value === "string" && value !== "" && value.length <= 4096
        ? value
        : null;
    // The BASE is capped for cost, not just the result: resolving a short relative href against a
    // page-controlled 1MB <base> builds a 1MB string per element before any cap can reject it.
    const baseURI =
      doc && typeof doc.baseURI === "string" ? bounded(doc.baseURI) : null;
    const resolve = (raw) => {
      if (bounded(raw) === null) return null;
      // Charge the resolution's INPUT before allocating its output. Charging only the surviving
      // fact leaves the REJECTED resolutions free, and those are the expensive ones: 4096 compact
      // raw chars build a 36,889-char href, get rejected by the per-URL cap, then charge 56 as an
      // opaque fact — buying 329MiB of resolution for 512KiB of budget. Input length is known
      // before allocation, so charging it makes a build's total resolution work O(budget) rather
      // than O(elements). Refusing yields url:null, and the attach site then drops the fact.
      if (
        !spendDestinationBudget(
          raw.length + (baseURI === null ? 0 : baseURI.length),
        )
      ) {
        return null;
      }
      try {
        return bounded(
          baseURI ? new URL(raw, baseURI).href : new URL(raw).href,
        );
      } catch (e) {
        return null;
      }
    };
    if (tagNameLower === "a" || tagNameLower === "area") {
      const rawHref = element.getAttribute("href");
      if (rawHref === null) return null;
      if (element.getAttribute("ping")) {
        // ping= sends POST beacons to further destinations on activation; one URL cannot
        // represent where the click sends data, so the anchor is opaque, not partially safe.
        return { kind: "anchor", url: null };
      }
      return { kind: "anchor", url: resolve(rawHref) };
    }
    // element.form is the EFFECTIVE owner per spec: a form= attribute override wins, an invalid
    // form= id means no owner (not the ancestor), and a hidden ancestor form still owns.
    const form = element.form;
    if (!form || typeof form.getAttribute !== "function") {
      // Covers no owner AND a clobbered form: HTMLFormElement's named getter is
      // [LegacyOverrideBuiltIns], so <input name=getAttribute> shadows the method itself.
      return null;
    }
    const controlType = (element.getAttribute("type") || "").toLowerCase();
    if (controlType === "button" || controlType === "reset") {
      // A non-submitting click control stages no data and never submits: its activation is
      // arbitrary script, and an ancestor form must not lend it a known destination. The same
      // control outside a form is opaque; inside one it must classify the same way.
      return null;
    }
    const documentUrl = () =>
      doc && typeof doc.URL === "string" ? bounded(doc.URL) : null;
    // "Empty" means empty AFTER the URL parser's leading/trailing strip, which is the C0-control
    // and space set — NOT String.trim(), which also eats U+00A0 and would over-strip. A
    // whitespace-only action submits to the DOCUMENT URL; resolving it instead resolves against
    // <base>, which real Chromium contradicted across origins.
    const isBlankUrl = (value) =>
      value.replace(/^[\u0000-\u0020]+|[\u0000-\u0020]+$/g, "") === "";
    // The EFFECTIVE action is settled BEFORE anything is resolved, so only the destination the
    // browser will actually use costs a resolution. Resolving the owner's action and then
    // discarding it for a submitter's override charged the work budget twice for every submitter:
    // a near-cap shared action plus many short overrides exhausted the budget in ~124 controls
    // and dropped later facts whose effective URLs were small.
    let rawTarget = form.getAttribute("action");
    let method = normalizeFormMethod(form.getAttribute("method"));
    // Enumerated-attribute normalization: an INVALID button type defaults to "submit" (only
    // "button" and "reset" opt out, and both returned opaque above), while an invalid input type
    // defaults to "text". Treating a garbage-typed button as non-submit would record the owner
    // form's action while the browser submits to the button's hostile formaction — a fail-open.
    const isSubmitter =
      tagNameLower === "button" ||
      (tagNameLower === "input" &&
        (controlType === "submit" || controlType === "image"));
    if (isSubmitter) {
      // A PRESENT-but-blank override still overrides (F6/L1): Chromium submits formaction="" AND
      // formaction="   " to the DOCUMENT URL and normalizes formmethod="" to GET. Treating blank
      // as absent recorded the owner form's action+method while the browser went elsewhere — the
      // invalid-button-type fail-open's sibling.
      const formAction = element.getAttribute("formaction");
      if (formAction !== null) {
        rawTarget = formAction;
      }
      const formMethod = element.getAttribute("formmethod");
      if (formMethod !== null) {
        method = normalizeFormMethod(formMethod);
      }
    }
    // Per spec a missing or blank action submits to the document's own URL.
    const url =
      rawTarget === null || isBlankUrl(rawTarget)
        ? documentUrl()
        : resolve(rawTarget);
    return { kind: "form", url: url, method: method };
  } catch (e) {
    return null;
  }
}

// BEGIN OTP INPUT PRIVACY
// Also embedded in native observation and HTML fragment readers by utils/page.py.
function isOtpDigitBox(element) {
  if (!element.tagName || element.tagName.toLowerCase() !== "input")
    return false;
  const type = (element.getAttribute("type") || "text").toLowerCase();
  if (!["text", "number", "tel", "password"].includes(type)) return false;
  const rawMaxlength = element.getAttribute("maxlength");
  const maxlength =
    rawMaxlength === null || rawMaxlength.trim() === ""
      ? null
      : Number(rawMaxlength);
  if (
    rawMaxlength !== null &&
    rawMaxlength.trim() !== "" &&
    !/^[+-]?[0-9]+$/.test(rawMaxlength.trim())
  )
    return false;
  if (maxlength === 1) return true;
  if (maxlength !== null) return false;
  const pattern = element.getAttribute("pattern") || "";
  const inputmode = (element.getAttribute("inputmode") || "").toLowerCase();
  return (
    ["numeric", "decimal"].includes(inputmode) ||
    pattern.toLowerCase().includes("digit") ||
    pattern.includes("\\d") ||
    pattern.includes("[0-9]") ||
    /^[0-9]+$/.test(pattern)
  );
}

// How many characters of a code the input takes: 1 for a digit box, its maxlength if a part of a code was typed into
// an input of that size, else 0.
function otpBoxSize(element) {
  if (isOtpDigitBox(element)) return 1;
  if (element.tagName?.toLowerCase() !== "input") return 0;
  const sizes = element.ownerDocument.documentElement.getAttribute(
    "data-skyvern-otp-parts",
  );
  const size = String(Number(element.getAttribute("maxlength")));
  return (sizes || "").split(" ").includes(size) ? Number(size) : 0;
}

function otpComposedParent(element) {
  return element.parentElement ?? element.getRootNode().host ?? null;
}

let otpContainerCounts = new WeakMap();

function otpContainerHasBoxes(container, minimum) {
  const pending = [[container, false]];
  while (pending.length) {
    const [node, visited] = pending.pop();
    if (otpContainerCounts.has(node)) continue;
    const children = [...(node.children || [])];
    if (node.shadowRoot) children.push(node.shadowRoot);
    if (!visited) {
      pending.push([node, true]);
      for (const child of children) pending.push([child, false]);
    } else {
      const count = children.reduce(
        (total, child) => total + otpContainerCounts.get(child),
        otpBoxSize(node),
      );
      otpContainerCounts.set(node, count);
    }
  }
  return otpContainerCounts.get(container) - otpBoxSize(container) >= minimum;
}

function isOtpInputValueSecret(element) {
  if (!element.tagName || element.tagName.toLowerCase() !== "input")
    return false;
  if (element.hasAttribute("data-skyvern-otp-box")) return true;
  const minimum = Number(
    element.ownerDocument.documentElement.getAttribute(
      "data-skyvern-otp-filled",
    ),
  );
  if (!Number.isInteger(minimum) || minimum < 2 || !otpBoxSize(element))
    return false;
  for (
    let container = otpComposedParent(element);
    container;
    container = otpComposedParent(container)
  ) {
    const tag = container.tagName.toLowerCase();
    // A document-wide aggregate is not an owning widget.
    if (tag === "html" || tag === "body") return false;
    if (otpContainerHasBoxes(container, minimum)) return true;
    if (tag === "form") return false;
  }
  return false;
}

function stampOtpInputBoxes() {
  const root = document.documentElement;
  if (!root?.hasAttribute("data-skyvern-otp-filled")) return;
  const pending = [root];
  while (pending.length) {
    const node = pending.pop();
    if (
      isOtpInputValueSecret(node) &&
      !node.hasAttribute("data-skyvern-otp-box")
    )
      node.setAttribute("data-skyvern-otp-box", "1");
    for (const child of node.children || []) pending.push(child);
    if (node.shadowRoot) pending.push(node.shadowRoot);
  }
}

function otpSafeInputAttribute(element, name, value) {
  if (value === null || value === undefined) return value;
  const lower = name.toLowerCase();
  if (
    [
      "value",
      "aria-valuenow",
      "aria-valuetext",
      "data-value",
      "defaultvalue",
    ].includes(lower) ||
    (lower === "placeholder" &&
      (value === element.value ||
        value === element.getAttribute("value") ||
        /^[0-9]+$/.test(String(value))))
  ) {
    return "*".repeat(String(value).length);
  }
  return value;
}

function otpMaskHtmlCopy(element, clone) {
  const sources =
    element.nodeType === 11
      ? [...element.querySelectorAll("*")]
      : [element, ...element.querySelectorAll("*")];
  const copies =
    element.nodeType === 11
      ? [...clone.querySelectorAll("*")]
      : [clone, ...clone.querySelectorAll("*")];
  const sourceInputs = sources.filter(
    (node) => node.tagName?.toLowerCase() === "input",
  );
  const copyInputs = copies.filter(
    (node) => node.tagName?.toLowerCase() === "input",
  );
  const aligned =
    sourceInputs.length === copyInputs.length &&
    sources.length === copies.length &&
    sources.every((node, index) => node.tagName === copies[index].tagName);
  copyInputs.forEach((input, index) => {
    const source = aligned ? sourceInputs[index] : input;
    if (aligned && !isOtpInputValueSecret(source)) return;
    for (const attr of [...input.attributes])
      input.setAttribute(
        attr.name,
        otpSafeInputAttribute(source, attr.name, attr.value),
      );
  });
  return aligned;
}

function otpSafeHtml(element, inner = false) {
  // Inert imports avoid running custom-element constructors while copying the page.
  const inert = element.ownerDocument.implementation.createHTMLDocument("");
  const clone =
    element.nodeType === 11
      ? inert.createElement("div")
      : inert.importNode(element, true);
  if (element.nodeType === 11) {
    for (const child of element.childNodes)
      clone.appendChild(inert.importNode(child, true));
  }
  otpMaskHtmlCopy(element, clone);
  return inner ? clone.innerHTML || clone.outerHTML : clone.outerHTML;
}
// END OTP INPUT PRIVACY

async function buildElementObject(
  frame,
  element,
  interactable,
  purgeable = false,
  budget = null,
) {
  var elementTagNameLower = element.tagName.toLowerCase();
  // Reserve synchronously before the first await so concurrent builds cannot overdraw the budget.
  let maxOptions = Infinity;
  if (budget) {
    if (budget.remaining <= 0) return null;
    budget.remaining -= 1;
    if (elementTagNameLower === "select") {
      maxOptions = Math.min(element.options?.length ?? 0, budget.remaining);
      budget.remaining -= maxOptions;
    }
  }
  var element_id = await ownUniqueId(element);
  // Inputs can appear after the stamp pass while the asynchronous tree build runs.
  if (
    !element.hasAttribute("data-skyvern-otp-box") &&
    isOtpInputValueSecret(element)
  )
    element.setAttribute("data-skyvern-otp-box", "1");

  const attrs = {};
  if (element.attributes[Symbol.iterator]) {
    for (const attr of element.attributes) {
      var attrValue = attr.value;
      if (
        attr.name === "required" ||
        attr.name === "aria-required" ||
        attr.name === "checked" ||
        attr.name === "aria-checked" ||
        attr.name === "selected" ||
        attr.name === "aria-selected" ||
        attr.name === "readonly" ||
        attr.name === "aria-readonly" ||
        attr.name === "disabled" ||
        attr.name === "aria-disabled" ||
        attr.name === "aria-invalid" ||
        attr.name === "aria-expanded"
      ) {
        if (attrValue && attrValue.toLowerCase() === "false") {
          attrValue = false;
        } else {
          attrValue = true;
        }
      }
      attrs[attr.name] = attrValue;
    }
  } else {
    _jsConsoleWarn(
      "element.attributes is not iterable. element_id=" + element_id,
    );
  }

  if (
    checkDisabledFromStyle(element) &&
    !attrs["disabled"] &&
    !attrs["aria-disabled"]
  ) {
    attrs["disabled"] = true;
  }

  if (
    checkRequiredFromStyle(element) &&
    !attrs["required"] &&
    !attrs["aria-required"]
  ) {
    attrs["required"] = true;
  }

  // check DOM property of required/checked/selected/readonly/disabled
  // the value from the DOM property should be the top priority
  if (element.required !== undefined) {
    delete attrs["required"];
    delete attrs["aria-required"];
    if (element.required) {
      attrs["required"] = true;
    }
  }
  if (element.checked !== undefined) {
    delete attrs["checked"];
    delete attrs["aria-checked"];
    if (element.checked) {
      attrs["checked"] = true;
    } else if (
      elementTagNameLower === "input" &&
      (element.type === "checkbox" || element.type === "radio")
    ) {
      // checked property always exists for checkbox and radio elements
      attrs["checked"] = false;
    }
  }
  if (element.selected !== undefined) {
    delete attrs["selected"];
    delete attrs["aria-selected"];
    if (element.selected) {
      attrs["selected"] = true;
    }
  }
  if (element.readOnly !== undefined) {
    delete attrs["readonly"];
    delete attrs["aria-readonly"];
    if (element.readOnly) {
      attrs["readonly"] = true;
    }
  }
  if (element.disabled !== undefined) {
    delete attrs["disabled"];
    delete attrs["aria-disabled"];
    if (element.disabled) {
      attrs["disabled"] = true;
    }
  }

  if (elementTagNameLower === "input" || elementTagNameLower === "textarea") {
    if (element.type === "password" || isOtpInputValueSecret(element)) {
      for (const name of Object.keys(attrs)) {
        attrs[name] = otpSafeInputAttribute(element, name, attrs[name]);
      }
      attrs["value"] = element.value ? "*".repeat(element.value.length) : "";
    } else {
      attrs["value"] = element.value;
    }
  }

  enrichValidationState(attrs, element, elementTagNameLower);

  let elementObj = {
    id: element_id,
    frame: frame,
    frame_index: window.GlobalSkyvernFrameIndex,
    interactable: interactable,
    hoverOnly: isHoverOnlyElement(element),
    tagName: elementTagNameLower,
    attributes: attrs,
    beforePseudoText: getPseudoContent(element, "::before"),
    text: getElementText(element),
    afterPseudoText: getPseudoContent(element, "::after"),
    children: [],
    // if purgeable is True, which means this element is only used for building the tree relationship
    purgeable: purgeable,
    // don't trim any attr of this element if keepAllAttr=True
    keepAllAttr:
      elementTagNameLower === "svg" || element.closest("svg") !== null,
    isSelectable:
      elementTagNameLower === "select" ||
      isDatePickerSelector(element) ||
      isDivComboboxDropdown(element) ||
      isDropdownButton(element) ||
      isAngularDropdown(element) ||
      isAngularMaterialDatePicker(element) ||
      isSelect2Dropdown(element) ||
      isSelect2MultiChoice(element) ||
      isReadonlyInputDropdown(element),
  };

  // Computed, so designMode documents and blocks inside an editing host count; the trimmer strips it.
  if (element.isContentEditable === true) {
    elementObj.isContentEditable = true;
  }

  let isInShadowRoot = element.getRootNode() instanceof ShadowRoot;
  if (isInShadowRoot) {
    let shadowHostEle = element.getRootNode().host;
    elementObj.shadowHost = await ownUniqueId(shadowHostEle);
  }

  // get options for select element or for listbox element
  let selectOptions = null;
  let selectedValue = "";
  if (elementTagNameLower === "select") {
    [selectOptions, selectedValue] = getSelectOptions(element, maxOptions);
  }

  if (selectOptions) {
    elementObj.options = selectOptions;
  }
  if (selectedValue) {
    elementObj.attributes["selected"] = selectedValue;
  }

  // The budget is checked BEFORE building: buildDestinationFacts resolves URLs, and resolution
  // is the expensive half. Exhaustion zeroes the budget, so every later element in this build
  // skips the call entirely instead of resolving and then being discarded. Over budget the fact
  // is DROPPED, not nulled — an element with no fact is INCOMPLETE downstream, so this fails
  // closed rather than fails large.
  if (__captureDestinationFacts && __destinationFactBudget > 0) {
    const destinationFacts = chargeDestinationBudget(
      buildDestinationFacts(element, elementTagNameLower),
    );
    if (destinationFacts) {
      elementObj.destination = destinationFacts;
    }
  }

  return elementObj;
}

// build the element tree for the body
async function buildTreeFromBody(
  frame = "main.frame",
  frame_index = undefined,
  must_included_tags = [],
  captureDestinationFacts = false,
) {
  if (
    window.GlobalSkyvernFrameIndex === undefined &&
    frame_index !== undefined
  ) {
    window.GlobalSkyvernFrameIndex = frame_index;
  }
  // Destination-fact capture (SKY-12875) runs ONLY when the caller opts in: for a page that has
  // not interposed on this global, a disabled-mode build does zero capture work — no attribute
  // reads, no URL resolution, no fact allocation. A page CAN still reach this argument by
  // redefining the global between injection and the call (the export itself is no longer
  // hijackable via a setter), so the per-build budget is the load-bearing bound rather than the
  // flag: it caps total serialized fact bytes AND stops resolution once exhausted.
  //
  // Only the OUTERMOST build may arm that bound. This function is exported onto globalThis and
  // its reset runs synchronously, before the first await, so a page that calls it from inside a
  // trusted resolution — by replacing window.URL, say — could re-arm the budget mid-build and
  // resolve without limit. Probed: with the budget drained, the synchronous prefix of a nested
  // call made a 524288 spend succeed again. A nested call still builds its tree; it just cannot
  // replenish. The ownership flag is only ever read from this closure: the wrapper exports a
  // value COPY of it, so writing globalThis.__destinationBuildActive does not reach this binding.
  const ownsDestinationBudget = !__destinationBuildActive;
  if (ownsDestinationBudget) {
    __destinationBuildActive = true;
    __captureDestinationFacts = captureDestinationFacts === true;
    __destinationFactBudget = 524288;
  }
  try {
    const maxElementNumber = 15000;
    const elementsAndResultArray = await buildElementTree(
      document.documentElement,
      frame,
      false,
      undefined,
      maxElementNumber,
      must_included_tags,
    );
    DomUtils.elementListCache = elementsAndResultArray[0];
    return elementsAndResultArray;
  } finally {
    if (ownsDestinationBudget) {
      __captureDestinationFacts = false;
      __destinationBuildActive = false;
    }
  }
}

async function buildElementTree(
  starter = document.documentElement,
  frame,
  full_tree = false,
  hoverStylesMap = undefined,
  maxElementNumber = 0,
  must_included_tags = [],
  elementBudget = null,
) {
  otpContainerCounts = new WeakMap();
  stampOtpInputBoxes();
  // Generate hover styles map at the start
  if (hoverStylesMap === undefined) {
    hoverStylesMap = await getHoverStylesMap();
  }

  if (must_included_tags.length > 0) {
    _jsConsoleLog(
      "full tree will be enabled as the must_included_tags is not empty",
    );
    full_tree = true;
  }
  if (window.GlobalEnableAllTextualElements === undefined) {
    window.GlobalEnableAllTextualElements = false;
  }

  var elements = [];
  var resultArray = [];
  const buildCapped = (frame, element, interactable, purgeable = false) =>
    buildElementObject(frame, element, interactable, purgeable, elementBudget);

  async function processElement(
    element,
    parentId,
    parent_xpath,
    current_node_index,
  ) {
    if (element === null) {
      _jsConsoleLog("get a null element");
      return;
    }

    if (maxElementNumber > 0 && elements.length >= maxElementNumber) {
      _jsConsoleWarn(
        "Max element number reached, aborting the element tree building",
      );
      return;
    }
    if (elementBudget && elementBudget.remaining <= 0) {
      return;
    }

    const tagName = element.tagName?.toLowerCase();
    if (!tagName) {
      _jsConsoleLog("get a null tagName");
      return;
    }

    if (tagName === "head") {
      return;
    }

    // skip cursor visualization overlay elements
    if (element.hasAttribute && element.hasAttribute("data-pw-overlay")) {
      return;
    }

    // skip processing option element as they are already added to the select.options
    if (tagName === "option") {
      return;
    }

    let current_xpath = null;
    if (parent_xpath !== null) {
      // ignore the namespace, otherwise the xpath sometimes won't find anything, specially for SVG elements
      current_xpath =
        parent_xpath +
        "/" +
        '*[name()="' +
        tagName +
        '"]' +
        "[" +
        current_node_index +
        "]";
    }

    let shadowDOMchildren = [];
    // sometimes the shadowRoot is not visible, but the elements in the shadowRoot are visible
    if (element.shadowRoot) {
      shadowDOMchildren = getChildElements(element.shadowRoot);
    }
    const isVisible = isElementVisible(element);
    if (isVisible && !isHidden(element) && !isScriptOrStyle(element)) {
      let interactable = isInteractable(element, hoverStylesMap);
      let elementObj = null;
      let isParentSVG = null;
      if (must_included_tags.includes(tagName)) {
        interactable = true;
      }
      if (interactable) {
        elementObj = await buildCapped(frame, element, interactable);
      } else if (
        tagName === "frameset" ||
        tagName === "iframe" ||
        tagName === "frame"
      ) {
        elementObj = await buildCapped(frame, element, interactable);
      } else if (element.shadowRoot) {
        elementObj = await buildCapped(frame, element, interactable);
      } else if (isTableRelatedElement(element)) {
        // build all table related elements into skyvern element
        // we need these elements to preserve the DOM structure
        elementObj = await buildCapped(frame, element, interactable);
      } else if (hasBeforeOrAfterPseudoContent(element)) {
        elementObj = await buildCapped(frame, element, interactable);
      } else if (tagName === "svg") {
        elementObj = await buildCapped(frame, element, interactable);
      } else if (
        (isParentSVG = element.closest("svg")) &&
        isParentSVG.getAttribute("unique_id")
      ) {
        // if element is the children of the <svg> with an unique_id
        elementObj = await buildCapped(frame, element, interactable);
      } else if (tagName === "div" && isDOMNodeRepresentDiv(element)) {
        elementObj = await buildCapped(frame, element, interactable);
      } else if (
        tagName === "embed" &&
        element.getAttribute("type")?.toLowerCase() === "application/pdf"
      ) {
        elementObj = await buildCapped(frame, element, interactable, true);
      } else if (
        getElementText(element).length > 0 &&
        getElementText(element).length <= 5000
      ) {
        if (window.GlobalEnableAllTextualElements) {
          // force all textual elements to be interactable
          interactable = true;
        }
        elementObj = await buildCapped(frame, element, interactable);
      } else if (full_tree) {
        // when building full tree, we only get text from element itself
        // elements without text are purgeable
        elementObj = await buildCapped(frame, element, interactable, true);
        if (elementObj && elementObj.text.length > 0) {
          elementObj.purgeable = false;
        }
      }

      if (elementObj) {
        elementObj.xpath = current_xpath;
        elements.push(elementObj);
        // If the element is interactable but has no interactable parent,
        // then it starts a new tree, so add it to the result array
        // and set its id as the interactable parent id for the next elements
        // under it
        if (parentId === null) {
          resultArray.push(elementObj);
        } else {
          const parentElement = elements.find(
            (element) => element.id === parentId,
          );
          if (parentElement) {
            if (!parentElement.children) {
              _jsConsoleWarn(
                "parent element missing children array, reinitializing",
                "parentId=" + parentId,
                "parentTag=" + parentElement.tagName,
                "childId=" + elementObj.id,
              );
              parentElement.children = [];
            }
            parentElement.children.push(elementObj);
          } else {
            _jsConsoleWarn(
              "parent element not found in elements array, treating as root",
              "parentId=" + parentId,
              "childId=" + elementObj.id,
              "childTag=" + elementObj.tagName,
            );
            resultArray.push(elementObj);
          }
        }
        parentId = elementObj.id;
      }
    }

    const children = getChildElements(element);
    const xpathMap = new Map();

    for (let i = 0; i < children.length; i++) {
      const childElement = children[i];
      const tagName = childElement?.tagName?.toLowerCase();
      if (!tagName) {
        _jsConsoleLog("get a null tagName");
        continue;
      }
      let current_node_index = xpathMap.get(tagName);
      if (current_node_index == undefined) {
        current_node_index = 1;
      } else {
        current_node_index = current_node_index + 1;
      }
      xpathMap.set(tagName, current_node_index);
      await processElement(
        childElement,
        parentId,
        current_xpath,
        current_node_index,
      );
    }

    // FIXME: xpath won't work when the element is in shadow DOM
    for (let i = 0; i < shadowDOMchildren.length; i++) {
      const childElement = shadowDOMchildren[i];
      await processElement(childElement, parentId, null, 0);
    }
    return;
  }

  const trimDuplicatedText = (element) => {
    if (element.children.length === 0 && !element.options) {
      return;
    }

    // if the element has options, text will be duplicated with the option text
    if (element.options) {
      element.options.forEach((option) => {
        element.text = element.text.replace(option.text, "");
      });
    }

    // BFS to delete duplicated text
    element.children.forEach((child) => {
      // delete duplicated text in the tree
      element.text = element.text.replace(child.text, "");
      trimDuplicatedText(child);
    });

    // trim multiple ";"
    element.text = element.text.replace(/;+/g, ";");
    // trimleft and trimright ";"
    element.text = element.text.replace(new RegExp(`^;+|;+$`, "g"), "");
  };

  // some elements without children nodes should be removed out, such as <label>
  const removeOrphanNode = (results) => {
    const trimmedResults = [];
    for (let i = 0; i < results.length; i++) {
      const element = results[i];
      element.children = removeOrphanNode(element.children);
      if (element.tagName === "label") {
        const labelElement = document.querySelector(
          element.tagName + '[unique_id="' + element.id + '"]',
        );
        if (
          labelElement &&
          labelElement.childElementCount === 0 &&
          !labelElement.getAttribute("for") &&
          !element.text
        ) {
          continue;
        }
      }
      trimmedResults.push(element);
    }
    return trimmedResults;
  };

  let current_xpath = null;
  if (starter === document.documentElement) {
    current_xpath = "";
  }

  // setup before parsing the dom
  await processElement(starter, null, current_xpath, 1);

  for (var element of elements) {
    if (
      ((element.tagName === "input" && element.attributes["type"] === "text") ||
        element.tagName === "textarea") &&
      (element.attributes["required"] || element.attributes["aria-required"]) &&
      element.attributes.value === ""
    ) {
      // TODO (kerem): we may want to pass these elements to the LLM as empty but required fields in the future
      _jsConsoleLog(
        "input element with required attribute and no value",
        element,
      );
    }
  }

  resultArray = removeOrphanNode(resultArray);
  resultArray.forEach((root) => {
    trimDuplicatedText(root);
  });

  return [elements, resultArray];
}

// DEPRECATED: visual bounding box overlay is no longer rendered during scraping.
// This helper is retained briefly for backwards compatibility and is scheduled
// for removal; new call sites must not be added.
function drawBoundingBoxes(elements) {
  // draw a red border around the elements
  DomUtils.clearVisibleClientRectCache();
  elements.forEach((element) => {
    const ele = getDOMElementBySkyvenElement(element);
    element.rect = ele ? DomUtils.getVisibleClientRect(ele, true) : null;
  });
  var groups = groupElementsVisually(elements);
  var hintMarkers = createHintMarkersForGroups(groups);
  addHintMarkersToPage(hintMarkers);
  DomUtils.clearVisibleClientRectCache();
}

// DEPRECATED: visual bounding box overlay is no longer rendered during scraping.
// This helper is retained briefly for backwards compatibility and is scheduled
// for removal; new call sites must not be added.
async function buildElementsAndDrawBoundingBoxes(
  frame = "main.frame",
  frame_index = undefined,
) {
  if (DomUtils.elementListCache.length > 0) {
    drawBoundingBoxes(DomUtils.elementListCache);
    return;
  }
  _jsConsoleWarn("no element list cache, drawBoundingBoxes from scratch");
  var elementsAndResultArray = await buildTreeFromBody(frame, frame_index);
  drawBoundingBoxes(elementsAndResultArray[0]);
}

function captchaSolvedCallback() {
  _jsConsoleLog("captcha solved");
  if (!window["captchaSolvedCounter"]) {
    window["captchaSolvedCounter"] = 0;
  }
  // For some reason this isn't being called.. TODO figure out why
  window["captchaSolvedCounter"] = window["captchaSolvedCounter"] + 1;
}

function getCaptchaSolves() {
  if (!window["captchaSolvedCounter"]) {
    window["captchaSolvedCounter"] = 0;
  }
  return window["captchaSolvedCounter"];
}

function groupElementsVisually(elements) {
  // Quadtree O(n log n)
  const validElements = elements.filter((element) => element.rect);

  if (validElements.length === 0) return [];

  // Calculate bounds
  const bounds = calculateBounds(validElements);

  // Create quadtree
  const quadTree = new QuadTreeNode(bounds);
  validElements.forEach((element) => quadTree.insert(element));

  const groups = [];
  const processed = new Set();

  for (const element of validElements) {
    if (processed.has(element)) continue;

    const group = { elements: [element], rect: null };
    processed.add(element);

    // Find all elements overlapping with current element
    const overlapping = findOverlappingElements(
      element,
      validElements,
      quadTree,
      processed,
    );

    for (const overlappingElement of overlapping) {
      group.elements.push(overlappingElement);
      processed.add(overlappingElement);
    }

    group.rect = createRectangleForGroup(group);
    groups.push(group);
  }

  return groups;
}

// Helper functions
function calculateBounds(elements) {
  const rects = elements.map((el) => el.rect);
  const left = Math.min(...rects.map((r) => r.left));
  const top = Math.min(...rects.map((r) => r.top));
  const right = Math.max(...rects.map((r) => r.right));
  const bottom = Math.max(...rects.map((r) => r.bottom));

  return {
    x: left,
    y: top,
    width: right - left,
    height: bottom - top,
  };
}

function findOverlappingElements(element, allElements, quadTree, processed) {
  const result = [];
  const queue = [element];

  while (queue.length > 0) {
    const current = queue.shift();

    // Use quadtree to query nearby elements
    const nearby = quadTree.query(current.rect);

    for (const nearbyElement of nearby) {
      if (
        !processed.has(nearbyElement) &&
        nearbyElement !== current &&
        Rect.intersects(current.rect, nearbyElement.rect)
      ) {
        result.push(nearbyElement);
        processed.add(nearbyElement);
        queue.push(nearbyElement);
      }
    }
  }
  return result;
}

function createRectangleForGroup(group) {
  const rects = group.elements.map((element) => element.rect);
  const top = Math.min(...rects.map((rect) => rect.top));
  const left = Math.min(...rects.map((rect) => rect.left));
  const bottom = Math.max(...rects.map((rect) => rect.bottom));
  const right = Math.max(...rects.map((rect) => rect.right));
  return Rect.create(left, top, right, bottom);
}

function generateHintStrings(count) {
  const hintCharacters = "sadfjklewcmpgh";
  let hintStrings = [""];
  let offset = 0;

  while (hintStrings.length - offset < count || hintStrings.length === 1) {
    const hintString = hintStrings[offset++];
    for (const ch of hintCharacters) {
      hintStrings.push(ch + hintString);
    }
  }
  hintStrings = hintStrings.slice(offset, offset + count);

  // Shuffle the hints so that they're scattered; hints starting with the same character and short
  // hints are spread evenly throughout the array.
  return hintStrings.sort(); // .map((str) => str.reverse())
}

function createHintMarkersForGroups(groups) {
  if (groups.length === 0) {
    _jsConsoleLog("No groups found, not adding hint markers to page.");
    return [];
  }

  const hintMarkers = groups
    .filter((group) => group.elements.some((element) => element.interactable))
    .map((group) => createHintMarkerForGroup(group));
  // fill in marker text
  // const hintStrings = generateHintStrings(hintMarkers.length);
  for (let i = 0; i < hintMarkers.length; i++) {
    const hintMarker = hintMarkers[i];

    let interactableElementFound = false;

    for (let i = 0; i < hintMarker.group.elements.length; i++) {
      if (hintMarker.group.elements[i].interactable) {
        hintMarker.hintString = hintMarker.group.elements[i].id;
        interactableElementFound = true;
        break;
      }
    }

    if (!interactableElementFound) {
      hintMarker.hintString = "";
    }

    try {
      hintMarker.element.innerHTML = hintMarker.hintString;
    } catch (e) {
      // Ensure trustedTypes is available
      if (typeof trustedTypes !== "undefined") {
        try {
          const escapeHTMLPolicy = trustedTypes.createPolicy("hint-policy", {
            createHTML: (string) => string,
          });
          hintMarker.element.innerHTML = escapeHTMLPolicy.createHTML(
            hintMarker.hintString.toUpperCase(),
          );
        } catch (policyError) {
          _jsConsoleWarn("Could not create trusted types policy:", policyError);
          // Skip updating the hint marker if policy creation fails
        }
      } else {
        _jsConsoleError("trustedTypes is not supported in this environment.");
      }
    }
  }

  return hintMarkers;
}

function createHintMarkerForGroup(group) {
  // Calculate the position of the element relative to the document
  var scrollTop = window.pageYOffset || document.documentElement.scrollTop;
  var scrollLeft = window.pageXOffset || document.documentElement.scrollLeft;

  const marker = {};
  // yellow annotation box with string
  const el = document.createElement("div");
  el.style.position = "absolute";
  el.style.left = group.rect.left + scrollLeft + "px";
  el.style.top = group.rect.top + scrollTop + "px";
  // Each group is assigned a different incremental z-index, we use the same z-index for the
  // bounding box and the hint marker
  el.style.zIndex = this.currentZIndex;

  // The bounding box around the group of hints.
  const boundingBox = document.createElement("div");

  // Set styles for the bounding box
  boundingBox.style.position = "absolute";
  boundingBox.style.display = "display";
  boundingBox.style.left = group.rect.left + scrollLeft + "px";
  boundingBox.style.top = group.rect.top + scrollTop + "px";
  boundingBox.style.width = group.rect.width + "px";
  boundingBox.style.height = group.rect.height + "px";
  boundingBox.style.bottom = boundingBox.style.top + boundingBox.style.height;
  boundingBox.style.right = boundingBox.style.left + boundingBox.style.width;
  boundingBox.style.border = "2px solid blue"; // Change the border color as needed
  boundingBox.style.pointerEvents = "none"; // Ensures the box doesn't interfere with other interactions
  boundingBox.style.zIndex = this.currentZIndex++;

  return Object.assign(marker, {
    element: el,
    boundingBox: boundingBox,
    group: group,
  });
}

function addHintMarkersToPage(hintMarkers) {
  const parent = document.createElement("div");
  parent.id = "boundingBoxContainer";
  for (const hintMarker of hintMarkers) {
    parent.appendChild(hintMarker.element);
    parent.appendChild(hintMarker.boundingBox);
  }
  document.documentElement.appendChild(parent);
}

// DEPRECATED: visual bounding box overlay is no longer rendered during scraping.
// This helper is retained briefly for backwards compatibility and is scheduled
// for removal; new call sites must not be added.
function removeBoundingBoxes() {
  var hintMarkerContainer = document.querySelector("#boundingBoxContainer");
  // Avoid Element.prototype.remove(): pages that polyfill it Prototype.js-style
  // expect a static `remove(element)` signature and crash when called as
  // `el.remove()` with no arg. removeChild is DOM 1 and never polyfilled.
  if (hintMarkerContainer && hintMarkerContainer.parentNode) {
    hintMarkerContainer.parentNode.removeChild(hintMarkerContainer);
  }
}

function safeWindowScroll(x, y) {
  if (typeof window.scroll === "function") {
    window.scroll({ left: x, top: y, behavior: "instant" });
  } else if (typeof window.scrollTo === "function") {
    window.scrollTo({ left: x, top: y, behavior: "instant" });
  } else {
    _jsConsoleError("window.scroll and window.scrollTo are both not supported");
  }
}

async function safeScrollToTop(
  draw_boxes,
  frame = "main.frame",
  frame_index = undefined,
) {
  // The overlay path is deprecated. Skyvern only touches the marker container
  // it has previously inserted; ``draw_boxes=false`` callers must not mutate
  // the target page (e.g. an unrelated page-owned ``#boundingBoxContainer``).
  if (draw_boxes) {
    removeBoundingBoxes();
  }
  safeWindowScroll(0, 0);
  if (draw_boxes) {
    await buildElementsAndDrawBoundingBoxes(frame, frame_index);
  }
  return window.scrollY;
}

function getScrollWidthAndHeight() {
  return [
    document.documentElement.scrollWidth,
    document.documentElement.scrollHeight,
  ];
}

function getScrollXY() {
  return [window.scrollX, window.scrollY];
}

function scrollToXY(x, y) {
  safeWindowScroll(x, y);
}

async function scrollToNextPage(
  draw_boxes,
  frame = "main.frame",
  frame_index = undefined,
  need_overlap = true,
) {
  // The overlay path is deprecated. Skyvern only touches the marker container
  // it has previously inserted; ``draw_boxes=false`` callers must not mutate
  // the target page (e.g. an unrelated page-owned ``#boundingBoxContainer``).
  if (draw_boxes) {
    removeBoundingBoxes();
  }
  window.scrollBy({
    left: 0,
    top: need_overlap ? window.innerHeight - 200 : window.innerHeight,
    behavior: "instant",
  });
  if (draw_boxes) {
    await buildElementsAndDrawBoundingBoxes(frame, frame_index);
  }
  return window.scrollY;
}

function isWindowScrollable() {
  const documentBody = document.body;
  const documentElement = document.documentElement;
  if (!documentBody || !documentElement) {
    return false;
  }

  // Check if the body's overflow style is set to hidden
  const bodyOverflow = getElementComputedStyle(documentBody)?.overflow;
  const htmlOverflow = getElementComputedStyle(documentElement)?.overflow;

  // Check if the document height is greater than the window height
  const isScrollable =
    document.documentElement.scrollHeight > window.innerHeight;

  // If the overflow is set to 'hidden' or there is no content to scroll, return false
  if (bodyOverflow === "hidden" || htmlOverflow === "hidden" || !isScrollable) {
    return false;
  }

  return true;
}

const OPTION_LIST_ROLES = ["listbox", "menu", "combobox", "tree"];
const OPTION_LIST_SELECTOR = OPTION_LIST_ROLES.map(
  (role) => `[role="${role}"]`,
).join(",");
const OPTION_ITEM_SELECTOR = [
  '[role="option"]',
  '[role="menuitem"]',
  '[role="menuitemradio"]',
  '[role="menuitemcheckbox"]',
  '[role="treeitem"]',
].join(",");
// A scroll viewport sits a level or two under the control that owns it, so a shallow sweep finds
// it; the bounds keep getComputedStyle off every node of a large subtree.
const SCROLLABLE_DESCENDANT_MAX_DEPTH = 5;
const SCROLLABLE_DESCENDANT_MAX_NODES = 200;
// One option row of the previous viewport stays on screen, so consecutive scrapes overlap and the
// agent can tell the list moved rather than jumped.
const OPTION_LIST_STEP_RATIO = 0.85;

/**
 * Find the nearest scrollable container relative to the given element and scroll it.
 * Strategies in priority order:
 *   1) The element itself
 *   2) A scrollable descendant of an option list (a virtualized listbox clips its content
 *      and delegates scrollTop to a viewport DIV inside it)
 *   3) Walk up from element to find a scrollable ancestor (element is inside container)
 *   4) Walk up the DOM checking siblings at each level (element is beside container)
 *   5) Fall back to page-level scrolling (for pages where the body itself scrolls,
 *      e.g. T&C pages with no scrollable sub-container)
 * Returns {mode, scrolled, scrollTop, clientHeight, scrollHeight}, where mode is "container"
 * (a sub-container was scrolled), "page" (the caller must scroll the page itself) or "none"
 * (nothing scrollable). `scrolled` reports whether the scroll position actually moved.
 */
function scrollNearestScrollableContainer(element, direction) {
  function isContainerScrollable(node) {
    if (!node || node === document.documentElement || node === document.body)
      return false;
    const style = window.getComputedStyle(node);
    const oy = style.overflowY;
    return (
      (oy === "auto" || oy === "scroll") &&
      node.scrollHeight > node.clientHeight
    );
  }

  // Breadth-first so the outermost viewport inside `root` wins — for a virtualized list that is
  // the node owning scrollTop, not the sized inner spacer it holds.
  function findScrollableDescendant(root) {
    let frontier = Array.from(root.children || []);
    let visited = 0;
    for (
      let depth = 0;
      depth < SCROLLABLE_DESCENDANT_MAX_DEPTH && frontier.length;
      depth++
    ) {
      const next = [];
      for (const node of frontier) {
        if (visited++ >= SCROLLABLE_DESCENDANT_MAX_NODES) return null;
        if (isContainerScrollable(node)) return node;
        next.push(...Array.from(node.children || []));
      }
      frontier = next;
    }
    return null;
  }

  // Whether `node` presents a set of discrete options rather than prose.
  function isOptionList(node) {
    if (!node || !node.getAttribute) return false;
    const role = (node.getAttribute("role") || "").toLowerCase();
    if (OPTION_LIST_ROLES.includes(role)) return true;
    if (node.tagName && node.tagName.toLowerCase() === "select") return true;
    const item = node.querySelector && node.querySelector(OPTION_ITEM_SELECTOR);
    return Boolean(item && !item.closest(OPTION_LIST_SELECTOR));
  }

  let target = isContainerScrollable(element) ? element : null;
  const optionListItem = element.closest(OPTION_ITEM_SELECTOR);
  let targetUsesOptionListPaging = Boolean(
    optionListItem && optionListItem.closest(OPTION_LIST_SELECTOR),
  );

  // Strategy 2: a scroll viewport inside a targeted option list. Other wrappers keep
  // the old ancestor-first behavior so an inner textarea cannot steal their scroll.
  if (!target && isOptionList(element)) {
    target = findScrollableDescendant(element);
    targetUsesOptionListPaging = target !== null;
  }

  // Strategy 3: walk up from element to find a scrollable ancestor
  if (!target) {
    let level = element.parentElement;
    while (level && level !== document.documentElement) {
      if (isContainerScrollable(level)) {
        target = level;
        break;
      }
      level = level.parentElement;
    }
  }

  // Strategy 4: walk up the DOM checking siblings at each level
  if (!target) {
    let level = element.parentElement;
    while (level && level !== document.documentElement && !target) {
      for (const child of level.children) {
        if (isContainerScrollable(child)) {
          target = child;
          break;
        }
      }
      level = level.parentElement;
    }
  }

  // Scroll the sub-container if found
  if (target) {
    const before = target.scrollTop;
    let destination;
    if (isOptionList(target) || targetUsesOptionListPaging) {
      // A virtualized option list renders only the rows in view, so jumping to an extreme
      // skips every option in between and a mid-list option can never be reached. Advance
      // one viewport per call instead.
      const stepPx = Math.max(
        1,
        Math.floor(target.clientHeight * OPTION_LIST_STEP_RATIO),
      );
      destination = direction === "down" ? before + stepPx : before - stepPx;
    } else if (direction === "down") {
      destination = target.scrollHeight;
    } else {
      destination = 0;
    }
    target.scrollTo({ top: destination, behavior: "instant" });
    return {
      mode: "container",
      // Re-reading the clamped position tells us whether anything moved rather than whether we asked.
      scrolled: target.scrollTop !== before,
      scrollTop: target.scrollTop,
      clientHeight: target.clientHeight,
      scrollHeight: target.scrollHeight,
    };
  }

  // Strategy 5: fall back to page-level scrolling when no sub-container exists.
  // Many pages (e.g. T&C agreements) render content inline with the page body
  // as the only scrollable area. Report "page" to signal the Python handler to
  // use mouse.wheel events for native browser scrolling, which reliably triggers
  // page JavaScript (IntersectionObserver, scroll listeners) that programmatic
  // scrollTo/scrollTop methods may not.
  return { mode: isWindowScrollable() ? "page" : "none", scrolled: false };
}

function scrollToElementBottom(element, page_by_page = false) {
  const top = page_by_page
    ? element.clientHeight + element.scrollTop
    : element.scrollHeight;
  element.scroll({
    top: top,
    left: 0,
    behavior: "smooth",
  });
}

function scrollToElementTop(element) {
  element.scroll({
    top: 0,
    left: 0,
    behavior: "instant",
  });
}

/**
 * Get all styles associated with :hover selectors
 *
 * Chrome doesn't allow you to compute these in run-time because hover is a protected attribute (from JS code)
 *
 * Instead of checking the hover state, we can look at the stylesheet and find all the :hover selectors
 * and try to infer styles associated with them
 *
 * It's not 100% accurate, but it's a good start
 *
 * References:
 * https://stackoverflow.com/questions/23040926/how-can-i-get-elementhover-style
 * https://stackoverflow.com/questions/7013559/is-there-a-way-to-get-element-hover-style-while-the-element-not-in-hover-state
 * https://stackoverflow.com/questions/17226676/how-to-simulate-a-mouseover-in-pure-javascript-that-activates-the-css-hover
 */
async function getHoverStylesMap() {
  // Cache hover styles for the page lifecycle. This means stylesheets
  // injected after the first call (e.g., SPA lazy-loaded CSS) won't be
  // parsed for hover rules — a known limitation, acceptable because:
  // 1. Cross-origin sheets (Google Fonts, CDN) are static per page load
  // 2. Dynamic CSS-in-JS (Emotion, styled-components) is same-origin and
  //    readable via cssRules directly, not affected by this cache
  if (window.globalHoverStylesMap) {
    return window.globalHoverStylesMap;
  }

  const hoverMap = new Map();
  const sheets = [...document.styleSheets];

  const parseCssSheet = (sheet) => {
    const rules = sheet.cssRules || sheet.rules;
    for (const rule of rules) {
      if (rule.type === 1 && rule.selectorText) {
        // Split multiple selectors (e.g., "a:hover, button:hover")
        const selectors = rule.selectorText.split(",").map((s) => s.trim());

        for (const selector of selectors) {
          // Check if this is a hover rule
          if (selector.includes(":hover")) {
            // Get all parts of the selector
            const parts = selector.split(/\s*[>+~]\s*/);

            // Get the main hoverable element (the one with :hover)
            const hoverPart = parts.find((part) => part.includes(":hover"));
            if (!hoverPart) continue;

            // Get base selector without :hover
            const baseSelector = hoverPart.replace(/:hover/g, "").trim();

            // Skip invalid selectors
            if (!isValidCSSSelector(baseSelector)) {
              continue;
            }

            // Get or create styles object for this selector
            let styles = hoverMap.get(baseSelector) || {};

            // Add all style properties
            for (const prop of rule.style) {
              styles[prop] = rule.style[prop];
            }

            // If this is a nested selector (like :hover > .something)
            // store it in a special format
            if (parts.length > 1) {
              const fullSelector = selector;
              styles["__nested__"] = styles["__nested__"] || [];
              styles["__nested__"].push({
                selector: fullSelector,
                styles: Object.fromEntries(
                  [...rule.style].map((prop) => [prop, rule.style[prop]]),
                ),
              });
            }

            // only need the style which includes the cursor attribute.
            if (!("cursor" in styles)) {
              continue;
            }
            hoverMap.set(baseSelector, styles);
          }
        }
      }
    }
  };

  try {
    await Promise.all(
      sheets.map(async (sheet) => {
        try {
          parseCssSheet(sheet);
        } catch (e) {
          _jsConsoleWarn("Could not access stylesheet:", e);

          if ((e.name !== "SecurityError" && e.code !== 18) || !sheet.href) {
            return;
          }

          // Fetch cross-origin CSS and parse in memory to avoid modifying
          // the DOM (which breaks React/MUI reconciliation). See SKY-8867.
          try {
            const response = await fetch(sheet.href, { mode: "cors" });
            if (!response.ok) return;
            const cssText = await response.text();
            // Strip @import rules since replaceSync() doesn't support them.
            // Hover styles behind @import are lost — acceptable tradeoff vs DOM mutation.
            const cleanedCss = cssText.replace(/@import[^;]+;/g, "");
            const tempSheet = new CSSStyleSheet();
            tempSheet.replaceSync(cleanedCss);
            parseCssSheet(tempSheet);
          } catch (fetchError) {
            _jsConsoleWarn(
              "Could not fetch cross-origin stylesheet for hover analysis, skipping:",
              sheet.href,
              fetchError,
            );
          }
        }
      }),
    );
  } catch (e) {
    _jsConsoleError("Error processing stylesheets:", e);
  }

  window.globalHoverStylesMap = hoverMap;
  return hoverMap;
}

// Helper method for debugging
function findNodeById(arr, targetId, path = []) {
  for (let i = 0; i < arr.length; i++) {
    const currentPath = [...path, arr[i].id];
    if (arr[i].id === targetId) {
      _jsConsoleLog("Lineage:", currentPath.join(" -> "));
      return arr[i];
    }
    if (arr[i].children && arr[i].children.length > 0) {
      const result = findNodeById(arr[i].children, targetId, currentPath);
      if (result) {
        return result;
      }
    }
  }
  return null;
}

function getElementDomDepth(elementNode) {
  let depth = 0;
  const rootElement = elementNode.getRootNode().firstElementChild;
  while (elementNode !== rootElement && elementNode.parentElement) {
    depth++;
    elementNode = elementNode.parentElement;
  }
  return depth;
}

if (window.globalOneTimeIncrementElements === undefined) {
  window.globalOneTimeIncrementElements = [];
}

if (window.globalIncrementalJobCount === undefined) {
  window.globalIncrementalJobCount = 0;
}

if (window.globalDomDepthMap === undefined) {
  window.globalDomDepthMap = new Map();
}

if (window.globalParsedElementCounter === undefined) {
  window.globalParsedElementCounter = new SafeCounter();
}

// Bumped whenever the incremental observer's callback/drain/count contract changes. A persistent
// page can outlive a rolling deploy, so a running observer created by another bundle carries no
// stamp or a different one; the current bundle compares this value exactly and stays compatible
// with the older contract instead of retiring the observer mid-callback.
const INCREMENTAL_OBSERVER_VERSION = 2;

// Element objects plus select options one observation may retain.
const INCREMENTAL_MAX_PARSED_ELEMENTS = 3000;

function isClassNameIncludesHidden(className) {
  // some hidden elements are with the classname like `class="select-items select-hide"` or `class="dropdown-container dropdown-invisible"`
  return (
    className.toLowerCase().includes("hide") ||
    className.toLowerCase().includes("invisible") ||
    className.toLowerCase().includes("closed")
  );
}

function isClassNameIncludesActivatedStatus(className) {
  // some elements are with the classname like `class="open"` or `class="active"` should be considered as activated by the click
  return (
    className.toLowerCase().includes("open") ||
    className.toLowerCase().includes("active")
  );
}

function waitForNextFrame() {
  return new Promise((resolve) => {
    requestAnimationFrame(() => resolve());
  });
}

function asyncSleepFor(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function addIncrementalNodeToMap(
  parentNode,
  childrenNode,
  session = window.globalIncrementalSession,
) {
  const maxElementToWait = 100;
  if (!session || session.remaining <= 0) {
    _jsConsoleWarn(
      "Too many elements parsed, stopping the observer to parse the elements",
    );
    await window.globalParsedElementCounter.add();
    return;
  }

  // make the dom parser async
  await waitForNextFrame();
  if (session.open) {
    // calculate the depth of targetNode element for sorting
    const depth = getElementDomDepth(parentNode);
    const newNodesTreeList = [];

    try {
      for (const child of childrenNode) {
        // sleep for a while until animation ends
        if (
          (await window.globalParsedElementCounter.get()) < maxElementToWait
        ) {
          await asyncSleepFor(300);
        }
        // Pass -1 as frame_index to indicate the frame number is not sensitive in this case
        const [_, newNodeTree] = await buildElementTree(
          child,
          "",
          true,
          window.globalHoverStylesMap,
          0,
          [],
          session,
        );
        if (newNodeTree.length > 0) {
          newNodesTreeList.push(...newNodeTree);
        }
      }
    } catch (error) {
      _jsConsoleError("Error building incremental element node:", error);
    }
    // A stop (or a newer start) closed this session during the awaits; its output must not land.
    if (session.open && newNodesTreeList.length > 0) {
      const existing = session.depthMap.get(depth) ?? [];
      existing.push(...newNodesTreeList);
      session.depthMap.set(depth, existing);
    }
  }
  await window.globalParsedElementCounter.add();
}

function closeIncrementalSession() {
  const session = window.globalIncrementalSession;
  if (session) {
    session.open = false;
    session.remaining = 0;
    session.depthMap.clear();
  }
  window.globalIncrementalSession = null;
  window.globalDomDepthMap = new Map();
}

async function processIncrementalNode(
  parentNode,
  childrenNode,
  session = window.globalIncrementalSession,
) {
  if (!session?.open || session !== window.globalIncrementalSession) {
    return;
  }
  // A listener restart can replace the global array while this job is parsing.
  const pendingEntries = window.globalOneTimeIncrementElements;
  const entry = { targetNode: parentNode, newNodes: childrenNode };
  pendingEntries.push(entry);
  window.globalIncrementalJobCount += 1;
  try {
    await addIncrementalNodeToMap(parentNode, childrenNode, session);
  } finally {
    const index = pendingEntries.indexOf(entry);
    if (index !== -1) {
      pendingEntries.splice(index, 1);
    }
  }
}

function createIncrementalObserver() {
  const observer = new MutationObserver(async function (
    mutationsList,
    observer,
  ) {
    // Pin the callback to the observation it was delivered for, so a stop/start cannot redirect it.
    const session = window.globalIncrementalSession;
    // Populating a dropdown emits one record per change; one parse per batch already sees them all.
    const parsedDropdowns = new Set();
    // TODO: how to detect duplicated recreate element?
    for (const mutation of mutationsList) {
      const node = mutation.target;
      if (node.nodeType === Node.TEXT_NODE) continue;
      const tagName = node.tagName?.toLowerCase();

      // ignore unique_id change to avoid infinite loop about DOM changes
      if (mutation.attributeName === "unique_id") continue;

      // if the changing element is dropdown related elements, we should consider
      // they're the new element as long as the element is still visible on the page
      if (
        isDropdownRelatedElement(node) &&
        getElementComputedStyle(node)?.display !== "none"
      ) {
        if (!parsedDropdowns.has(node)) {
          parsedDropdowns.add(node);
          await processIncrementalNode(node, [node], session);
        }
        continue;
      }

      // if they're not the dropdown related elements
      // we detect the element based on the following rules
      switch (mutation.type) {
        case "attributes": {
          switch (mutation.attributeName) {
            case "hidden": {
              if (!node.hidden) {
                await processIncrementalNode(node, [node], session);
              }
              break;
            }
            case "style": {
              // TODO: need to confirm that elemnent is hidden previously
              if (tagName === "body") continue;
              if (getElementComputedStyle(node)?.display !== "none") {
                await processIncrementalNode(node, [node], session);
              }
              break;
            }
            case "class": {
              if (tagName === "body") continue;
              if (!mutation.oldValue) continue;
              const currentClassName = node.className
                ? node.className.toString()
                : "";
              if (
                !isClassNameIncludesHidden(mutation.oldValue) &&
                !isClassNameIncludesActivatedStatus(currentClassName) &&
                !node.hasAttribute("data-menu-uid") && // google framework use this to trace dropdown menu
                !mutation.oldValue.includes("select__items") &&
                !(
                  node.hasAttribute("data-testid") &&
                  node.getAttribute("data-testid").includes("select-dropdown")
                )
              )
                continue;
              if (getElementComputedStyle(node)?.display !== "none") {
                await processIncrementalNode(node, [node], session);
              }
              break;
            }
          }
          break;
        }
        case "childList": {
          let newNodes = [];
          if (mutation.addedNodes && mutation.addedNodes.length > 0) {
            for (const node of mutation.addedNodes) {
              // skip the text nodes, they won't be interactable
              if (node.nodeType === Node.TEXT_NODE) continue;
              newNodes.push(node);
            }
          }
          if (
            newNodes.length == 0 &&
            (tagName === "ul" ||
              (tagName === "div" &&
                node.hasAttribute("role") &&
                node.getAttribute("role").toLowerCase() === "listbox"))
          ) {
            newNodes.push(node);
          }

          if (newNodes.length > 0) {
            await processIncrementalNode(node, newNodes, session);
          }
          break;
        }
      }
    }
  });
  observer.skyvernObserverVersion = INCREMENTAL_OBSERVER_VERSION;
  return observer;
}

function isCurrentIncrementalObserver(observer) {
  return Boolean(
    observer &&
    observer.skyvernObserverVersion === INCREMENTAL_OBSERVER_VERSION,
  );
}

function hasSplicingObserverContract(observer) {
  // The current observer splices each finished job out of the pending array and bumps the scalar
  // count. A transitional prior build that is unstamped (or carries a mismatched stamp) but already
  // bumped the scalar proves it splices the same way, so both drain once the array empties. An
  // observer whose scalar is still 0 is indistinguishable from a pre-splice build that only ever
  // pushed a monotonic history, so it is treated as pre-splice until a job bumps the scalar.
  return (
    isCurrentIncrementalObserver(observer) ||
    window.globalIncrementalJobCount > 0
  );
}

if (window.globalObserverForDOMIncrement === undefined) {
  window.globalObserverForDOMIncrement = createIncrementalObserver();
}

async function waitForIncrementalDrain() {
  // Reevaluate the contract each poll: a transitional splicing observer that starts with a 0 scalar
  // is drained by the pre-splice predicate until its first completed job bumps the scalar, then
  // switches to pending-length draining so an in-flight parse is never abandoned. A pre-splice build
  // only ever pushed to a monotonic history, so it drains when the parsed counter catches its length.
  while (true) {
    const elements = window.globalOneTimeIncrementElements;
    if (!elements) return;
    if (hasSplicingObserverContract(window.globalObserverForDOMIncrement)) {
      if (elements.length === 0) return;
    } else {
      const counter = window.globalParsedElementCounter;
      if (!counter || (await counter.get()) >= elements.length) return;
    }
    await asyncSleepFor(100);
  }
}

async function startGlobalIncrementalObserver(element = null) {
  window.globalListnerFlag = true;
  closeIncrementalSession();
  window.globalIncrementalSession = {
    open: true,
    remaining: INCREMENTAL_MAX_PARSED_ELEMENTS,
    depthMap: window.globalDomDepthMap,
  };
  window.globalOneTimeIncrementElements = [];
  window.globalIncrementalJobCount = 0;
  await getHoverStylesMap();
  window.globalParsedElementCounter = new SafeCounter();
  window.globalObserverForDOMIncrement.takeRecords(); // cleanup the older data
  window.globalObserverForDOMIncrement.observe(document.body, {
    attributes: true,
    attributeOldValue: true,
    childList: true,
    subtree: true,
    characterData: true,
  });

  // if the element is in shadow DOM, we need to observe the shadow DOM as well
  if (element && element.getRootNode() instanceof ShadowRoot) {
    window.globalObserverForDOMIncrement.observe(element.getRootNode(), {
      attributes: true,
      attributeOldValue: true,
      childList: true,
      subtree: true,
      characterData: true,
    });
  }
}

async function stopGlobalIncrementalObserver() {
  window.globalListnerFlag = false;
  // Any observer that is not the exact current version (unstamped pre-splice, unstamped splicing, or
  // a mismatched stamp) is drained under its own contract and then replaced below.
  const needsReplacement = !isCurrentIncrementalObserver(
    window.globalObserverForDOMIncrement,
  );
  window.globalObserverForDOMIncrement.disconnect();
  window.globalObserverForDOMIncrement.takeRecords(); // cleanup the older data
  // Release retained output before draining: the drain is not bounded and the caller may time out.
  closeIncrementalSession();
  const pendingEntries = window.globalOneTimeIncrementElements;
  await waitForIncrementalDrain();
  // A start that ran while this stop was draining owns the globals now.
  if (
    window.globalIncrementalSession ||
    window.globalOneTimeIncrementElements !== pendingEntries
  ) {
    return;
  }
  window.globalOneTimeIncrementElements = [];
  window.globalIncrementalJobCount = 0;
  window.globalDomDepthMap = new Map();
  window.globalParsedElementCounter = new SafeCounter();
  // A never-navigating page adopts the memory-safe callback here: replace a drained older observer
  // with a current one so the next action's parsing splices and counts under the current contract.
  if (needsReplacement) {
    window.globalObserverForDOMIncrement = createIncrementalObserver();
  }
}

async function getIncrementElements(wait_until_finished = true) {
  if (wait_until_finished) {
    await waitForIncrementalDrain();
  }

  otpContainerCounts = new WeakMap();
  stampOtpInputBoxes();
  // cleanup the children tree, remove the duplicated element
  // search starting from the shallowest node:
  // 1. if deeper, the node could only be the children of the shallower one or no related one.
  // 2. if depth is same, the node could only be duplicated one or no related one.
  // A rebuild refunds what its cached copy was charged and re-charges the live size to the open
  // observation, so options loaded after capture are returned while the observation cap still holds.
  const rebuildBudget = (cached) => {
    const units = 1 + (cached.options?.length ?? 0);
    const session = window.globalIncrementalSession;
    if (!session?.open) return { remaining: units };
    session.remaining += units;
    return session;
  };
  // Refund and rebuild each cached object at most once per read: a child merged under two parents
  // then shares one rebuilt copy instead of being refunded twice.
  const rebuiltThisRead = new WeakMap();
  const rebuild = async (cached, domElement) => {
    if (rebuiltThisRead.has(cached)) return rebuiltThisRead.get(cached);
    const fresh = await buildElementObject(
      "",
      domElement,
      cached.interactable,
      cached.purgeable,
      rebuildBudget(cached),
    );
    fresh.children = cached.children;
    rebuiltThisRead.set(cached, fresh).set(fresh, fresh);
    return fresh;
  };
  const idToElement = new Map();
  const cleanedTreeList = [];
  const sortedDepth = Array.from(window.globalDomDepthMap.keys()).sort(
    (a, b) => a - b,
  );
  for (let idx = 0; idx < sortedDepth.length; idx++) {
    const depth = sortedDepth[idx];
    const treeList = window.globalDomDepthMap.get(depth);
    if (!treeList) {
      _jsConsoleError(
        "getIncrementElements: treeList is undefined for depth",
        depth,
        "mapSize=",
        window.globalDomDepthMap.size,
        "sortedDepth=",
        sortedDepth,
      );
      continue;
    }

    const removeDupAndConcatChildren = async (element) => {
      let children = element.children;
      for (let i = 0; i < children.length; i++) {
        const child = children[i];
        // FIXME: skip to update the element if it is in shadow DOM, since document.querySelector will not work
        if (child.shadowHost) {
          continue;
        }
        const domElement = document.querySelector(`[unique_id="${child.id}"]`);
        // if the element is still on the page, we rebuild the element to update the information
        if (domElement) {
          children[i] = await rebuild(child, domElement);
        } else {
          children[i].interactable = false;
        }
      }

      if (idToElement.has(element.id)) {
        element = idToElement.get(element.id);
        for (let i = 0; i < children.length; i++) {
          const child = children[i];
          if (!idToElement.get(child.id)) {
            element.children.push(child);
          }
        }
      }
      idToElement.set(element.id, element);
      for (let i = 0; i < children.length; i++) {
        const child = children[i];
        await removeDupAndConcatChildren(child);
      }
    };

    for (let headIdx = 0; headIdx < treeList.length; headIdx++) {
      let treeHeadElement = treeList[headIdx];
      // FIXME: skip to update the element if it is in shadow DOM, since document.querySelector will not work
      if (!treeHeadElement.shadowHost) {
        const domElement = document.querySelector(
          `[unique_id="${treeHeadElement.id}"]`,
        );
        // if the element is still on the page, we rebuild the element to update the information
        if (domElement) {
          // A head already registered is a duplicate discarded below; rebuilding would only regrow it.
          if (!idToElement.has(treeHeadElement.id)) {
            treeHeadElement = await rebuild(treeHeadElement, domElement);
            // Persist like rebuilt children so the next read refunds what this copy now holds.
            treeList[headIdx] = treeHeadElement;
          }
        } else {
          treeHeadElement.interactable = false;
        }
      }

      // check if the element is existed
      if (!idToElement.has(treeHeadElement.id)) {
        cleanedTreeList.push(treeHeadElement);
      }
      await removeDupAndConcatChildren(treeHeadElement);
    }
  }

  // Cached shadow snapshots can predate completion of a remounted OTP group.
  if (
    idToElement.size &&
    document.documentElement?.hasAttribute("data-skyvern-otp-filled")
  ) {
    const liveInputs = new Map();
    const liveNodes = [document.documentElement];
    while (liveNodes.length) {
      const node = liveNodes.pop();
      if (!node) continue;
      if (node.tagName?.toLowerCase() === "input") {
        const id = node.getAttribute("unique_id");
        if (id) liveInputs.set(id, node);
      }
      for (const child of node.children || []) liveNodes.push(child);
      if (node.shadowRoot) liveNodes.push(node.shadowRoot);
    }
    const cached = [...idToElement.values(), ...cleanedTreeList];
    const refreshed = new Set();
    while (cached.length) {
      const snapshot = cached.pop();
      if (refreshed.has(snapshot)) continue;
      refreshed.add(snapshot);
      const input = liveInputs.get(snapshot.id);
      if (input && isOtpInputValueSecret(input)) {
        const fresh = await buildElementObject(
          snapshot.frame,
          input,
          snapshot.interactable,
          snapshot.purgeable,
        );
        snapshot.attributes = fresh.attributes;
      } else if (!input && snapshot.tagName === "input") {
        const attributes = snapshot.attributes;
        // Preserve the original value for placeholder matching while masking attributes.
        const cachedInput = {
          value: attributes.value,
          getAttribute: (name) => attributes[name] ?? null,
        };
        for (const name of Object.keys(attributes)) {
          attributes[name] = otpSafeInputAttribute(
            cachedInput,
            name,
            attributes[name],
          );
        }
      }
      cached.push(...(snapshot.children || []));
    }
  }

  return [Array.from(idToElement.values()), cleanedTreeList];
}

function isAnimationFinished() {
  const animations = document.getAnimations({ subtree: true });
  const unfinishedAnimations = animations.filter(
    (a) => a.playState !== "finished",
  );
  if (!unfinishedAnimations || unfinishedAnimations.length == 0) {
    return true;
  }
  return false;
}

/**
 * Remove unique_id attribute from all elements on the page.
 * This includes elements in the main document and shadow DOM.
 */
function removeAllUniqueIds() {
  // Function to recursively remove unique_id from an element and its children
  const removeUniqueIdFromElement = (element) => {
    if (element.hasAttribute("unique_id")) {
      element.removeAttribute("unique_id");
    }

    // Process children in the main DOM
    for (const child of Array.from(element.children)) {
      removeUniqueIdFromElement(child);
    }

    // Process elements in shadow DOM if present
    if (element.shadowRoot) {
      for (const shadowChild of Array.from(element.shadowRoot.children)) {
        removeUniqueIdFromElement(shadowChild);
      }
    }
  };

  // Start from document.documentElement to process the entire page
  removeUniqueIdFromElement(document.documentElement);
}

/**

// How to run the code:

// Get all interactable elements and draw boxes
buildElementsAndDrawBoundingBoxes();

// Remove the boxes
removeBoundingBoxes();

// Get the element tree
const [elements, tree] = buildTreeFromBody();
_jsConsoleLog(elements); // All elements
_jsConsoleLog(tree);     // Tree structure

// Test if a specific element is interactable
const element = document.querySelector('button');
const hoverMap = getHoverStylesMap();
_jsConsoleLog(isInteractable(element, hoverMap));
 */
