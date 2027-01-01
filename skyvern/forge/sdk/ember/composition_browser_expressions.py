"""Browser-side expressions used by Workflow Copilot composition inspection."""

from __future__ import annotations

import json

from skyvern.forge.sdk.ember.composition_evidence import (
    _ANTI_BOT_PATTERNS,
    _ANTI_BOT_SCAN_BYTES,
    _MAX_CHALLENGE_CONTROLS,
    _MAX_CLICKABLE_CONTROLS,
    _MAX_DISCLOSURE_CONTROL_ID_CHARS,
    _MAX_FIELDS_PER_FORM,
    _MAX_FORMS,
    _MAX_KEY_VALUE_RELATIONS,
    _MAX_MODAL_DISMISS_CONTROLS,
    _MAX_MODAL_OVERLAYS,
    _MAX_NAVIGATION_TARGETS,
    _MAX_PAGE_OBSTRUCTIONS,
    _MAX_RESULT_SAMPLE_ROWS,
    _MAX_REVEAL_KEY_VALUE_RELATIONS,
    _MAX_SELECT_OPTIONS,
    _MAX_SELECTOR_CHARS,
    _MAX_SUBMIT_CONTROLS_PER_FORM,
    _MAX_TABLE_HEADERS,
    _MAX_VISIBLE_CONTROLS,
    _MAX_VISIBLE_TEXT_EXCERPT_CHARS,
    _MODAL_IDENTITY_PATTERNS,
    _MODAL_ROLE_VALUES,
    _RENDERED_INTERCEPTS_OUTSIDE_CONTROL_ATTR,
    _RENDERED_STYLE_SNAPSHOT_ATTR,
    _RESULT_CONTAINER_HINTS,
    COMPOSITION_STRUCTURED_EVIDENCE_MAX_CHARS,
    MAX_RESULT_CONTAINERS,
    OBSERVED_CHECKED_FIELD_TYPES,
    OBSERVED_VALUE_FIELD_TYPES,
)
from skyvern.webeye.utils.page import OTP_INPUT_PRIVACY_JS

# Keep stripped-body evaluate results under the shared MCP response cap while
# preserving as much below-fold page structure as possible.
COMPOSITION_STRIPPED_HTML_MAX_CHARS = 135000
COMPOSITION_STRIPPED_HTML_EXPRESSION = (
    "(() => {" + OTP_INPUT_PRIVACY_JS + "  const b = document.body; if (!b) return '';"
    "  const inert = document.implementation.createHTMLDocument('');"
    "  const c = inert.importNode(b, true);"
    "  const aligned = otpMaskHtmlCopy(b, c);"
    "  const sourceNodes = [b, ...b.querySelectorAll('*')];"
    "  const cloneNodes = [c, ...c.querySelectorAll('*')];"
    "  const cloneBySource = new Map(sourceNodes.map((source, index) => [source, cloneNodes[index]]));"
    f"  for (const clone of cloneNodes) {{ clone.removeAttribute('{_RENDERED_STYLE_SNAPSHOT_ATTR}');"
    f"    clone.removeAttribute('{_RENDERED_INTERCEPTS_OUTSIDE_CONTROL_ATTR}'); }}"
    "  const vw = window.innerWidth || document.documentElement.clientWidth || 0;"
    "  const vh = window.innerHeight || document.documentElement.clientHeight || 0;"
    f"  const modalRoles = {json.dumps(sorted(_MODAL_ROLE_VALUES))};"
    f"  const modalPatterns = {json.dumps(sorted(_MODAL_IDENTITY_PATTERNS))};"
    "  const effectiveOpacity = (node) => {"
    "    let opacity = 1;"
    "    for (let current = node; current && current.nodeType === 1; current = current.parentElement) {"
    "      let currentStyle; try { currentStyle = window.getComputedStyle(current); } catch (e) { return 0; }"
    "      const value = Number.parseFloat(currentStyle.opacity || '1');"
    "      if (!Number.isFinite(value)) return 0;"
    "      opacity *= value;"
    "    }"
    "    return opacity;"
    "  };"
    "  const controlVisible = (node) => {"
    "    let style; try { style = window.getComputedStyle(node); } catch (e) { return false; }"
    "    const rect = node.getBoundingClientRect();"
    "    return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;"
    "  };"
    "  const interceptsOutsideControl = (root) => {"
    "    for (const control of document.querySelectorAll('button,a,input,select,textarea,[role=\"button\" i]')) {"
    "      if (root.contains(control) || !controlVisible(control)) continue;"
    "      const rect = control.getBoundingClientRect();"
    "      if (rect.right <= 0 || rect.bottom <= 0 || rect.left >= vw || rect.top >= vh) continue;"
    "      const x = Math.max(0, Math.min(vw - 1, rect.left + rect.width / 2));"
    "      const y = Math.max(0, Math.min(vh - 1, rect.top + rect.height / 2));"
    "      const top = document.elementFromPoint(x, y);"
    "      if (top && root.contains(top)) return true;"
    "    }"
    "    return false;"
    "  };"
    "  const stampVisibility = (source, clone) => {"
    "    if (!clone) return;"
    "    let style; try { style = window.getComputedStyle(source); } catch (e) { return; }"
    "    clone.style.setProperty('display', style.display);"
    "    clone.style.setProperty('visibility', style.visibility);"
    "  };"
    "  const stamp = (source, clone, root) => {"
    "    if (!clone) return;"
    "    let style; try { style = window.getComputedStyle(source); } catch (e) { return; }"
    "    const rect = source.getBoundingClientRect();"
    f"    clone.setAttribute('{_RENDERED_STYLE_SNAPSHOT_ATTR}', 'true');"
    "    for (const property of ['display', 'visibility', 'pointer-events'])"
    "      clone.style.setProperty(property, style.getPropertyValue(property));"
    "    clone.style.setProperty('width', String(rect.width) + 'px');"
    "    clone.style.setProperty('height', String(rect.height) + 'px');"
    "    if (!root) return;"
    "    clone.style.setProperty('position', style.position);"
    "    clone.style.setProperty('z-index', style.zIndex);"
    "    const opacity = effectiveOpacity(source);"
    "    clone.style.setProperty('opacity', String(opacity));"
    "    const covers = vw > 0 && vh > 0 && rect.width > 0 && rect.height > 0 &&"
    "      rect.left <= vw * 0.05 && rect.top <= vh * 0.05 &&"
    "      rect.right >= vw * 0.95 && rect.bottom >= vh * 0.95;"
    "    const zIndex = Number.parseFloat(style.zIndex);"
    "    const canBlockInteraction = covers && ['fixed', 'sticky'].includes(style.position) &&"
    "      Number.isFinite(zIndex) && zIndex >= 10 && style.display !== 'none' &&"
    "      style.visibility !== 'hidden' && style.pointerEvents !== 'none' && opacity > 0.05;"
    f"    if (canBlockInteraction && interceptsOutsideControl(source)) clone.setAttribute('{_RENDERED_INTERCEPTS_OUTSIDE_CONTROL_ATTR}', 'true');"
    "    if (covers) {"
    "      clone.style.setProperty('inset', '0px');"
    "      clone.style.setProperty('width', '100vw');"
    "      clone.style.setProperty('height', '100vh');"
    "    } else {"
    "      clone.style.setProperty('inset', 'auto');"
    "      clone.style.setProperty('top', String(rect.top) + 'px');"
    "      clone.style.setProperty('right', 'auto');"
    "      clone.style.setProperty('bottom', 'auto');"
    "      clone.style.setProperty('left', String(rect.left) + 'px');"
    "    }"
    "  };"
    "  const computedVisibility = new Map();"
    "  for (let i = 0; aligned && i < sourceNodes.length; i++) {"
    "    const source = sourceNodes[i]; const clone = cloneNodes[i];"
    "    let style; try { style = window.getComputedStyle(source); } catch (e) { continue; }"
    "    const parentVisibility = computedVisibility.get(source.parentElement) || '';"
    "    computedVisibility.set(source, style.visibility);"
    "    if (style.visibility === 'hidden' || parentVisibility === 'hidden') stampVisibility(source, clone);"
    "    const attr = (name) => String(source.getAttribute(name) || '');"
    "    const identity = [source.tagName, attr('id'), attr('class'), attr('role'), attr('aria-label'),"
    "      attr('title'), attr('data-testid'), attr('data-test'), attr('data-dismiss')].join(' ').toLowerCase();"
    "    const semanticallyModal = modalRoles.includes(attr('role').trim().toLowerCase()) ||"
    "      attr('aria-modal').trim().toLowerCase() === 'true' || modalPatterns.some((p) => identity.includes(p));"
    "    if (!['fixed', 'sticky'].includes(style.position) && !semanticallyModal) continue;"
    "    stamp(source, clone, true);"
    "    for (let ancestor = source.parentElement; ancestor; ancestor = ancestor.parentElement) {"
    "      stampVisibility(ancestor, cloneBySource.get(ancestor));"
    "    }"
    "    for (const control of source.querySelectorAll('button,a,input,[role=\"button\" i]')) {"
    "      stamp(control, cloneBySource.get(control), false);"
    "    }"
    "  }"
    "  c.querySelectorAll('script,style,noscript,svg,template,iframe,canvas,link').forEach(n => n.remove());"
    "  const w = document.createTreeWalker(c, NodeFilter.SHOW_COMMENT, null);"
    "  const comments = []; while (w.nextNode()) comments.push(w.currentNode); comments.forEach(n => n.remove());"
    "  const h = c.outerHTML.replace(/>\\s+</g, '><').replace(/\\s{2,}/g, ' ');"
    f"  return h.length > {COMPOSITION_STRIPPED_HTML_MAX_CHARS} ? "
    f"h.slice(0, {COMPOSITION_STRIPPED_HTML_MAX_CHARS}) : h;"
    "})()"
)


_JS_TEXT_HELPER = "const text = (v) => String(v == null ? '' : v).replace(/\\s+/g, ' ').trim();"

_JS_IS_EDITABLE_HELPER = (
    "const isEditable = (node) => {"
    "  const tag = (node.tagName || '').toLowerCase();"
    "  if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;"
    "  return node.isContentEditable === true;"
    "};"
)

_JS_IMPLICIT_ROLE_HELPER = (
    "const implicitRole = (node) => {"
    "  const tag = (node.tagName || '').toLowerCase();"
    "  const type = (node.getAttribute('type') || '').toLowerCase();"
    "  if (tag === 'a' && node.hasAttribute('href')) return 'link';"
    "  if (tag === 'button') return 'button';"
    "  if (tag === 'select') return 'combobox';"
    "  if (tag === 'textarea') return 'textbox';"
    "  if (tag === 'input') {"
    "    if (['button', 'submit', 'reset'].includes(type)) return 'button';"
    "    if (type === 'checkbox') return 'checkbox';"
    "    if (type === 'radio') return 'radio';"
    "    if (['text', 'search', 'email', 'tel', 'url', 'password', ''].includes(type)) return 'textbox';"
    "  }"
    "  if (/^h[1-6]$/.test(tag)) return 'heading';"
    "  return '';"
    "};"
)

# ARIA roles whose accessible name is computed from the element's own text content (ARIA name-from-content).
# Editable roles (textbox/combobox/searchbox/spinbutton/listbox) are deliberately absent so a typed-into
# control never leaks its value as an accessible name.
_JS_NAME_FROM_CONTENT_ROLES = (
    "const nameFromContentRoles = new Set(["
    "'button', 'link', 'checkbox', 'radio', 'heading', 'tab', 'menuitem', "
    "'menuitemcheckbox', 'menuitemradio', 'option', 'switch', 'treeitem', "
    "'cell', 'gridcell', 'columnheader', 'rowheader', 'row', 'tooltip'"
    "]);"
)

# Matches Playwright only for the shapes the tap test pins: hidden descendants skipped, non-inline word breaks,
# aria-label/aria-labelledby before content, hidden references read whole, ids resolved in the element's own document
# or shadow root, and no element read twice per name.
_JS_CONTENT_TEXT_HELPER = (
    "const hiddenForName = (el, style = getComputedStyle(el)) => "
    "  el.getAttribute('aria-hidden') === 'true' || style.display === 'none' || style.visibility !== 'visible';"
    "const contentText = (root, inRef, seen) => {"
    "  const parts = [];"
    "  const walk = (node) => {"
    "    for (const child of node.childNodes) {"
    "      if (child.nodeType === 3) { parts.push(child.nodeValue); continue; }"
    "      if (child.nodeType !== 1 || seen.has(child)) continue;"
    "      seen.add(child);"
    "      const style = getComputedStyle(child);"
    "      const boundary = child.tagName === 'BR' || style.display !== 'inline';"
    "      if (boundary) parts.push(' ');"
    "      if (!hiddenForName(child, style)) {"
    "        const refs = inRef ? '' : refsText(child, seen);"
    "        const label = refs || text(child.getAttribute('aria-label'));"
    "        if (label) parts.push(label); else walk(child);"
    "      }"
    "      if (boundary) parts.push(' ');"
    "    }"
    "  };"
    "  walk(root);"
    "  return text(parts.join(''));"
    "};"
    "const refText = (el, seen) => {"
    "  seen.add(el);"
    "  const aria = text(el.getAttribute('aria-label'));"
    "  if (aria) return aria;"
    "  for (let n = el; n; n = n.parentElement) { if (hiddenForName(n)) return text(el.textContent); }"
    "  return contentText(el, true, seen);"
    "};"
    "const idRoot = (el) => { const root = el.getRootNode ? el.getRootNode() : null;"
    "  return root && root.getElementById ? root : document; };"
    "const labelledByRefs = (el) => (el.getAttribute('aria-labelledby') || '').split(/\\s+/)"
    "  .map((id) => id && idRoot(el).getElementById(id)).filter(Boolean);"
    "const forLabel = (el) => {"
    "  const id = el.getAttribute('id');"
    "  if (!id) return null;"
    "  try { return idRoot(el).querySelector('label[for=\"' + (window.CSS && CSS.escape ? CSS.escape(id) : id) + '\"]'); }"
    "  catch (e) { return null; }"
    "};"
    "const refsText = (el, seen) => text(labelledByRefs(el)"
    "  .map((ref) => !seen.has(ref) ? refText(ref, seen) : '').filter(Boolean).join(' '));"
)

_JS_ACCESSIBLE_NAME_HELPER = (
    _JS_CONTENT_TEXT_HELPER + "const accessibleName = (node, role) => {"
    "  const aria = text(node.getAttribute('aria-label'));"
    "  if (aria) return aria;"
    "  const seen = new Set([node]);"
    "  const labelled = refsText(node, seen);"
    "  if (labelled) return labelled;"
    "  const lab = forLabel(node);"
    "  if (lab) { const t = refText(lab, seen); if (t) return t; }"
    "  const parentLabel = node.closest ? node.closest('label') : null;"
    "  if (parentLabel) { const t = refText(parentLabel, seen); if (t) return t; }"
    "  const title = text(node.getAttribute('title'));"
    "  if (title) return title;"
    "  const placeholder = text(node.getAttribute('placeholder'));"
    "  if (placeholder) return placeholder;"
    "  if (role && nameFromContentRoles.has(role) && !isEditable(node)) {"
    "    const content = contentText(node, false, seen);"
    "    if (content) return content;"
    "  }"
    "  return '';"
    "};"
)


# Given a CSS selector, return the element's ARIA role and accessible name so the code-block
# synthesizer has a get_by_role fallback anchor for a positional/unstable captured selector. The name
# follows the ARIA algorithm: label sources first, then name-from-content for content-named roles only.
def scout_accessible_role_name_expression(css_selector: str) -> str:
    sel = json.dumps(css_selector)
    return (
        "(() => {"
        f"  const el = document.querySelector({sel});"
        "  if (!el) return null;"
        f"  {_JS_TEXT_HELPER}"
        f"  {_JS_IS_EDITABLE_HELPER}"
        f"  {_JS_IMPLICIT_ROLE_HELPER}"
        f"  {_JS_NAME_FROM_CONTENT_ROLES}"
        f"  {_JS_ACCESSIBLE_NAME_HELPER}"
        "  const role = text(el.getAttribute('role')) || implicitRole(el);"
        "  return { role: role, accessible_name: accessibleName(el, role) };"
        "})()"
    )


# Live count of elements a CSS selector resolves to right now. An invalid selector returns -1 so the
# caller can tell "matched nothing" (0) apart from "could not evaluate" (-1).
def selector_match_count_expression(css_selector: str) -> str:
    sel = json.dumps(css_selector)
    return f"(() => {{  try {{ return document.querySelectorAll({sel}).length; }}  catch (e) {{ return -1; }}}})()"


_JS_SELECTOR_CANDIDATES_HELPER = (
    "const collectCandidates = (el, requested) => {"
    "  const esc = (v) => window.CSS && CSS.escape ? CSS.escape(String(v)) : String(v);"
    "  const attr = (n, k) => n && n.getAttribute ? String(n.getAttribute(k) || '') : '';"
    "  const tag = (el.tagName || '*').toLowerCase();"
    "  const candidates = [];"
    "  const add = (selector, source) => {"
    "    if (!selector || candidates.some((item) => item.selector === selector)) return;"
    "    let matches = []; try { matches = Array.from(document.querySelectorAll(selector)); } catch (e) { return; }"
    "    if (matches.includes(el)) candidates.push({selector: selector, source: source, match_count: matches.length});"
    "  };"
    "  add(requested, 'requested');"
    "  const id = attr(el, 'id'); if (id) add('#' + esc(id), 'id');"
    "  const dataAction = attr(el, 'data-action'); if (dataAction) add(tag + '[data-action=\"' + dataAction.replaceAll('\\\\', '\\\\\\\\').replaceAll('\"', '\\\"') + '\"]', 'data_action');"
    "  const name = attr(el, 'name'); if (name) add(tag + '[name=\"' + name.replaceAll('\\\\', '\\\\\\\\').replaceAll('\"', '\\\"') + '\"]', 'name');"
    "  const aria = attr(el, 'aria-label'); if (aria) add(tag + '[aria-label=\"' + aria.replaceAll('\\\\', '\\\\\\\\').replaceAll('\"', '\\\"') + '\"]', 'aria_label');"
    "  const type = attr(el, 'type'); if (type) add(tag + '[type=\"' + type.replaceAll('\\\\', '\\\\\\\\').replaceAll('\"', '\\\"') + '\"]', 'type');"
    "  const classes = Array.from(el.classList || []).filter(Boolean);"
    "  if (classes.length) add(tag + classes.map((value) => '.' + esc(value)).join(''), 'class_list');"
    "  add(tag, 'tag');"
    "  return candidates;"
    "};"
)

_JS_SCOUT_PRE_ACTION_PACKET = (
    "function scoutPreActionPacket(el, requested, parsedRole, parsedName, maxScanElements) {"
    "  let roleName = parsedRole || parsedName ? { role: parsedRole, accessible_name: parsedName } : null;"
    "  if (!roleName && el) {"
    "    try {"
    "      const r = text(el.getAttribute('role')) || implicitRole(el);"
    "      const n = accessibleName(el, r);"
    "      if (r || n) roleName = { role: r, accessible_name: n };"
    "    } catch (e) { roleName = null; }"
    "  }"
    "  const targetRole = roleName ? roleName.role : '';"
    "  const targetName = roleName ? roleName.accessible_name : '';"
    "  let roleNameMatchCount = -1;"
    "  if (targetRole && targetName &&"
    "      (maxScanElements == null || document.getElementsByTagName('*').length <= maxScanElements)) {"
    "    try {"
    "      let count = 0;"
    "      for (const node of document.querySelectorAll('*')) {"
    "        const r = text(node.getAttribute('role')) || implicitRole(node);"
    "        if (r !== targetRole) continue;"
    "        if (accessibleName(node, r) === targetName) count++;"
    "      }"
    "      roleNameMatchCount = count;"
    "    } catch (e) { roleNameMatchCount = -1; }"
    "  }"
    "  let selectorMatchCount = -1;"
    "  try { selectorMatchCount = document.querySelectorAll(requested).length; }"
    "  catch (e) { selectorMatchCount = -1; }"
    "  let candidates = [];"
    "  try { candidates = el ? collectCandidates(el, requested) : []; } catch (e) { candidates = []; }"
    "  return { role_name: roleName, role_name_match_count: roleNameMatchCount,"
    "    selector_match_count: selectorMatchCount, selector_candidates: candidates };"
    "}"
)


def scout_pre_action_packet_js() -> str:
    return (
        _JS_TEXT_HELPER
        + _JS_IS_EDITABLE_HELPER
        + _JS_IMPLICIT_ROLE_HELPER
        + _JS_NAME_FROM_CONTENT_ROLES
        + _JS_ACCESSIBLE_NAME_HELPER
        + _JS_SELECTOR_CANDIDATES_HELPER
        + _JS_SCOUT_PRE_ACTION_PACKET
    )


def selector_candidates_expression(css_selector: str) -> str:
    """Return every bounded CSS identity observed for the selected source-page element.

    Candidate order is capture order only. The result does not rank, filter by uniqueness, or choose
    a replacement for the selector supplied by the model.
    """
    sel = json.dumps(css_selector)
    return (
        "(() => {"
        f"  const requested = {sel};"
        "  let el = null; try { el = document.querySelector(requested); } catch (e) { return []; }"
        "  if (!el) return [];"
        f"  {_JS_SELECTOR_CANDIDATES_HELPER}"
        "  return collectCandidates(el, requested);"
        "})()"
    )


def resolved_locator_selector_candidates_expression(requested_selector: str) -> str:
    """Collect CSS identities from the exact element Playwright resolved at match index zero."""
    requested = json.dumps(requested_selector)
    return (
        "(el) => {"
        f"  const requested = {requested};"
        f"  {_JS_SELECTOR_CANDIDATES_HELPER}"
        "  return collectCandidates(el, requested);"
        "}"
    )


# Each fact is computed in its own try so a failing sub-read leaves the others populated. Supplying
# role/name skips the element read, which is what lets a role-engine selector — not valid CSS — count.
def scout_pre_action_expression(css_selector: str, role: str | None = None, name: str | None = None) -> str:
    sel = json.dumps(css_selector)
    parsed_role = json.dumps(role or "")
    parsed_name = json.dumps(name or "")
    return (
        "(() => {"
        f"  {scout_pre_action_packet_js()}"
        f"  const requested = {sel};"
        f"  const parsedRole = {parsed_role};"
        f"  const parsedName = {parsed_name};"
        "  let el = null;"
        "  try { el = document.querySelector(requested); } catch (e) { el = null; }"
        "  return scoutPreActionPacket(el, requested, parsedRole, parsedName);"
        "})()"
    )


# Submit controls belonging to the form that contains a just-filled field. A login page often
# offers a federated button that is larger and earlier in the DOM than the form's own submit, so
# naming the filled form's submits keeps "how do I submit what I just filled" from being a guess.
def enclosing_form_submit_controls_expression(css_selector: str) -> str:
    sel = json.dumps(css_selector)
    return (
        "(() => {"
        "  try {"
        f"    {_JS_SELECTOR_CANDIDATES_HELPER}"
        f"    const el = document.querySelector({sel});"
        "    const form = el && el.closest ? el.closest('form') : null;"
        "    if (!form) return [];"
        "    const out = [];"
        "    for (const c of form.querySelectorAll('button, input[type=submit]')) {"
        "      if (out.length >= 5) break;"
        "      const aria = c.getAttribute('aria-label') || '';"
        "      const label = (String(c.textContent || '').replace(/\\s+/g, ' ').trim()"
        "        || aria || c.getAttribute('title') || c.getAttribute('value') || '').slice(0, 80);"
        "      out.push({ label: label, selector_candidates: collectCandidates(c, '') });"
        "    }"
        "    return out;"
        "  } catch (e) { return []; }"
        "})()"
    )


# Read only the readonly/disabled control-state booleans for a CSS or XPath selector; never reads the
# element's value. An unresolvable selector or non-CSS/XPath engine returns null (UNKNOWN editability).
def scout_control_state_expression(selector: str) -> str:
    sel = json.dumps(selector)
    return (
        "(() => {"
        f"  const sel = {sel};"
        "  let el = null;"
        "  try {"
        "    if (/^\\s*(xpath=|\\(?\\/)/.test(sel)) {"
        "      const x = sel.replace(/^\\s*xpath=/, '');"
        "      const r = document.evaluate(x, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null);"
        "      el = r ? r.singleNodeValue : null;"
        "    } else {"
        "      el = document.querySelector(sel);"
        "    }"
        "  } catch (e) { return null; }"
        "  if (!el) return null;"
        "  const attrOf = (k) => (el.getAttribute && el.getAttribute(k)) || '';"
        "  const readonly = el.readOnly === true || (el.hasAttribute && el.hasAttribute('readonly'))"
        "    || attrOf('aria-readonly').toLowerCase() === 'true';"
        "  const disabled = el.disabled === true || (el.hasAttribute && el.hasAttribute('disabled'))"
        "    || attrOf('aria-disabled').toLowerCase() === 'true';"
        "  return { readonly: !!readonly, disabled: !!disabled };"
        "})()"
    )


COMPOSITION_VISUAL_OBSTRUCTION_CANDIDATES_EXPRESSION = (
    "(() => {"
    "  const body = document.body; if (!body) return [];"
    "  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 0;"
    "  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;"
    "  const highZIndex = (value) => {"
    "    const numeric = Number.parseFloat(value);"
    "    return Number.isFinite(numeric) && numeric >= 10;"
    "  };"
    "  const visible = (style, rect) => ("
    "    style.display !== 'none' && style.visibility !== 'hidden' &&"
    "    Number.parseFloat(style.opacity || '1') > 0.05 && rect.width > 0 && rect.height > 0"
    "  );"
    "  const coversViewport = (rect) => ("
    "    viewportWidth > 0 && viewportHeight > 0 &&"
    "    rect.left <= viewportWidth * 0.05 && rect.top <= viewportHeight * 0.05 &&"
    "    rect.right >= viewportWidth * 0.95 && rect.bottom >= viewportHeight * 0.95"
    "  );"
    "  const hasControl = (element) => Array.from("
    "    element.querySelectorAll('button,a,input,[role=\"button\"]')"
    "  ).some((control) => {"
    "    const text = `${control.innerText || ''} ${control.value || ''} "
    "${control.getAttribute('aria-label') || ''}`.trim();"
    "    if (!text) return false;"
    "    const tag = control.tagName.toLowerCase();"
    "    const type = (control.getAttribute('type') || '').toLowerCase();"
    "    return tag !== 'input' || ['button', 'submit', 'reset'].includes(type);"
    "  });"
    "  const candidates = [];"
    "  for (const element of Array.from(body.querySelectorAll('*'))) {"
    "    if (candidates.length >= 5) break;"
    "    const style = window.getComputedStyle(element);"
    "    if (!['fixed', 'sticky'].includes(style.position)) continue;"
    "    if (!highZIndex(style.zIndex)) continue;"
    "    const rect = element.getBoundingClientRect();"
    "    if (!visible(style, rect) || !coversViewport(rect)) continue;"
    "    candidates.push({"
    "      source: 'computed_style',"
    "      position: style.position,"
    "      coverage: 'viewport',"
    "      has_visible_controls: hasControl(element),"
    "    });"
    "  }"
    "  return candidates;"
    "})()"
)

# Injected from composition_evidence so the JS matches the parser's caps/vocabulary (single source of truth).
_STRUCTURED_CONST_HEADER = (
    f"const ANTI_BOT_PATTERNS={json.dumps(list(_ANTI_BOT_PATTERNS))};"
    f"const MODAL_IDENTITY_PATTERNS={json.dumps(sorted(_MODAL_IDENTITY_PATTERNS))};"
    f"const MODAL_ROLE_VALUES={json.dumps(sorted(_MODAL_ROLE_VALUES))};"
    f"const RESULT_CONTAINER_HINTS={json.dumps(sorted(_RESULT_CONTAINER_HINTS))};"
    f"const OBSERVED_VALUE_TYPES=new Set({json.dumps(sorted(OBSERVED_VALUE_FIELD_TYPES))});"
    f"const OBSERVED_CHECKED_TYPES=new Set({json.dumps(sorted(OBSERVED_CHECKED_FIELD_TYPES))});"
    f"const MAX_FORMS={int(_MAX_FORMS)};"
    f"const MAX_FIELDS_PER_FORM={int(_MAX_FIELDS_PER_FORM)};"
    f"const MAX_SUBMIT_CONTROLS_PER_FORM={int(_MAX_SUBMIT_CONTROLS_PER_FORM)};"
    f"const MAX_NAVIGATION_TARGETS={int(_MAX_NAVIGATION_TARGETS)};"
    f"const MAX_RESULT_CONTAINERS={int(MAX_RESULT_CONTAINERS)};"
    f"const MAX_KEY_VALUE_RELATIONS={int(_MAX_KEY_VALUE_RELATIONS)};"
    f"const MAX_SELECTOR_CHARS={int(_MAX_SELECTOR_CHARS)};"
    f"const MAX_REVEAL_KEY_VALUE_RELATIONS={int(_MAX_REVEAL_KEY_VALUE_RELATIONS)};"
    f"const MAX_TABLE_HEADERS={int(_MAX_TABLE_HEADERS)};"
    f"const MAX_RESULT_SAMPLE_ROWS={int(_MAX_RESULT_SAMPLE_ROWS)};"
    f"const MAX_SELECT_OPTIONS={int(_MAX_SELECT_OPTIONS)};"
    f"const MAX_CHALLENGE_CONTROLS={int(_MAX_CHALLENGE_CONTROLS)};"
    f"const MAX_CLICKABLE_CONTROLS={int(_MAX_CLICKABLE_CONTROLS)};"
    f"const MAX_DISCLOSURE_CONTROL_ID_CHARS={int(_MAX_DISCLOSURE_CONTROL_ID_CHARS)};"
    f"const MAX_MODAL_OVERLAYS={int(_MAX_MODAL_OVERLAYS)};"
    f"const MAX_MODAL_DISMISS_CONTROLS={int(_MAX_MODAL_DISMISS_CONTROLS)};"
    f"const MAX_PAGE_OBSTRUCTIONS={int(_MAX_PAGE_OBSTRUCTIONS)};"
    f"const MAX_VISIBLE_CONTROLS={int(_MAX_VISIBLE_CONTROLS)};"
    f"const MAX_VISIBLE_TEXT_EXCERPT_CHARS={int(_MAX_VISIBLE_TEXT_EXCERPT_CHARS)};"
    f"const ANTI_BOT_SCAN_BYTES={int(_ANTI_BOT_SCAN_BYTES)};"
    + _JS_IMPLICIT_ROLE_HELPER
    + f"const STRUCTURED_EVIDENCE_MAX_CHARS={int(COMPOSITION_STRUCTURED_EVIDENCE_MAX_CHARS)};"
)

# Mirrors parse_composition_html's structural extraction; Python re-bounds the values to the exact caps.
_STRUCTURED_EVIDENCE_BODY = r"""
const lower = (v) => String(v == null ? '' : v).toLowerCase();
// Cap fields in-page so a giant element can't bloat the JSON past the size bound; Python re-bounds.
const FIELD_CAP = 2048;
const cap = (s) => (s.length > FIELD_CAP ? s.slice(0, FIELD_CAP) : s);
const attr = (el, k) => {
  const value = el && el.getAttribute ? el.getAttribute(k) : null;
  if (typeof value !== 'string') return '';
  const safe = (k === 'value' || k === 'placeholder') && isOtpInputValueSecret(el)
    ? otpSafeInputAttribute(el, k, value)
    : value;
  return cap(safe.trim());
};
const nodeText = (el) => { if (!el) return ''; return cap(String(el.textContent || '').replace(/\s+/g, ' ').trim()); };
  const readsAsOneLeaf = (el) => {
    if (!el || !el.children || !el.children.length) return true;
    let bearing = 0;
    const stack = Array.from(el.children);
    while (stack.length) {
      const cur = stack.pop();
      const kids = Array.from(cur.children || []);
      if (!kids.length) { if (nodeText(cur)) bearing += 1; }
      else { for (let i = 0; i < kids.length; i++) stack.push(kids[i]); }
      if (bearing > 1) return false;
    }
    return bearing <= 1;
  };
const classesFor = (el) => Array.from((el && el.classList) || []).map((c) => String(c).trim()).filter(Boolean);
const cssAttr = (v) => String(v).split('\\').join('\\\\').split('"').join('\\"');
const simpleIdent = (v) => { if (!v) return false; if (!/[A-Za-z_-]/.test(v[0])) return false; for (let i = 1; i < v.length; i++) { if (!/[A-Za-z0-9_-]/.test(v[i])) return false; } return true; };
const classSelector = (classes) => { const parts = []; for (const c of classes.slice(0, 3)) { parts.push(simpleIdent(c) ? '.' + c : '[class~="' + cssAttr(c) + '"]'); } return parts.join(''); };
const cssSelectorMatchCache = new Map();
const cssMatchesFor = (selector) => {
  if (cssSelectorMatchCache.has(selector)) return cssSelectorMatchCache.get(selector);
  let matches = null;
  try { matches = Array.from(document.querySelectorAll(selector)); } catch (e) { matches = null; }
  cssSelectorMatchCache.set(selector, matches);
  return matches;
};
// A selector's matches are counted once and each element's visibility is read once: a selector shared by N
// controls would otherwise rescan its N matches for every one of them.
const elementVisibilityCache = new WeakMap();
const visibleMatchCountCache = new WeakMap();
const matchVisible = (el) => {
  if (!elementVisibilityCache.has(el)) elementVisibilityCache.set(el, controlVisible(el));
  return elementVisibilityCache.get(el);
};
const visibleMatchCount = (matches) => {
  if (!visibleMatchCountCache.has(matches)) visibleMatchCountCache.set(matches, matches.filter(matchVisible).length);
  return visibleMatchCountCache.get(matches);
};
const resolvesUniquely = (sel, el) => {
  if (!sel) return false;
  const matches = cssMatchesFor(sel);
  return matches !== null && matches.length === 1 && matches[0] === el;
};
const TEXT_ANCHOR_MAX_HOPS = 4;
const TEXT_ANCHOR_MAX_LABELS = 4;
const TEXT_ANCHOR_MAX_LABEL_CHARS = 60;
const labelLike = (text) => text.length >= 2 && text.indexOf('{') < 0;
// Identity labels distinguish names from volatile page data; this never selects or orders a locator.
const valueLike = (text) => /\d/.test(text) && !/[A-Za-z]{3}/.test(text);
// Playwright resolves :has-text() itself and document.querySelectorAll throws on it, so the rung that
// emits a text anchor owns its own uniqueness check and the CSS filter must skip what it emitted.
// nodeText truncates at FIELD_CAP so one element cannot bloat the payload, but :has-text() reads the
// element's whole text. Matching on the capped copy would miss a same-shape competitor whose label sits
// past the cap and certify an anchor Playwright then resolves to two elements — so this compare, which
// feeds no payload, reads the full text.
// :has-text() reads rendered text and sees through open shadow roots, while querySelectorAll stops at
// the shadow boundary and textContent counts script bodies. Matching on the narrower view certifies an
// anchor Playwright then resolves to two elements, so this walks the same ground the engine will.
let openRootIndex = null;
const openRoots = () => {
  if (!openRootIndex) {
    openRootIndex = [document];
    const stack = [document];
    while (stack.length) {
      const root = stack.pop();
      let hosts; try { hosts = Array.from(root.querySelectorAll('*')); } catch (e) { hosts = []; }
      for (const host of hosts) {
        if (host.shadowRoot) { openRootIndex.push(host.shadowRoot); stack.push(host.shadowRoot); }
      }
    }
  }
  return openRootIndex;
};
const renderedText = (el) => {
  if (!el) return '';
  let parts = el.shadowRoot ? ' ' + String(el.shadowRoot.textContent || '') : '';
  let kids; try { kids = Array.from(el.querySelectorAll('*')); } catch (e) { kids = []; }
  for (const kid of kids) if (kid.shadowRoot) parts += ' ' + String(kid.shadowRoot.textContent || '');
  const own = String(el.textContent || '');
  let scripts; try { scripts = Array.from(el.querySelectorAll('script,style')); } catch (e) { scripts = []; }
  let text = own;
  // An empty separator splits per character, so join(' ') would double the text once per empty script or
  // style until the renderer itself crashes, which no try/catch here can catch.
  for (const dead of scripts) {
    const deadText = String(dead.textContent || '');
    if (deadText) text = text.split(deadText).join(' ');
  }
  return (text + parts).split(/\s+/).join(' ').trim();
};
const untruncatedText = renderedText;
const anchorMatches = (base, label) => {
  const needle = String(label).toLowerCase();
  const found = [];
  for (const root of openRoots()) {
    let nodes; try { nodes = Array.from(root.querySelectorAll(base)); } catch (e) { continue; }
    for (const node of nodes) if (renderedText(node).toLowerCase().indexOf(needle) >= 0) found.push(node);
  }
  return found;
};
const shapeSelector = (el) => (el.tagName || '*').toLowerCase() + classSelector(classesFor(el));
const anchorSelector = (base, label) => base + ':has-text("' + cssAttr(label) + '")';
// One document pass keyed by ancestor, so a page of candidate nodes costs a single walk rather than
// a subtree scan per node; only leaves within TEXT_ANCHOR_MAX_HOPS of an ancestor are reachable.
let anchorLeafIndex = null;
const anchorLeavesFor = (el) => {
  if (!anchorLeafIndex) {
    anchorLeafIndex = new Map();
    for (const leaf of document.querySelectorAll('*')) {
      if (leaf.children && leaf.children.length) continue;
      const leafText = nodeText(leaf);
      if (!leafText || leafText.length > TEXT_ANCHOR_MAX_LABEL_CHARS || !labelLike(leafText)) continue;
      let node = leaf.parentElement;
      for (let hops = 0; node && hops < TEXT_ANCHOR_MAX_HOPS; hops++, node = node.parentElement) {
        const bucket = anchorLeafIndex.get(node);
        // Every leaf is kept in document order so capture order is reproducible without choosing
        // which label representation should be authored.
        if (!bucket) { anchorLeafIndex.set(node, [{ el: leaf, text: leafText }]); continue; }
        bucket.push({ el: leaf, text: leafText });
      }
    }
  }
  return anchorLeafIndex.get(el) || [];
};
const textAnchorCandidateFor = (base, label, anchor, inner, el) => {
  const selector = anchorSelector(base, label) + (inner ? ' ' + inner : '');
  if (selector.length > MAX_SELECTOR_CHARS) return null;
  const anchors = anchorMatches(base, label);
  if (anchors.length !== 1 || anchors[0] !== anchor) return null;
  if (inner) {
    let within; try { within = Array.from(anchor.querySelectorAll(inner)); } catch (e) { return null; }
    if (within.length !== 1 || within[0] !== el) return null;
  }
  return { selector: selector, source: 'text_anchor', match_count: 1, visible_match_count: visibleMatchCount([el]) };
};
const textAnchorCandidatesFor = (el) => {
  const out = [];
  const ownText = nodeText(el);
  const shape = shapeSelector(el);
  // Capture the control's own text anchor and nearby text anchors without preferring one source.
  if (ownText && readsAsOneLeaf(el) && ownText.length <= TEXT_ANCHOR_MAX_LABEL_CHARS && labelLike(ownText)) {
    const candidate = textAnchorCandidateFor(shape, ownText, el, '', el);
    if (candidate) out.push(candidate);
  }
  let node = el;
  for (let hops = 0; node && node.tagName !== 'BODY' && node.tagName !== 'HTML' && hops <= TEXT_ANCHOR_MAX_HOPS; hops++, node = node.parentElement) {
    const base = shapeSelector(node);
    if (!base) continue;
    const inner = node === el ? '' : shape;
    const leaves = anchorLeavesFor(node).filter((leaf) => leaf.el !== el && leaf.text !== ownText);
    for (const leaf of leaves.slice(0, TEXT_ANCHOR_MAX_LABELS)) {
      const candidate = textAnchorCandidateFor(base, leaf.text, node, inner, el);
      if (candidate) out.push(candidate);
    }
  }
  return out;
};
// A wrong label is worse than none: it is the field a staleness check compares against, so every
// rung here must name THIS node. Own name first, then the explicit label[for] association, then the
// label-then-value shape, and only then the nearest labelling ancestor scoped to that ancestor's own
// children — an ancestor-wide querySelector returns the first label in the whole subtree, which on a
// flat form is a sibling field's label rather than this one's.
const NAMING_SELECTOR = 'label,h1,h2,h3,h4,[aria-label]';
const CONTROL_SELECTOR = 'input,select,textarea,button,[role="textbox"],[role="combobox"]';
const NAMED_BY_OWN_TEXT_ROLES = new Set(['button', 'link', 'menuitem', 'tab', 'option', 'checkbox', 'radio']);
const namingTextOf = (node) => attr(node, 'aria-label') || nodeText(node);
const labelContextFor = (el) => {
  const own = attr(el, 'aria-label');
  if (own) return own;
  const id = attr(el, 'id');
  if (id) {
    let associated = null;
    try { associated = document.querySelector('label[for="' + cssAttr(id) + '"]'); } catch (e) { associated = null; }
    if (associated) return namingTextOf(associated);
  }
  const wrapping = el.closest && el.closest('label');
  if (wrapping) {
    const text = nodeText(wrapping).split(nodeText(el)).join('').trim();
    if (text) return text;
  }
  if (readsAsOneLeaf(el)) {
    // A control's own text is its name, digits and all — a button reading "2024" is called 2024. A
    // passive node whose text is the datum ("9.42K") is not named by it, and echoing the value there
    // would make every refresh look like the element changed identity.
    const ownText = nodeText(el);
    const named = NAMED_BY_OWN_TEXT_ROLES.has(attr(el, 'role') || implicitRole(el));
    if (ownText && (named || !valueLike(ownText))) return ownText;
  }
  const inner = el.querySelector && el.querySelector(NAMING_SELECTOR);
  if (inner) return namingTextOf(inner);
  const first = el.firstElementChild;
  if (first && !(first.children || []).length && (el.children || []).length > 1) {
    const leading = nodeText(first);
    if (leading && !valueLike(leading)) return leading;
  }
  let node = el.parentElement;
  for (let hops = 0; node && hops < TEXT_ANCHOR_MAX_HOPS; hops++, node = node.parentElement) {
    // A label that sits beside a field names the field it precedes, so document order decides which
    // one is ours. Taking the first match instead would give every field on a flat form the first
    // field's label — a confident wrong name, which a staleness check trusts as readily as a right one.
    const kids = Array.from(node.children || []);
    const mine = kids.indexOf(kids.find((k) => k === el || k.contains(el)));
    const naming = kids.filter((k) => k !== el && !k.contains(el) && k.matches && k.matches(NAMING_SELECTOR));
    // A label names the control it sits next to, so another control standing between the two means the
    // label is that one's, not ours. Without this a lone trailing label is handed to every field above
    // it, and a leading label to every field below — a confident wrong name, which the check that reads
    // this field trusts exactly as readily as a right one.
    const controlBetween = (from, to) => kids
      .slice(Math.min(from, to) + 1, Math.max(from, to))
      .some((k) => k.matches && (k.matches(CONTROL_SELECTOR) || k.querySelector(CONTROL_SELECTOR)));
    const adjacent = naming.filter((k) => !controlBetween(kids.indexOf(k), mine));
    if (adjacent.length) {
      const preceding = adjacent.filter((k) => kids.indexOf(k) < mine);
      // Nothing precedes us and several could apply: no honest pick, so say nothing.
      if (!preceding.length && adjacent.length > 1) return '';
      return namingTextOf(preceding.length ? preceding[preceding.length - 1] : adjacent[0]);
    }
  }
  return '';
};
// The label is reported whole. It is what a later check compares an element against, and a prefix that
// reads like a name would make a truncation look like a rename; nodeText's own bound still applies.
const identityFor = (el) => ({
  tag: (el.tagName || '').toLowerCase(),
  role: attr(el, 'role') || implicitRole(el),
  label_context: labelContextFor(el),
});
const structuralPath = (el) => {
  const parts = [];
  let node = el;
  while (node && node.nodeType === 1 && parts.length < 8) {
    const tag = (node.tagName || '').toLowerCase();
    if (!tag || tag === 'html') break;
    const parent = node.parentElement;
    if (!parent) { parts.unshift(tag); break; }
    let idx = 1;
    for (let i = 0; i < parent.children.length; i++) {
      const sib = parent.children[i];
      if (sib === node) break;
      if (sib.tagName === node.tagName) idx++;
    }
    parts.unshift(tag + ':nth-of-type(' + idx + ')');
    const pid = attr(parent, 'id');
    if (pid && simpleIdent(pid)) { parts.unshift('#' + pid); break; }
    node = parent;
  }
  const full = parts.join(' > ');
  if (full.length <= MAX_SELECTOR_CHARS) return full;
  for (let start = 1; start < parts.length; start++) {
    const tail = parts.slice(start).join(' > ');
    if (tail.length <= MAX_SELECTOR_CHARS && resolvesUniquely(tail, el)) return tail;
  }
  return full;
};
// Candidate order is deterministic capture order only. Each candidate is verified to match this
// exact node and carries its observed cardinality; the acting model owns locator choice.
const selectorCandidateCache = new WeakMap();
const selectorCandidatesFor = (
  el,
  includeNonActionInputValue = true,
  includeActionValue = true,
  includeHref = true,
) => {
  const cacheKey = [includeNonActionInputValue, includeActionValue, includeHref].join(':');
  let cachedByOptions = selectorCandidateCache.get(el);
  if (cachedByOptions && cachedByOptions.has(cacheKey)) return cachedByOptions.get(cacheKey);
  const tag = (el.tagName || '*').toLowerCase();
  const type = lower(attr(el, 'type')).trim();
  const valueCanNameAction = tag !== 'input' || ['button', 'submit', 'reset', 'image'].includes(type);
  const candidates = [];
  // Same bound the parser applies, enforced before the payload is measured: an over-length selector is
  // dropped either way, so shipping it only spends the packet's size budget — and an oversized packet
  // is discarded whole, costing every other carrier on the page.
  const offer = (selector, source) => {
    if (!selector || selector.length > MAX_SELECTOR_CHARS) return;
    const matches = cssMatchesFor(selector);
    const candidate = { selector: selector, source: source, match_count: matches === null ? null : matches.length };
    if (matches !== null) candidate.visible_match_count = visibleMatchCount(matches);
    if (matches !== null && candidate.visible_match_count < matches.length) {
      candidate.first_match_visible = matchVisible(matches[0]);
    }
    candidates.push(candidate);
  };
  const id = attr(el, 'id');
  if (id) offer(simpleIdent(id) ? '#' + id : tag + '[id="' + cssAttr(id) + '"]', 'id');
  const name = attr(el, 'name');
  const value = (valueCanNameAction ? includeActionValue : includeNonActionInputValue) ? attr(el, 'value') : '';
  const dataAction = attr(el, 'data-action');
  if (dataAction) offer(tag + '[data-action="' + cssAttr(dataAction) + '"]', 'data_action');
  if (name && value) offer(tag + '[name="' + cssAttr(name) + '"][value="' + cssAttr(value) + '"]', 'name_value');
  const classes = classesFor(el); const cs = classSelector(classes);
  if (cs && value) offer(tag + cs + '[value="' + cssAttr(value) + '"]', 'class_value');
  if (name) offer(tag + '[name="' + cssAttr(name) + '"]', 'name');
  const ariaLabel = attr(el, 'aria-label');
  if (ariaLabel) offer(tag + '[aria-label="' + cssAttr(ariaLabel) + '"]', 'aria_label');
  const href = attr(el, 'href');
  if (tag === 'a' && href && includeHref) offer('a[href="' + cssAttr(href) + '"]', 'href');
  if (cs) offer(tag + cs, 'class');
  if (cs && type) offer(tag + cs + '[type="' + cssAttr(type) + '"]', 'class_type');
  for (const candidate of textAnchorCandidatesFor(el)) candidates.push(candidate);
  offer(structuralPath(el), 'structural');
  const seen = new Set();
  const offered = [];
  for (const candidate of candidates) {
    if (seen.has(candidate.selector)) continue;
    seen.add(candidate.selector);
    // querySelectorAll throws on :has-text(), so re-verifying a text anchor here would drop every one
    // it emitted; the rung already proved this selector resolves to this node alone.
    if (candidate.source === 'text_anchor') { offered.push(candidate); continue; }
    const matches = cssMatchesFor(candidate.selector);
    if (matches === null || !matches.includes(el)) continue;
    offered.push(candidate);
  }
  if (!cachedByOptions) {
    cachedByOptions = new Map();
    selectorCandidateCache.set(el, cachedByOptions);
  }
  cachedByOptions.set(cacheKey, offered);
  return offered;
};
// Playwright's :text-is() compares each run of an element's own text nodes, whitespace-normalized and
// case-sensitive, so CSS text-transform and descendant text never make a competitor match.
const ownTextRuns = (el) => {
  const runs = [];
  let run = '';
  for (let child = el.firstChild; child; child = child.nextSibling) {
    if (child.nodeType === 3) { run += child.nodeValue || ''; continue; }
    if (run) runs.push(run);
    run = '';
  }
  if (run) runs.push(run);
  return runs.map((text) => text.split('​').join('').trim().split(/\s+/).join(' '));
};
const composedParent = (node) => node.parentElement || (node.parentNode && node.parentNode.host) || null;
// When the label's text also appears in a same-shape sibling (a table header repeating a card's label),
// the anchor names the label element itself, at the nearest ancestor holding both label and carrier.
const labelAnchorCandidateFor = (carrier, labelEl, label) => {
  if (!labelEl || labelEl === carrier || valueLike(label) || !ownTextRuns(labelEl).includes(label)) return null;
  let anchor = carrier;
  for (let hops = 0; !anchor.contains(labelEl); hops++) {
    if (hops >= TEXT_ANCHOR_MAX_HOPS || !anchor.parentElement || anchor.parentElement.tagName === 'BODY') return null;
    anchor = anchor.parentElement;
  }
  const base = shapeSelector(anchor);
  const inner = anchor === carrier ? '' : shapeSelector(carrier);
  // A label's classes are styling that can differ between the scouted frame and a run, so they are named only
  // where the bare tag would not leave this carrier as the single match.
  for (const labelShape of new Set([(labelEl.tagName || '*').toLowerCase(), shapeSelector(labelEl)])) {
    const selector = base + ':has(' + labelShape + ':text-is("' + cssAttr(label) + '"))' + (inner ? ' ' + inner : '');
    if (selector.length > MAX_SELECTOR_CHARS) continue;
    const anchors = new Set();
    for (const root of openRoots()) {
      let nodes; try { nodes = Array.from(root.querySelectorAll(labelShape)); } catch (e) { return null; }
      for (const node of nodes) {
        if (!ownTextRuns(node).includes(label)) continue;
        for (let up = composedParent(node); up; up = composedParent(up)) if (up.matches && up.matches(base)) anchors.add(up);
      }
    }
    let matched = Array.from(anchors);
    if (inner) {
      matched = [];
      for (const root of openRoots()) {
        let nodes; try { nodes = Array.from(root.querySelectorAll(inner)); } catch (e) { return null; }
        for (const node of nodes) {
          for (let up = composedParent(node); up; up = composedParent(up)) if (anchors.has(up)) { matched.push(node); break; }
        }
      }
    }
    if (matched.length === 1 && matched[0] === carrier) {
      return { selector: selector, source: 'text_anchor', match_count: 1, visible_match_count: visibleMatchCount([carrier]) };
    }
  }
  return null;
};
// A relation's key can provide one additional factual representation. It is appended after the
// generic capture so its presence does not reorder or privilege another source.
const relationCandidatesFor = (carrier, keyText, labelEl) => {
  const label = String(keyText || '').trim();
  const base = shapeSelector(carrier);
  const eligible = label && labelLike(label) && label.length <= TEXT_ANCHOR_MAX_LABEL_CHARS && base;
  const keyed = eligible
    ? textAnchorCandidateFor(base, label, carrier, '', carrier) || labelAnchorCandidateFor(carrier, labelEl, label)
    : null;
  const captured = selectorCandidatesFor(carrier);
  return keyed && !captured.some((candidate) => candidate.selector === keyed.selector)
    ? captured.concat([keyed])
    : captured;
};
// Internal CSS lookup used only to measure and join page facts. It is not a model-visible choice.
const selectorFor = (el, includeNonActionInputValue = true, includeActionValue = true, includeHref = true) => {
  const candidates = selectorCandidatesFor(el, includeNonActionInputValue, includeActionValue, includeHref).filter((item) => item.source !== 'text_anchor').map((item) => item.selector);
  for (let i = 0; i < candidates.length; i++) {
    if (resolvesUniquely(candidates[i], el)) return candidates[i];
  }
  return candidates.length ? candidates[0] : (el.tagName || '*').toLowerCase();
};
// A submit control with no text still has an identity in title/aria-label/alt (an icon-only
// "Sign in with Google" is the common shape). Reporting it as an empty string offers the model an
// anonymous control alongside the named one it actually wants.
const controlLabel = (el, includeNonActionInputValue = true, includeActionValue = true) => {
  const tag = (el.tagName || '').toLowerCase();
  const type = lower(attr(el, 'type')).trim();
  const valueCanNameAction = tag !== 'input' || ['button', 'submit', 'reset', 'image'].includes(type);
  const own = nodeText(el) || ((valueCanNameAction ? includeActionValue : includeNonActionInputValue) ? attr(el, 'value') : '');
  if (own) return own;
  const img = el.querySelector && el.querySelector('img[alt], [aria-label]');
  return (
    attr(el, 'aria-label') ||
    attr(el, 'title') ||
    attr(el, 'alt') ||
    (img ? attr(img, 'alt') || attr(img, 'aria-label') : '') ||
    ''
  );
};
// A filled value lives on the DOM property, not the attribute, and a password's value must never
// be reported at all. Without a non-secret filled signal the page looks unfilled after a credential
// fill, and the agent concludes the fill failed and hunts for another way to sign in.
const isFilled = (el) => {
  try {
    return typeof el.value === 'string' && el.value.length > 0;
  } catch (e) {
    return false;
  }
};
// Live DOM property state, which diverges from the markup attribute once the agent interacts.
const observedValue = (el) => {
  try {
    if (typeof el.value !== 'string') return '';
    const value = isOtpInputValueSecret(el) ? otpSafeInputAttribute(el, 'value', el.value) : el.value;
    return cap(value.trim());
  } catch (e) {
    return '';
  }
};
const observedChecked = (el) => {
  try {
    return el.checked === true;
  } catch (e) {
    return false;
  }
};
const FIELD_TAGS = new Set(['input', 'select', 'textarea', 'button']);
const adjacentText = (field) => {
  for (const dir of ['next', 'prev']) {
    let sib = dir === 'next' ? field.nextSibling : field.previousSibling;
    let count = 0;
    while (sib && count < 4) {
      const isEl = sib.nodeType === 1;
      const tag = isEl ? sib.tagName.toLowerCase() : '';
      if (isEl && FIELD_TAGS.has(tag)) break;
      const text = isEl ? nodeText(sib) : String(sib.textContent || '').trim();
      if (text) return text;
      sib = dir === 'next' ? sib.nextSibling : sib.previousSibling;
      count++;
    }
  }
  return '';
};
const parentTextLabel = (field) => {
  for (const tag of ['td', 'th', 'li', 'div', 'span']) {
    const p = field.closest ? field.closest(tag) : null;
    if (!p) continue;
    const text = nodeText(p);
    if (text.length > 0 && text.length <= 240) return text;
  }
  return '';
};
const fieldLabel = (field) => {
  const id = attr(field, 'id');
  if (id) {
    let lab = null;
    try { lab = document.querySelector('label[for="' + cssAttr(id) + '"]'); } catch (e) { lab = null; }
    if (lab) { const t = nodeText(lab); if (t) return t; }
  }
  const parentLabel = field.closest ? field.closest('label') : null;
  if (parentLabel) {
    const ft = nodeText(field);
    let t = nodeText(parentLabel);
    if (ft) t = t.split(ft).join('');
    t = t.trim();
    if (t) return t;
  }
  for (const v of [attr(field, 'aria-label'), adjacentText(field), parentTextLabel(field), attr(field, 'title'), attr(field, 'value')]) {
    if (v) return v;
  }
  return '';
};
const selectOptions = (el) => {
  const out = [];
  const opts = el.querySelectorAll('option');
  for (let i = 0; i < opts.length && out.length < MAX_SELECT_OPTIONS; i++) {
    out.push({ text: nodeText(opts[i]), value: attr(opts[i], 'value'), selected: opts[i].hasAttribute('selected'), observed_selected: opts[i].selected === true });
  }
  return out;
};
const controlDisabled = (el) => !!(el.hasAttribute('disabled') || lower(attr(el, 'aria-disabled')) === 'true' || lower(attr(el, 'data-disabled')) === 'true');
const controlReadonly = (el) => !!(el.readOnly === true || el.hasAttribute('readonly') || lower(attr(el, 'aria-readonly')) === 'true');
const modalIdentity = (el) => [
  (el.tagName || '').toLowerCase(), attr(el, 'id'), classesFor(el).join(' '), attr(el, 'role'),
  attr(el, 'aria-label'), attr(el, 'title'), attr(el, 'data-testid'), attr(el, 'data-test'), attr(el, 'data-dismiss'),
].join(' ').toLowerCase();
const isModalCandidate = (el) => {
  if (MODAL_ROLE_VALUES.includes(lower(attr(el, 'role')).trim())) return true;
  if (lower(attr(el, 'aria-modal')).trim() === 'true') return true;
  const ident = modalIdentity(el);
  return MODAL_IDENTITY_PATTERNS.some((p) => ident.includes(p));
};
const isHiddenModal = (el) => {
  let cur = el;
  while (cur && cur.nodeType === 1) {
    if (lower(attr(cur, 'aria-hidden')).trim() === 'true') return true;
    if (cur.hasAttribute && cur.hasAttribute('hidden')) return true;
    const style = lower(attr(cur, 'style')).split(' ').join('');
    if (style.includes('display:none') || (cur === el && style.includes('visibility:hidden'))) return true;
    let computed; try { computed = window.getComputedStyle(cur); } catch (e) { return true; }
    // visibility is inherited but may be explicitly restored by a descendant. The protected node's
    // computed value already includes that cascade; an ancestor's value alone is not a blocker.
    if (computed.display === 'none' || (cur === el && computed.visibility === 'hidden')) return true;
    if (cur === el) {
      const rect = cur.getBoundingClientRect();
      if (!(rect.width > 0 && rect.height > 0)) return true;
    }
    cur = cur.parentElement;
  }
  return false;
};
const controlVisible = (node) => {
  if (!node || !node.getBoundingClientRect) return false;
  let style; try { style = window.getComputedStyle(node); } catch (e) { return false; }
  const rect = node.getBoundingClientRect();
  // Match Playwright for form-control readiness: opacity alone does not make a control hidden.
  return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
};
// What a pointer aimed at the control's centre lands on, read without scrolling. A centre that is
// outside the viewport or clipped by an ancestor cannot be hit-tested, so it reports not_measured.
const pointerAtCenterFacts = (node) => {
  const rect = node.getBoundingClientRect();
  const x = rect.left + rect.width / 2;
  const y = rect.top + rect.height / 2;
  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 0;
  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
  if (x < 0 || y < 0 || x >= viewportWidth || y >= viewportHeight) return { pointer_at_center: 'not_measured' };
  let stack; try { stack = document.elementsFromPoint(x, y); } catch (e) { return { pointer_at_center: 'not_measured' }; }
  if (!stack.length) return { pointer_at_center: 'not_measured' };
  if (stack[0] === node || node.contains(stack[0])) return { pointer_at_center: 'reaches_control' };
  // Cut to the parser's bound here, so a long label on a layer over many controls cannot fill the capture.
  const elementAtCenter = identityFor(stack[0]);
  elementAtCenter.label_context = elementAtCenter.label_context.slice(0, 120);
  const reachesOtherElement = { pointer_at_center: 'reaches_other_element', element_at_center: elementAtCenter };
  if (stack.includes(node)) return reachesOtherElement;
  // A control that ignores pointer events is never in the stack: the pointer lands on whatever is under it.
  let pointerEvents = ''; try { pointerEvents = window.getComputedStyle(node).pointerEvents; } catch (e) { pointerEvents = ''; }
  if (pointerEvents === 'none') return reachesOtherElement;
  // So does one hit-testing skips (a 1px control under `clip`, an inert subtree), unless an ancestor clips it at its
  // padding box. The walk follows the flat tree into shadow trees and stops below body, whose clip is the viewport.
  const flatParent = (el) => el.assignedSlot || el.parentElement || (el.parentNode && el.parentNode.host) || null;
  for (let cur = flatParent(node); cur && cur !== document.body && cur !== document.documentElement; cur = flatParent(cur)) {
    let style; try { style = window.getComputedStyle(cur); } catch (e) { return { pointer_at_center: 'not_measured' }; }
    if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
    const box = cur.getBoundingClientRect();
    const left = box.left + cur.clientLeft;
    const top = box.top + cur.clientTop;
    if (x < left || x >= left + cur.clientWidth || y < top || y >= top + cur.clientHeight) return { pointer_at_center: 'not_measured' };
  }
  return reachesOtherElement;
};
const layerControlActionable = (control) => {
  const tag = (control.tagName || '').toLowerCase();
  const role = lower(attr(control, 'role')).trim();
  const type = lower(attr(control, 'type')).trim();
  if (!['button', 'a', 'input'].includes(tag) && role !== 'button') return false;
  if (tag === 'input' && !['button', 'submit', 'reset', 'image'].includes(type)) return false;
  if (controlDisabled(control) || isHiddenModal(control) || !controlVisible(control)) return false;
  let style; try { style = window.getComputedStyle(control); } catch (e) { return false; }
  return style.pointerEvents !== 'none';
};
const layerControlHasActionableEvidence = (control) => {
  if (!layerControlActionable(control)) return false;
  const text = controlLabel(control, false, false);
  if (!(text || attr(control, 'aria-label') || attr(control, 'title'))) return false;
  return !!selectorFor(control, false, false, false) && selectorCandidatesFor(control, false, false, false).length > 0 && !!identityFor(control);
};
const firstActionableLayerControl = (node) =>
  Array.from(node.querySelectorAll('button,a,input,[role="button" i]')).find((control) => layerControlHasActionableEvidence(control)) || null;
const interceptsOutsideControl = (root) => {
  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 0;
  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
  for (const control of document.querySelectorAll('button,a,input,select,textarea,[role="button" i]')) {
    if (root.contains(control) || !controlVisible(control)) continue;
    const rect = control.getBoundingClientRect();
    if (rect.right <= 0 || rect.bottom <= 0 || rect.left >= viewportWidth || rect.top >= viewportHeight) continue;
    const x = Math.max(0, Math.min(viewportWidth - 1, rect.left + rect.width / 2));
    const y = Math.max(0, Math.min(viewportHeight - 1, rect.top + rect.height / 2));
    const top = document.elementFromPoint(x, y);
    if (top && root.contains(top)) return true;
  }
  return false;
};
const effectiveOpacity = (node) => {
  let opacity = 1;
  for (let current = node; current && current.nodeType === 1; current = current.parentElement) {
    let style; try { style = window.getComputedStyle(current); } catch (e) { return 0; }
    const value = Number.parseFloat(style.opacity || '1');
    if (!Number.isFinite(value)) return 0;
    opacity *= value;
  }
  return opacity;
};
const isInteractionBlockingLayerCandidate = (node) => {
  let style; try { style = window.getComputedStyle(node); } catch (e) { return false; }
  if (!['fixed', 'sticky'].includes(style.position)) return false;
  const zIndex = Number.parseFloat(style.zIndex);
  if (!Number.isFinite(zIndex) || zIndex < 10) return false;
  const opacity = effectiveOpacity(node);
  if (style.display === 'none' || style.visibility === 'hidden' || style.pointerEvents === 'none') return false;
  if (!Number.isFinite(opacity) || opacity <= 0.05) return false;
  const rect = node.getBoundingClientRect();
  const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 0;
  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
  if (!(viewportWidth > 0 && viewportHeight > 0 && rect.width > 0 && rect.height > 0)) return false;
  if (!(rect.left <= viewportWidth * 0.05 && rect.top <= viewportHeight * 0.05 && rect.right >= viewportWidth * 0.95 && rect.bottom >= viewportHeight * 0.95)) return false;
  return interceptsOutsideControl(node) && firstActionableLayerControl(node) !== null;
};
const disclosureFacts = (el) => {
  const expanded = lower(attr(el, 'aria-expanded')).trim();
  if (expanded !== 'true' && expanded !== 'false') return {};
  const controls = attr(el, 'aria-controls').trim();
  const facts = { expanded: expanded === 'true' };
  if (!controls || controls.length > MAX_DISCLOSURE_CONTROL_ID_CHARS) return facts;
  facts.controls = controls;
  const controlledIds = controls.split(/\s+/).filter(Boolean);
  const regions = controlledIds.map((id) => document.getElementById(id));
  if (regions.length && regions.every(Boolean)) {
    facts.controlled_region_visible = regions.some((region) => controlVisible(region));
  }
  return facts;
};
const modalDismissControls = (node) => {
  const out = [];
  const seen = new Set();
  for (const c of node.querySelectorAll('button,a,input')) {
    if (out.length >= MAX_MODAL_DISMISS_CONTROLS) break;
    const selector = selectorFor(c, false);
    if (seen.has(selector)) continue;
    // Every control the dialog offers is reported. A keyword list cannot name every way a dialog
    // closes ("No, keep ...", an icon-only glyph), and filtering on one leaves the agent looking at
    // a modal it has no way to clear.
    const text = controlLabel(c, false);
    seen.add(selector);
    out.push({ tag: (c.tagName || '').toLowerCase(), text: text, aria_label: attr(c, 'aria-label'), title: attr(c, 'title'), selector: selector, selector_candidates: selectorCandidatesFor(c, false), identity: identityFor(c), type: attr(c, 'type') });
  }
  return out;
};
const interactionBlockingLayerControls = (node) => {
  const offered = Array.from(node.querySelectorAll('button,a,input,[role="button" i]')).filter((control) =>
    layerControlHasActionableEvidence(control));
  const visibleControls = offered.slice(0, MAX_VISIBLE_CONTROLS).map((c) => ({
    tag: (c.tagName || '').toLowerCase(),
    text: controlLabel(c, false, false),
    aria_label: attr(c, 'aria-label'),
    title: attr(c, 'title'),
    selector: selectorFor(c, false, false, false),
    selector_candidates: selectorCandidatesFor(c, false, false, false),
    identity: identityFor(c),
    type: attr(c, 'type'),
  }));
  return { visible_controls: visibleControls, visible_controls_omitted: Math.max(offered.length - MAX_VISIBLE_CONTROLS, 0) };
};

const all = document.querySelectorAll('*');
const SKIP_TAGS = new Set(['script', 'style', 'noscript']);

const forms = [];
for (const form of document.querySelectorAll('form')) {
  if (forms.length >= MAX_FORMS) break;
  const formVisible = controlVisible(form);
  const fields = [];
  const submitControls = [];
  for (const node of form.querySelectorAll('input,select,textarea,button')) {
    if (!controlVisible(node)) continue;
    const tag = (node.tagName || '').toLowerCase();
    const declaredType = lower(attr(node, 'type'));
    const fieldType = tag === 'button'
      ? (['button', 'reset', 'submit'].includes(declaredType) ? declaredType : 'submit')
      : (declaredType || tag || 'text');
    if (tag === 'input' && (fieldType === 'hidden' || fieldType === 'reset')) continue;
    if (tag === 'button' || fieldType === 'submit' || fieldType === 'button') {
      // The parser keeps only a form's first MAX_SUBMIT_CONTROLS_PER_FORM submit controls, so later ones are not hit-tested.
      submitControls.push(Object.assign({ text: controlLabel(node), name: attr(node, 'name'), id: attr(node, 'id'), value: attr(node, 'value'), class: classesFor(node), type: fieldType, disabled: controlDisabled(node), visible: controlVisible(node), selector: selectorFor(node), selector_candidates: selectorCandidatesFor(node), identity: identityFor(node) }, disclosureFacts(node), submitControls.length < MAX_SUBMIT_CONTROLS_PER_FORM ? pointerAtCenterFacts(node) : {}));
      continue;
    }
    if (fields.length >= MAX_FIELDS_PER_FORM) continue;
    const options = tag === 'select' ? selectOptions(node) : [];
    const field = { name: attr(node, 'name'), id: attr(node, 'id'), label: fieldLabel(node), type: fieldType, value: attr(node, 'value'), filled: isFilled(node), class: classesFor(node), placeholder: attr(node, 'placeholder'), required: !!(node.hasAttribute('required') || lower(attr(node, 'aria-required')) === 'true'), disabled: controlDisabled(node), readonly: controlReadonly(node), visible: controlVisible(node), checked: node.hasAttribute('checked'), options: options, selector: selectorFor(node), selector_candidates: selectorCandidatesFor(node), identity: identityFor(node) };
    Object.assign(field, pointerAtCenterFacts(node));
    // Unmasked observed state needs both a real <input> tag here and the reported attribute type at the
    // Python and replay re-gates; the pair is deliberately an AND so a page that declares
    // type="date" on a textarea mirroring a password acquires no observed value.
    const observedType = tag === 'input' ? lower(node.type) : '';
    if (isOtpInputValueSecret(node) || OBSERVED_VALUE_TYPES.has(observedType)) field.observed_value = observedValue(node);
    if (OBSERVED_CHECKED_TYPES.has(observedType)) field.observed_checked = observedChecked(node);
    if (tag === 'select') {
      field.option_count = node.querySelectorAll('option').length;
      field.options_omitted = field.option_count > options.length;
    }
    fields.push(field);
  }
  if (!formVisible && !fields.length && !submitControls.length) continue;
  forms.push({ id: attr(form, 'id'), name: attr(form, 'name'), action: attr(form, 'action'), method: attr(form, 'method'), fields: fields, submit_controls: submitControls });
}

const NAV_REGION_TAGS = ['header', 'nav', 'footer', 'main'];
// Outermost landmark, so a card <header> inside <main> counts as content: resolving to the
// nearest one splits nested landmarks into extra buckets and costs content its share.
const navRegionOf = (el) => {
  let region = 'other';
  for (let cur = el.parentElement; cur; cur = cur.parentElement) {
    const tagName = (cur.tagName || '').toLowerCase();
    if (NAV_REGION_TAGS.indexOf(tagName) !== -1) region = tagName;
  }
  return region;
};
const navEligibleLinks = [];
const navBuckets = new Map();
const baseHost = location.host.toLowerCase();
for (const link of document.querySelectorAll('a[href]')) {
  const rawHref = attr(link, 'href');
  if (!rawHref || rawHref.startsWith('#') || lower(rawHref).startsWith('javascript:')) continue;
  let resolved; try { resolved = new URL(rawHref, location.href).href; } catch (e) { continue; }
  let host; try { host = new URL(resolved).host.toLowerCase(); } catch (e) { continue; }
  if (!host || host !== baseHost) continue;
  const region = navRegionOf(link);
  const eligible = { link: link, href: resolved, region: region };
  if (!navBuckets.has(region)) navBuckets.set(region, []);
  navBuckets.get(region).push(eligible);
  navEligibleLinks.push(eligible);
}
// A site's global header can hold more links than the whole budget, so filling in document
// order spends every slot before the scan reaches page content. Take one per region per pass,
// and only when the budget actually has to cut.
const navSelected = [];
if (navEligibleLinks.length <= MAX_NAVIGATION_TARGETS) {
  for (const eligible of navEligibleLinks) navSelected.push(eligible);
} else {
  const navLists = Array.from(navBuckets.values());
  for (let depth = 0; navSelected.length < MAX_NAVIGATION_TARGETS; depth++) {
    let placed = false;
    for (const bucket of navLists) {
      if (navSelected.length >= MAX_NAVIGATION_TARGETS) break;
      if (depth < bucket.length) { navSelected.push(bucket[depth]); placed = true; }
    }
    if (!placed) break;
  }
}
const navTargets = [];
for (const picked of navSelected) {
  const link = picked.link;
  const entry = { text: nodeText(link), href: picked.href, region: picked.region, selector: selectorFor(link), selector_candidates: selectorCandidatesFor(link), identity: identityFor(link) };
  if (link.hasAttribute('download')) entry.has_download_attr = true;
  navTargets.push(entry);
}
const navigationTargetsTruncated = navEligibleLinks.length > navTargets.length;

const clickableSelector = (el) => {
  const tag = (el.tagName || '*').toLowerCase();
  const id = attr(el, 'id'); if (id) return '#' + id;
  const da = attr(el, 'data-action'); if (da) return tag + '[data-action="' + cssAttr(da) + '"]';
  const al = attr(el, 'aria-label'); if (al) return tag + '[aria-label="' + cssAttr(al) + '"]';
  const name = attr(el, 'name'); const value = attr(el, 'value');
  if (name && value) return tag + '[name="' + cssAttr(name) + '"][value="' + cssAttr(value) + '"]';
  const cs = classSelector(classesFor(el));
  if (cs) return tag + cs;
  return '';
};
const clickableText = (el) => nodeText(el) || attr(el, 'aria-label') || attr(el, 'value') || attr(el, 'title');
const elementVisible = (node) => {
  if (!node || !node.getBoundingClientRect) return false;
  let style; try { style = window.getComputedStyle(node); } catch (e) { return false; }
  const rect = node.getBoundingClientRect();
  return style.display !== 'none' && style.visibility !== 'hidden' && Number.parseFloat(style.opacity || '1') > 0.05 && rect.width > 0 && rect.height > 0;
};
const usedClickableSelectors = new Set();
for (const f of forms) for (const sc of (f.submit_controls || [])) if (sc.selector) usedClickableSelectors.add(sc.selector);
for (const n of navTargets) if (n.selector) usedClickableSelectors.add(n.selector);
const clickableControls = [];
const seenClickableText = new Set();
const seenTextlessSelectors = new Set();
const collectClickable = (el) => {
  const tag = (el.tagName || '').toLowerCase();
  if (SKIP_TAGS.has(tag)) return;
  if (!elementVisible(el)) return;
  if (el.closest && el.closest('form')) return;
  const text = clickableText(el);
  const selector = clickableSelector(el);
  let unique = false;
  if (selector) { try { unique = document.querySelectorAll(selector).length === 1; } catch (e) { unique = false; } }
  if (selector && unique && !usedClickableSelectors.has(selector)) {
    clickableControls.push(Object.assign({ text: text, selector: selector, selector_candidates: selectorCandidatesFor(el), identity: identityFor(el), tag: tag, disabled: controlDisabled(el), visible: true }, disclosureFacts(el)));
    usedClickableSelectors.add(selector);
    if (text) seenClickableText.add(text);
    return;
  }
  if (!text) {
    // Copies of a repeated textless control share one selector, so it is listed once and addressed by its candidates.
    if (!selector || seenTextlessSelectors.has(selector)) return;
    clickableControls.push(Object.assign({ text: '', tag: tag, selector_candidates: selectorCandidatesFor(el), identity: identityFor(el), disabled: controlDisabled(el), visible: true }, disclosureFacts(el)));
    seenTextlessSelectors.add(selector);
    return;
  }
  if (seenClickableText.has(text)) return;
  // No CSS selector singles this control out, which is the case the text rung exists for: reporting
  // the control with its text alone leaves the model nothing to address it by.
  clickableControls.push(Object.assign({ text: text, tag: tag, selector_candidates: selectorCandidatesFor(el), identity: identityFor(el), disabled: controlDisabled(el), visible: true }, disclosureFacts(el)));
  seenClickableText.add(text);
};
const CLICKABLE_ROLE_QUERY = 'button,[role="button" i],[data-action]';
for (const el of document.querySelectorAll(CLICKABLE_ROLE_QUERY)) {
  if (clickableControls.length >= MAX_CLICKABLE_CONTROLS) break;
  collectClickable(el);
}
for (const el of document.querySelectorAll('[tabindex]:not([tabindex^="-"])')) {
  if (clickableControls.length >= MAX_CLICKABLE_CONTROLS) break;
  if (el.matches(CLICKABLE_ROLE_QUERY) || clickableText(el)) continue;
  collectClickable(el);
}

const resultContainers = [];
let resultContainersTruncated = false;
const selectorMatchCount = (selector) => { if (!selector) return 0; const matches = cssMatchesFor(selector); return matches === null ? 0 : matches.length; };
const resultRowTextIsContent = (s) => {
  const text = lower(String(s || '').replace(/\s+/g, ' ').trim());
  return !!text && !['0 results', 'no matching records', 'no records found', 'no results', 'no results found', 'nothing found'].some((p) => text.includes(p));
};
const resultEntry = (node, tag) => {
  const selector = selectorFor(node);
  const entry = { tag: tag, id: attr(node, 'id'), selector: selector, selector_candidates: selectorCandidatesFor(node), identity: identityFor(node), selector_match_count: selectorMatchCount(selector), visible: elementVisible(node), is_table: tag === 'table' };
	  if (tag === 'table') {
	    let rows = Array.from(node.querySelectorAll(':scope > tbody > tr')).filter((r) => r.querySelector(':scope > td'));
	    if (!rows.length) rows = Array.from(node.querySelectorAll(':scope > tr')).filter((r) => r.querySelector(':scope > td'));
	    entry.row_count = rows.length;
	    entry.rows_truncated = rows.length > MAX_RESULT_SAMPLE_ROWS;
	    const headerNodes = Array.from(node.querySelectorAll(':scope > thead > tr > th'));
	    const headers = headerNodes.slice(0, MAX_TABLE_HEADERS).map((h, i) => ({ text: nodeText(h), column_index: i })).filter((h) => !!h.text);
	    if (headers.length) entry.headers = headers;
	    entry.span_free = !node.querySelector('th[colspan],th[rowspan],td[colspan],td[rowspan]');
	    entry.nested_table_free = !node.querySelector(':scope table');
	    entry.row_selector = selector ? selector + ' > tbody > tr' : '';
	    entry.rows = rows.slice(0, MAX_RESULT_SAMPLE_ROWS).map((row, rowIndex) => ({
	      row_index: rowIndex,
	      visible: elementVisible(row),
	      has_row_header: !!row.querySelector(':scope > th'),
	      cells: Array.from(row.querySelectorAll(':scope > th, :scope > td')).slice(0, MAX_TABLE_HEADERS).map((cell, columnIndex) => ({
	        column_index: columnIndex,
	        visible: elementVisible(cell),
	        has_text: !!nodeText(cell),
	        text: nodeText(cell),
	      })),
	    }));
	    const sampleRows = rows.map((r) => Array.from(r.children || []).map((c) => nodeText(c)).filter(Boolean).join(' ') || nodeText(r)).filter(resultRowTextIsContent).slice(0, MAX_RESULT_SAMPLE_ROWS);
	    if (sampleRows.length) entry.sample_rows = sampleRows;
	  } else {
	    const text = nodeText(node);
	    if (text) entry.text_excerpt = text;
	  }
	  return entry;
	};
	// Whole tokens, matching the parser twin: "arrow" contains "row", so a substring test hands every
	// slot of the bounded budget to an icon sprite sheet before the document reaches a real result.
	const matchesResultHint = (identity) => identity.split(/[^a-z0-9]+/).some((token) => !!token && RESULT_CONTAINER_HINTS.includes(token));
	for (const node of all) {
	  const tag = (node.tagName || '').toLowerCase();
	  if (SKIP_TAGS.has(tag)) continue;
	  const identity = (attr(node, 'id') + ' ' + classesFor(node).join(' ')).toLowerCase();
	  if (tag === 'table' || matchesResultHint(identity)) {
	    if (resultContainers.length >= MAX_RESULT_CONTAINERS) { resultContainersTruncated = true; break; }
	    resultContainers.push(resultEntry(node, tag));
	  }
	}

const keyValueRelations = [];
let keyValueRelationsTruncated = false;
// Counting continues past the cap even though recording stops: whether a captured label is unique
// on the page is what decides a bind, and stopping both turned "there is more" into "trust none".
const foldedKeyCounts = new Map();
const countFoldedKey = (text) => { const k = String(text || '').toLowerCase(); if (k) foldedKeyCounts.set(k, (foldedKeyCounts.get(k) || 0) + 1); };
const walkedValueCounts = new Map();
const countWalkedValue = (text) => { const v = String(text || ''); if (v) walkedValueCounts.set(v, (walkedValueCounts.get(v) || 0) + 1); };
const keyValueSkipTags = new Set(['body', 'form', 'html', 'table', 'tbody', 'thead', 'tr']);
const nonContentChildTags = new Set(['style', 'script', 'noscript', 'svg', 'template']);
const bareMagnitude = /^-?\$?\d{1,3}(?:[,\s]?\d{3})*(?:\.\d+)?[KMB]?$/i;
const insidePageChrome = (node) => !!(node.closest && node.closest('nav,aside,header,footer,[role=navigation],[role=menu],[role=menubar],[role=banner],[role=complementary]'));
const metricCardNodes = new Set();
const insideMetricCard = (node) => { let ancestor = node; while (ancestor) { if (metricCardNodes.has(ancestor)) return true; ancestor = ancestor.parentElement; } return false; };
// Mirror of _append_requested_target_relations: the labels the turn asked for are resolved before
// any shape pass, so a tile that nests its figure deeper is still read by its own label rather than
// skipped and replaced by whatever generic pair the page happens to offer.
const isLeafEl = (el) => !el.children || el.children.length === 0;
const withinEl = (el, ancestor) => { let c = el; while (c) { if (c === ancestor) return true; c = c.parentElement; } return false; };
const valueBesideLabel = (labelEl) => {
  let branch = labelEl;
  let ancestor = labelEl.parentElement;
  while (ancestor && ancestor.tagName !== 'BODY' && ancestor.tagName !== 'HTML') {
    const candidates = [];
    for (const leaf of Array.from(ancestor.querySelectorAll('*'))) {
      if (!isLeafEl(leaf) || withinEl(leaf, branch)) continue;
      if (bareMagnitude.test(nodeText(leaf))) candidates.push(leaf);
    }
    if (candidates.length > 1) return null;
    if (candidates.length === 1) {
      const valueLeaf = candidates[0];
      const carrier = valueLeaf.parentElement;
      if (!carrier) return null;
      const kids = Array.from(carrier.children || []);
      const childIndex = kids.indexOf(valueLeaf);
      if (childIndex < 0) return null;
      const labelText = nodeText(labelEl);
      let labelSelector = '';
      if (!kids.length || nodeText(kids[0]) !== labelText) {
        labelSelector = selectorFor(labelEl);
        if (!labelSelector || labelSelector.length > MAX_SELECTOR_CHARS || !resolvesUniquely(labelSelector, labelEl)) return null;
      }
      const sel = selectorFor(carrier);
      if (!sel || sel.length > MAX_SELECTOR_CHARS) return null;
      const matches = selectorMatchCount(sel);
      if (!matches) return null;
      let pos = -1;
      try { pos = Array.from(document.querySelectorAll(sel)).indexOf(carrier); } catch (e) { pos = -1; }
      if (pos < 0) return null;
      return { owner: ancestor, relation: { key_text: labelText, selector_candidates: relationCandidatesFor(carrier, labelText, labelEl), identity: identityFor(carrier), label_selector: labelSelector, value_text: nodeText(valueLeaf), container_selector: sel, container_match_count: matches, container_position: pos, value_child_index: childIndex, direct_child_count: kids.length, visible: true, value_visible: true } };
    }
    branch = ancestor;
    ancestor = ancestor.parentElement;
  }
  return null;
};
for (const target of REQUESTED_TARGETS) {
  const wanted = String(target || '').trim().toLowerCase();
  if (!wanted) continue;
  for (const node of all) {
    if (!isLeafEl(node) || !elementVisible(node) || insidePageChrome(node)) continue;
    if (nodeText(node).trim().toLowerCase() !== wanted) continue;
    const found = valueBesideLabel(node);
    if (!found) continue;
    countFoldedKey(found.relation.key_text);
    countWalkedValue(found.relation.value_text);
    keyValueRelations.push(found.relation);
    metricCardNodes.add(found.owner);
    break;
  }
}
// A value the same call's screenshot pass read addresses a tile its label cannot: the label repeats
// across hidden siblings, while exactly one visible leaf carries that magnitude.
const witnessedLabelNear = (valueLeaf) => {
  const wanted = new Set(REQUESTED_TARGETS.map((t) => String(t || '').trim().toLowerCase()).filter(Boolean));
  if (!wanted.size) return { text: '', owner: null, el: null };
  let branch = valueLeaf;
  let ancestor = valueLeaf.parentElement;
  while (ancestor && ancestor.tagName !== 'BODY' && ancestor.tagName !== 'HTML') {
    for (const leaf of Array.from(ancestor.querySelectorAll('*'))) {
      if (!isLeafEl(leaf) || withinEl(leaf, branch) || !elementVisible(leaf) || insidePageChrome(leaf)) continue;
      const text = nodeText(leaf);
      if (wanted.has(text.trim().toLowerCase())) return { text: text, owner: ancestor, el: leaf };
    }
    branch = ancestor;
    ancestor = ancestor.parentElement;
  }
  return { text: '', owner: null, el: null };
};
const witnessedValueRelation = (valueLeaf) => {
  const carrier = valueLeaf.parentElement;
  if (!carrier) return null;
  const kids = Array.from(carrier.children || []);
  const childIndex = kids.indexOf(valueLeaf);
  if (childIndex < 0) return null;
  const sel = selectorFor(carrier);
  if (!sel || sel.length > MAX_SELECTOR_CHARS) return null;
  const matches = selectorMatchCount(sel);
  if (!matches) return null;
  let pos = -1;
  try { pos = Array.from(document.querySelectorAll(sel)).indexOf(carrier); } catch (e) { pos = -1; }
  if (pos < 0) return null;
  const near = witnessedLabelNear(valueLeaf);
  return { owner: carrier, relation: { key_text: near.text, selector_candidates: relationCandidatesFor(carrier, near.text, near.el), identity: identityFor(carrier), label_selector: '', label_child_index: -1, value_text: nodeText(valueLeaf), container_selector: sel, container_match_count: matches, container_position: pos, value_child_index: childIndex, direct_child_count: kids.length, visible: true, value_visible: true } };
};
const witnessedWanted = new Set(WITNESSED_VALUES);
if (witnessedWanted.size) {
  const witnessedLeaves = new Map();
  for (const node of all) {
    if (!isLeafEl(node)) continue;
    const text = nodeText(node);
    if (!witnessedWanted.has(text)) continue;
    if (!elementVisible(node) || insidePageChrome(node) || insideMetricCard(node)) continue;
    const seen = witnessedLeaves.get(text);
    if (seen) seen.push(node);
    else witnessedLeaves.set(text, [node]);
  }
  for (const value of WITNESSED_VALUES) {
    if (keyValueRelations.length >= MAX_KEY_VALUE_RELATIONS) { keyValueRelationsTruncated = true; break; }
    const leaves = witnessedLeaves.get(value);
    if (!leaves || leaves.length !== 1) continue;
    const found = witnessedValueRelation(leaves[0]);
    if (!found) continue;
    countFoldedKey(found.relation.key_text);
    countWalkedValue(found.relation.value_text);
    keyValueRelations.push(found.relation);
    metricCardNodes.add(found.owner);
  }
}
for (const node of all) {
  const tag = (node.tagName || '').toLowerCase();
  if (keyValueSkipTags.has(tag) || !elementVisible(node) || insidePageChrome(node) || insideMetricCard(node)) continue;
  const children = Array.from(node.children || []);
  if (children.length < 2 || children.length > 6) continue;
  if (children.some((child) => nonContentChildTags.has((child.tagName || '').toLowerCase()))) continue;
  const leaves = [];
  let nestedOk = true;
  for (let index = 0; index < children.length; index++) {
    const child = children[index];
    const grand = Array.from(child.children || []);
    if (!grand.length) { const text = nodeText(child); if (text) leaves.push({ index: index, text: text, el: child, carrier: null, carrierIndex: 0, carrierCount: 0 }); continue; }
    if (grand.some((g) => !readsAsOneLeaf(g))) { nestedOk = false; break; }
    for (let gi = 0; gi < grand.length; gi++) { const text = nodeText(grand[gi]); if (text) leaves.push({ index: index, text: text, el: grand[gi], carrier: child, carrierIndex: gi, carrierCount: grand.length }); }
  }
  if (!nestedOk || !leaves.length || leaves.length > 8) continue;
  const magnitudeLeaves2 = leaves.filter((leaf) => bareMagnitude.test(leaf.text));
  if (magnitudeLeaves2.length !== 1) continue;
  const cardValueIndex = magnitudeLeaves2[0].index;
  const cardValueText = magnitudeLeaves2[0].text;
  // The compiled read takes a direct child's whole text, so the relation is anchored wherever the
  // figure is that child: the tile when the figure is a direct child, the row holding it when the
  // figure sits beside a comparison.
  let cardCarrier = node;
  let cardChildIndex = cardValueIndex;
  let cardChildCount = children.length;
  if (nodeText(children[cardValueIndex]) !== cardValueText) {
    const anchor = magnitudeLeaves2[0];
    if (!anchor.carrier) continue;
    cardCarrier = anchor.carrier;
    cardChildIndex = anchor.carrierIndex;
    cardChildCount = anchor.carrierCount;
  }
  const headingLeaves = leaves.filter((leaf) => leaf.index !== cardValueIndex && leaf.text.length <= 60 && labelLike(leaf.text) && !bareMagnitude.test(leaf.text));
  const headingChildIndex = headingLeaves.length ? headingLeaves[0].index : 0;
  if (!headingLeaves.length) continue;
  const cardSelector = selectorFor(cardCarrier);
  const cardMatches = selectorMatchCount(cardSelector);
  if (!cardMatches) continue;
  let cardPosition = -1;
  try { cardPosition = Array.from(document.querySelectorAll(cardSelector)).indexOf(cardCarrier); } catch (e) { cardPosition = -1; }
  if (cardPosition < 0) continue;
  countFoldedKey(headingLeaves[0].text);
  countWalkedValue(cardValueText);
  if (keyValueRelations.length >= MAX_KEY_VALUE_RELATIONS) { keyValueRelationsTruncated = true; continue; }
  keyValueRelations.push({ key_text: headingLeaves[0].text, selector_candidates: relationCandidatesFor(cardCarrier, headingLeaves[0].text, headingLeaves[0].el), identity: identityFor(cardCarrier), value_text: cardValueText, container_selector: cardSelector, container_match_count: cardMatches, container_position: cardPosition, value_child_index: cardChildIndex, label_child_index: (cardCarrier === node ? headingChildIndex : -1), direct_child_count: cardChildCount, visible: true, value_visible: true });
  metricCardNodes.add(node);
}
for (const node of all) {
  const tag = (node.tagName || '').toLowerCase();
  if (keyValueSkipTags.has(tag) || !elementVisible(node) || insidePageChrome(node) || insideMetricCard(node)) continue;
  const children = Array.from(node.children || []);
  if (children.length !== 2) continue;
  if (children[0].children && children[0].children.length > 0) continue;
  if (children.some((child) => nonContentChildTags.has((child.tagName || '').toLowerCase()))) continue;
  const keyText = nodeText(children[0]);
  const valueText = nodeText(children[1]);
  if (!keyText || keyText.length > 120 || !valueText || keyText === valueText || !labelLike(keyText)) continue;
  countFoldedKey(keyText);
  countWalkedValue(valueText);
  if (keyValueRelations.length >= MAX_KEY_VALUE_RELATIONS) { keyValueRelationsTruncated = true; continue; }
  const selector = selectorFor(node);
  const matches = selectorMatchCount(selector);
  if (!matches) continue;
  let position = -1;
  try { position = Array.from(document.querySelectorAll(selector)).indexOf(node); } catch (e) { position = -1; }
  if (position < 0) continue;
  keyValueRelations.push({ key_text: keyText, selector_candidates: relationCandidatesFor(node, keyText, children[0]), identity: identityFor(node), value_text: valueText, container_selector: selector, container_match_count: matches, container_position: position, value_child_index: 1, direct_child_count: children.length, visible: true, value_visible: elementVisible(children[1]) });
}

const revealHintTokens = (node) => (attr(node, 'id') + ' ' + classesFor(node).join(' ')).toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
const matchesResultHintToken = (node) => revealHintTokens(node).some((t) => RESULT_CONTAINER_HINTS.includes(t));
const revealHeadingTags = new Set(['h1', 'h2', 'h3', 'h4', 'h5', 'h6']);
let revealRelationCount = 0;
let revealRelationsTruncated = false;
for (const node of all) {
  const tag = (node.tagName || '').toLowerCase();
  if (keyValueSkipTags.has(tag) || !elementVisible(node) || insidePageChrome(node) || insideMetricCard(node)) continue;
  if (!matchesResultHintToken(node)) continue;
  const children = Array.from(node.children || []);
  if (children.length < 3 || children.length > 6) continue;
  if (children.some((c) => c.children && c.children.length > 0)) continue;
  const heading = children[0];
  if (!revealHeadingTags.has((heading.tagName || '').toLowerCase()) || !elementVisible(heading)) continue;
  const keyText = nodeText(heading);
  if (!keyText || keyText.length > 120) continue;
  const selector = selectorFor(node);
  const matches = selectorMatchCount(selector);
  if (!matches) continue;
  let position = -1;
  try { position = Array.from(document.querySelectorAll(selector)).indexOf(node); } catch (e) { position = -1; }
  if (position < 0) continue;
  const valueLeaves = [];
  for (let i = 1; i < children.length; i++) {
    const leaf = children[i];
    if (!elementVisible(leaf)) continue;
    const valueText = nodeText(leaf);
    if (!valueText || keyText === valueText) continue;
    valueLeaves.push({ index: i, valueText: valueText });
  }
  const magnitudeLeaves = valueLeaves.filter((leaf) => bareMagnitude.test(leaf.valueText));
  const designatedIndex = valueLeaves.length === 1 ? valueLeaves[0].index : (magnitudeLeaves.length === 1 ? magnitudeLeaves[0].index : null);
  let capped = false;
  // A leaf that claims no key text gets no label-keyed anchor: an anchor naming a label this
  // relation does not itself claim reads as though it identified this leaf's value.
  for (const leaf of valueLeaves) {
    if (keyValueRelations.length >= MAX_KEY_VALUE_RELATIONS || revealRelationCount >= MAX_REVEAL_KEY_VALUE_RELATIONS) { revealRelationsTruncated = true; capped = true; break; }
    keyValueRelations.push({ key_text: leaf.index === designatedIndex ? keyText : '', selector_candidates: relationCandidatesFor(node, leaf.index === designatedIndex ? keyText : '', heading), identity: identityFor(node), value_text: leaf.valueText, container_selector: selector, container_match_count: matches, container_position: position, value_child_index: leaf.index, direct_child_count: children.length, visible: true, value_visible: true });
    revealRelationCount++;
  }
  if (capped) break;
}

const challengeControls = [];
const seenChallenge = new Set();
const challengeIdentity = (node) => {
  const tag = (node.tagName || '').toLowerCase();
  return [tag, attr(node, 'id'), attr(node, 'name'), classesFor(node).join(' '), attr(node, 'src'), attr(node, 'type'), attr(node, 'data-sitekey'), attr(node, 'data-callback'), attr(node, 'data-expired-callback'), attr(node, 'data-error-callback'), attr(node, 'aria-label'), attr(node, 'title')].join(' ').toLowerCase();
};
const insideChallengeCarrier = (node) => {
  for (let ancestor = node.parentElement; ancestor; ancestor = ancestor.parentElement) {
    const identity = challengeIdentity(ancestor);
    if (ANTI_BOT_PATTERNS.some((p) => identity.includes(p))) return true;
  }
  return false;
};
for (const node of all) {
  if (challengeControls.length >= MAX_CHALLENGE_CONTROLS) break;
  if (!elementVisible(node)) continue;
  const tag = (node.tagName || '').toLowerCase();
  const identity = challengeIdentity(node);
  const interactiveDescendant = ['a', 'button', 'input', 'select', 'textarea'].includes(tag) && insideChallengeCarrier(node);
  if (!ANTI_BOT_PATTERNS.some((p) => identity.includes(p)) && !interactiveDescendant) continue;
  const selector = selectorFor(node);
  if (seenChallenge.has(selector)) continue;
  seenChallenge.add(selector);
  const entry = { tag: tag, id: attr(node, 'id'), name: attr(node, 'name'), class: classesFor(node), type: attr(node, 'type'), selector: selector, text: nodeText(node) || attr(node, 'value') || attr(node, 'aria-label'), checked: !!node.checked, disabled: controlDisabled(node) };
  for (const k of ['src', 'title', 'data-sitekey', 'data-callback', 'data-expired-callback', 'data-error-callback']) {
    const v = attr(node, k);
    if (v) entry[k.split('-').join('_')] = v;
  }
  entry.selector_candidates = selectorCandidatesFor(node);
  entry.identity = identityFor(node);
  challengeControls.push(entry);
}

const modalOverlays = [];
const seenModal = new Set();
for (const node of all) {
  if (modalOverlays.length >= MAX_MODAL_OVERLAYS) break;
  const tag = (node.tagName || '').toLowerCase();
  if (SKIP_TAGS.has(tag)) continue;
  if (!isModalCandidate(node)) continue;
  if (isHiddenModal(node)) continue;
  const selector = selectorFor(node);
  if (seenModal.has(selector)) continue;
  const role = attr(node, 'role');
  const ariaModal = lower(attr(node, 'aria-modal')).trim() === 'true';
  const dismiss = modalDismissControls(node);
  if (!(role || ariaModal || dismiss.length > 0)) continue;
  seenModal.add(selector);
  modalOverlays.push({ role: role, aria_modal: ariaModal, id: attr(node, 'id'), class: classesFor(node), selector: selector, selector_candidates: selectorCandidatesFor(node), identity: identityFor(node), text: nodeText(node), dismiss_controls: dismiss });
}

const interactionBlockingObstructions = [];
const seenInteractionBlocking = new Set();
for (const node of all) {
  if (interactionBlockingObstructions.length >= MAX_PAGE_OBSTRUCTIONS) break;
  const tag = (node.tagName || '').toLowerCase();
  if (SKIP_TAGS.has(tag) || isModalCandidate(node) || !isInteractionBlockingLayerCandidate(node)) continue;
  const selector = selectorFor(node, false, false, false);
  if (seenInteractionBlocking.has(selector)) continue;
  const controls = interactionBlockingLayerControls(node);
  if (!controls.visible_controls.length) continue;
  seenInteractionBlocking.add(selector);
  const obstruction = {
    kind: 'interaction_blocking_layer',
    source: 'dom_html',
    selector: selector,
    selector_candidates: selectorCandidatesFor(node, false, false, false),
    identity: identityFor(node),
    text: nodeText(node),
    intercepts_outside_control: true,
    underlying_page_blocked: true,
    visible_controls: controls.visible_controls,
  };
  if (controls.visible_controls_omitted > 0) obstruction.visible_controls_omitted = controls.visible_controls_omitted;
  interactionBlockingObstructions.push(obstruction);
}

const visualObstructionCandidates = [];
const vw = window.innerWidth || document.documentElement.clientWidth || 0;
const vh = window.innerHeight || document.documentElement.clientHeight || 0;
const highZ = (v) => { const n = Number.parseFloat(v); return Number.isFinite(n) && n >= 10; };
const obstructionVisible = (style, rect) => style.display !== 'none' && style.visibility !== 'hidden' && Number.parseFloat(style.opacity || '1') > 0.05 && rect.width > 0 && rect.height > 0;
const coversViewport = (rect) => vw > 0 && vh > 0 && rect.left <= vw * 0.05 && rect.top <= vh * 0.05 && rect.right >= vw * 0.95 && rect.bottom >= vh * 0.95;
const obstructionHasControl = (el) => Array.from(el.querySelectorAll('button,a,input,[role="button" i]')).some((c) => {
  const text = ((c.innerText || '') + ' ' + (c.value || '') + ' ' + (c.getAttribute('aria-label') || '')).trim();
  if (!text) return false;
  const t = c.tagName.toLowerCase();
  const ty = (c.getAttribute('type') || '').toLowerCase();
  return t !== 'input' || ['button', 'submit', 'reset'].includes(ty);
});
for (const el of all) {
  if (visualObstructionCandidates.length >= MAX_PAGE_OBSTRUCTIONS) break;
  const tag = (el.tagName || '').toLowerCase();
  if (SKIP_TAGS.has(tag)) continue;
  let style; try { style = window.getComputedStyle(el); } catch (e) { continue; }
  if (!['fixed', 'sticky'].includes(style.position)) continue;
  if (!highZ(style.zIndex)) continue;
  const rect = el.getBoundingClientRect();
  if (!obstructionVisible(style, rect) || !coversViewport(rect)) continue;
  visualObstructionCandidates.push({ source: 'computed_style', position: style.position, coverage: 'viewport', has_visible_controls: obstructionHasControl(el) });
}

const titleParts = [];
for (const t of ['title', 'h1']) {
  const el = document.querySelector(t);
  const txt = el ? nodeText(el) : '';
  if (txt && !titleParts.includes(txt)) titleParts.push(txt);
}
const pageTitle = titleParts.join(' ');
// Same scan window as the get_html path (body innerHTML); head-injected challenges are caught by challengeControls.
const scanHtml = document.body ? document.body.innerHTML : (document.documentElement ? document.documentElement.outerHTML : '');
const haystack = (pageTitle + '\n' + scanHtml.slice(0, ANTI_BOT_SCAN_BYTES)).toLowerCase();
const antiBotIndicators = ANTI_BOT_PATTERNS.filter((p) => haystack.includes(p));
const visibleText = document.body ? (document.body.innerText || '') : '';

const boundedStructuredEvidence = (payload) => {
  const pythonCharCount = (value) => Array.from(value).length;
  let serialized = JSON.stringify(payload);
  let serializedCharCount = pythonCharCount(serialized);
  if (serializedCharCount <= STRUCTURED_EVIDENCE_MAX_CHARS) return serialized;
  // Over the bound, pointer facts and visible counts all go first and uncounted, so what follows sees the packet
  // as it would be without them.
  const dropAuthoringFacts = (value) => {
    if (!value || typeof value !== 'object') return;
    delete value.pointer_at_center;
    delete value.element_at_center;
    delete value.visible_match_count;
    delete value.first_match_visible;
    Object.values(value).forEach(dropAuthoringFacts);
  };
  dropAuthoringFacts(payload);
  serialized = JSON.stringify(payload);
  serializedCharCount = pythonCharCount(serialized);
  if (serializedCharCount <= STRUCTURED_EVIDENCE_MAX_CHARS) return serialized;

  const originalCharCount = serializedCharCount;
  const omissions = [];
  payload.size_compaction = { original_char_count: originalCharCount, omissions: omissions };
  const recordOmission = (category, omittedCount, unit) => {
    if (omittedCount <= 0) return;
    const existing = omissions.find((item) => item.category === category);
    if (existing) existing.omitted_count += omittedCount;
    else omissions.push({ category: category, omitted_count: omittedCount, unit: unit });
  };
  const refresh = () => {
    serialized = JSON.stringify(payload);
    serializedCharCount = pythonCharCount(serialized);
  };
  const shedWhileNeeded = (shed) => {
    while (serializedCharCount > STRUCTURED_EVIDENCE_MAX_CHARS && shed()) refresh();
  };
  const shedArrayTail = (category) => () => {
    const values = payload[category];
    if (!Array.isArray(values) || !values.length) return false;
    values.pop();
    recordOmission(category, 1, 'entries');
    return true;
  };
  const shedOptionRound = () => {
    let removed = 0;
    for (let formIndex = payload.forms.length - 1; formIndex >= 0; formIndex--) {
      const fields = Array.isArray(payload.forms[formIndex].fields) ? payload.forms[formIndex].fields : [];
      for (let fieldIndex = fields.length - 1; fieldIndex >= 0; fieldIndex--) {
        const options = fields[fieldIndex].options;
        if (!Array.isArray(options) || !options.length) continue;
        options.pop();
        removed += 1;
      }
    }
    recordOmission('forms.fields.options', removed, 'entries');
    return removed > 0;
  };
  const shedResultDetailRound = (key) => () => {
    let removed = 0;
    for (let index = payload.result_containers.length - 1; index >= 0; index--) {
      const values = payload.result_containers[index][key];
      if (!Array.isArray(values) || !values.length) continue;
      values.pop();
      removed += 1;
    }
    recordOmission('result_containers.' + key, removed, 'entries');
    return removed > 0;
  };

  refresh();
  shedWhileNeeded(() => {
    if (!payload.visible_text_excerpt) return false;
    const omittedCount = pythonCharCount(payload.visible_text_excerpt);
    payload.visible_text_excerpt = '';
    recordOmission('visible_text_excerpt', omittedCount, 'characters');
    return true;
  });
  shedWhileNeeded(shedOptionRound);
  shedWhileNeeded(shedResultDetailRound('sample_rows'));
  shedWhileNeeded(shedResultDetailRound('rows'));
  shedWhileNeeded(shedArrayTail('navigation_targets'));
  shedWhileNeeded(shedArrayTail('clickable_controls'));
  shedWhileNeeded(shedArrayTail('forms'));
  shedWhileNeeded(shedArrayTail('result_containers'));
  shedWhileNeeded(shedArrayTail('key_value_relations'));
  shedWhileNeeded(shedArrayTail('visual_obstruction_candidates'));
  shedWhileNeeded(shedArrayTail('modal_overlays'));
  shedWhileNeeded(shedArrayTail('page_obstructions'));
  shedWhileNeeded(shedArrayTail('challenge_controls'));
  return serialized;
};

const structuredEvidence = {
  page_title: pageTitle,
  forms: forms,
  navigation_targets_truncated: navigationTargetsTruncated,
  navigation_targets: navTargets,
  result_containers: resultContainers,
  result_containers_truncated: resultContainersTruncated,
  key_value_relations: keyValueRelations.map((r) => Object.assign({}, r,
    String(r.key_text || '') ? { key_text_walked_count: foldedKeyCounts.get(String(r.key_text).toLowerCase()) || 1 } : {},
    String(r.value_text || '') ? { value_text_walked_count: walkedValueCounts.get(String(r.value_text)) || 1 } : {})),
  key_value_relations_truncated: keyValueRelationsTruncated,
  reveal_relations_truncated: revealRelationsTruncated,
  clickable_controls: clickableControls,
  challenge_controls: challengeControls,
  modal_overlays: modalOverlays,
  page_obstructions: interactionBlockingObstructions,
  visual_obstruction_candidates: visualObstructionCandidates,
  visible_text_excerpt: visibleText.length > MAX_VISIBLE_TEXT_EXCERPT_CHARS * 2 ? visibleText.slice(0, MAX_VISIBLE_TEXT_EXCERPT_CHARS * 2) : visibleText,
  body_has_markup: !!(document.body && (document.body.children.length > 0 || (document.body.textContent || '').trim().length > 0)),
  anti_bot_indicators: antiBotIndicators,
};
return boundedStructuredEvidence(structuredEvidence);
"""


def composition_structured_evidence_expression(
    requested_targets: tuple[str, ...] = (),
    witnessed_values: tuple[str, ...] = (),
) -> str:
    """The capture expression, told which labels the turn asked for and which values were just seen.

    Capture that does not know the request can only guess which relations matter, and a witnessed
    value addresses a tile by the magnitude a screenshot read off it rather than by its shape.
    """
    targets = [target.strip() for target in requested_targets if isinstance(target, str) and target.strip()]
    values = [value.strip() for value in witnessed_values if isinstance(value, str) and value.strip()]
    header = (
        f"const REQUESTED_TARGETS={json.dumps(targets[:_MAX_KEY_VALUE_RELATIONS])};"
        f"const WITNESSED_VALUES={json.dumps(values[:_MAX_KEY_VALUE_RELATIONS])};"
    )
    return "(() => {" + OTP_INPUT_PRIVACY_JS + header + _STRUCTURED_CONST_HEADER + _STRUCTURED_EVIDENCE_BODY + "})()"


COMPOSITION_STRUCTURED_EVIDENCE_EXPRESSION = composition_structured_evidence_expression()


def value_witness_read_expression(container_selector: str, match_count: int, position: int, child_index: int) -> str:
    """The page read that returns a witnessed relation's value, folding whitespace the way nodeText does.

    A positional index only names the observed element while the selector still matches the same
    number of nodes, so a page that grew or shed one reads nothing rather than the wrong element.
    """
    return (
        "(() => { const nodes = document.querySelectorAll("
        + json.dumps(container_selector)
        + "); if (nodes.length !== "
        + str(int(match_count))
        + ") return null; const carrier = nodes["
        + str(int(position))
        + "]; if (!carrier) return null; const leaf = carrier.children["
        + str(int(child_index))
        + "]; if (!leaf) return null; "
        + "return String(leaf.textContent || '').replace(/\\s+/g, ' ').trim(); })()"
    )


DECLARED_IFRAME_SRC_EXPRESSION = (
    "(() => {"
    "  try {"
    "    return Array.from(document.querySelectorAll('iframe'))"
    "      .map((el) => {"
    "        const src = el.getAttribute('src') || '';"
    "        if (!src) return '';"
    "        try { return new URL(src, document.baseURI).href; } catch (e) { return ''; }"
    "      })"
    "      .filter(Boolean);"
    "  } catch (e) { return []; }"
    "})()"
)
"""Every ``iframe@src`` the document declares, resolved against the page's own base URL, because a
challenge frame whose request never committed reports an empty ``frame.url`` while its element still
names the vendor."""
