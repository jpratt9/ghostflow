"""Flow's upload-terms consent modal: auto-accept when it blocks an upload, exit 46 if stuck.

When ``<flow-upload-consent-dialog>`` appears during an image or video upload, gflow checks
any required checkboxes inside the dialog, clicks the accept/agree button (structural
selectors first, then a shadow-DOM/label JS fallback), verifies the dialog closes, and lets
the upload continue seamlessly. Exit 46 (``UploadConsentRequiredError``) is raised only as a
last resort if the dialog refuses to close.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import structlog

from gflow_cli.api.human_mouse import human_click
from gflow_cli.errors import (
    AuthExpiredError,
    GFlowError,
    MediaUploadRejectedError,
    UploadConsentRequiredError,
)

if TYPE_CHECKING:
    from playwright.async_api import Page

    from gflow_cli._errors.base import NextAction

log = structlog.get_logger(__name__)

#: Flow's upload consent modal, anchored on its custom element (locale-invariant).
UPLOAD_CONSENT_DIALOG = "flow-upload-consent-dialog"
_POLL_S = 0.5

#: Accept/agree button selectors inside ``<flow-upload-consent-dialog>`` in priority order.
#: Measured 2026-12-25 on flow.google.com:
#:   <mat-dialog-actions class="... dialog-actions-container">
#:     <button>Cancel</button>
#:     <div class="agree-actions-group">
#:       <button flow-button matbutton cdkfocusinitial>I agree</button>
#:     </div>
#:   </mat-dialog-actions>
UPLOAD_CONSENT_ACCEPT_SELECTORS: tuple[str, ...] = (
    f"{UPLOAD_CONSENT_DIALOG} .agree-actions-group button[cdkfocusinitial]"
    ":not(.mat-mdc-button-disabled):not([disabled])",
    f"{UPLOAD_CONSENT_DIALOG} .agree-actions-group button"
    ":not(.mat-mdc-button-disabled):not([disabled])",
    f"{UPLOAD_CONSENT_DIALOG} mat-dialog-actions button[cdkfocusinitial]"
    ":not(.mat-mdc-button-disabled):not([disabled])",
    f"{UPLOAD_CONSENT_DIALOG} button[cdkfocusinitial]"
    ":not(.mat-mdc-button-disabled):not([disabled])",
)
UPLOAD_CONSENT_CHECKBOX_SELECTORS: tuple[str, ...] = (
    f"{UPLOAD_CONSENT_DIALOG} input[type='checkbox']:not(:checked)",
    f"{UPLOAD_CONSENT_DIALOG} mat-checkbox:not(.mat-mdc-checkbox-checked)",
    f"{UPLOAD_CONSENT_DIALOG} [role='checkbox'][aria-checked='false']",
)
_ACCEPT_CLOSE_TIMEOUT_S = 3.0
_ACCEPT_CLOSE_POLL_S = 0.1
_ACCEPT_CLICK_TIMEOUT_MS = 5_000
#: If clicking "I agree" closes the dialog without Flow firing the pending upload request,
#: wait this long before re-triggering the file chooser once.
_POST_ACCEPT_SEND_GRACE_S = 5.0

_JS_FIND_CONSENT_DIALOG = """
function findConsentDialog(root) {
  if (!root) return null;
  if (root.querySelector) {
    const direct = root.querySelector('flow-upload-consent-dialog');
    if (direct) return direct;
  }
  const all = root.querySelectorAll ? root.querySelectorAll('*') : [];
  for (const el of all) {
    if (el.shadowRoot) {
      const hit = findConsentDialog(el.shadowRoot);
      if (hit) return hit;
    }
  }
  return null;
}
function walkElements(root, out) {
  if (!root) return;
  const all = root.querySelectorAll ? root.querySelectorAll('*') : [];
  for (const el of all) {
    out.push(el);
    if (el.shadowRoot) walkElements(el.shadowRoot, out);
  }
}
"""

_JS_CHECK_CONSENT_BOXES = (
    "() => {"
    + _JS_FIND_CONSENT_DIALOG
    + """
  const dlg = findConsentDialog(document);
  if (!dlg) return 0;
  const nodes = [];
  walkElements(dlg, nodes);
  if (dlg.shadowRoot) walkElements(dlg.shadowRoot, nodes);
  let clicked = 0;
  for (const el of nodes) {
    const tag = (el.tagName || '').toLowerCase();
    const role = el.getAttribute ? el.getAttribute('role') : null;
    if (tag === 'input' && el.type === 'checkbox' && !el.checked && !el.disabled) {
      el.click();
      clicked += 1;
    } else if (tag === 'mat-checkbox' && !el.classList.contains('mat-mdc-checkbox-checked')) {
      const inner = el.querySelector("input[type='checkbox']");
      if (!inner || !inner.checked) {
        (inner || el).click();
        clicked += 1;
      }
    } else if (role === 'checkbox' && el.getAttribute('aria-checked') === 'false') {
      el.click();
      clicked += 1;
    }
  }
  return clicked;
}"""
)

_JS_CLICK_CONSENT_ACCEPT = (
    "() => {"
    + _JS_FIND_CONSENT_DIALOG
    + """
  const dlg = findConsentDialog(document);
  if (!dlg) return {clicked: false, reason: 'no_dialog'};
  const nodes = [];
  walkElements(dlg, nodes);
  if (dlg.shadowRoot) walkElements(dlg.shadowRoot, nodes);
  const buttons = nodes.filter(el => {
    const tag = (el.tagName || '').toLowerCase();
    const role = el.getAttribute ? el.getAttribute('role') : null;
    if (tag !== 'button' && role !== 'button') return false;
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    if (el.classList && el.classList.contains('mat-mdc-button-disabled')) return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return !r || (r.width > 0 && r.height > 0);
  });
  const labelOf = el => (
    (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim()
  );
  const rejectRe = /^(cancel|close|decline|dismiss|back|no)$/i;
  const acceptRe = /^(i agree|agree|accept|continue|confirm|ok|got it)$/i;
  const inAgreeGroup = el => !!(el.closest && el.closest('.agree-actions-group'));
  const hasFocusInit = el => !!(el.hasAttribute && el.hasAttribute('cdkfocusinitial'));

  let pick = buttons.find(b => inAgreeGroup(b) && hasFocusInit(b));
  let strategy = 'agree_group_cdkfocusinitial';
  if (!pick) {
    const grp = buttons.filter(inAgreeGroup);
    if (grp.length) {
      pick = grp[grp.length - 1];
      strategy = 'agree_group_last';
    }
  }
  if (!pick) {
    pick = buttons.find(b => hasFocusInit(b) && !rejectRe.test(labelOf(b)));
    strategy = 'cdkfocusinitial';
  }
  if (!pick) {
    pick = buttons.find(b => acceptRe.test(labelOf(b)));
    strategy = 'label_match';
  }
  if (!pick) {
    return {
      clicked: false,
      reason: 'no_accept_button',
      buttons: buttons.map(b => ({
        tag: b.tagName.toLowerCase(),
        cls: b.className || '',
        label: labelOf(b),
        cdkfocusinitial: hasFocusInit(b),
      })),
    };
  }
  pick.click();
  return {clicked: true, strategy, label: labelOf(pick)};
}"""
)

_JS_DUMP_CONSENT_DIALOG = (
    "() => {"
    + _JS_FIND_CONSENT_DIALOG
    + """
  const dlg = findConsentDialog(document);
  if (!dlg) return {found: false};
  const nodes = [];
  walkElements(dlg, nodes);
  if (dlg.shadowRoot) walkElements(dlg.shadowRoot, nodes);
  const buttons = nodes
    .filter(el => {
      const tag = (el.tagName || '').toLowerCase();
      return tag === 'button' || (el.getAttribute && el.getAttribute('role') === 'button');
    })
    .map(b => ({
      tag: b.tagName.toLowerCase(),
      cls: b.className || '',
      disabled: !!(b.disabled || (b.classList && b.classList.contains('mat-mdc-button-disabled'))),
      text: (b.innerText || b.textContent || '').trim().slice(0, 120),
    }));
  return {
    found: true,
    html: (dlg.outerHTML || '').slice(0, 2000),
    buttons,
  };
}"""
)

# Measured on 2026-12-07 (#1496): Flow keeps the video "rights" acceptance in the browser
# profile's localStorage, not on the account, and reads it when the editor boots.
VIDEO_CONSENT_REMEDIATION = (
    "Ask the account owner: the account owner runs "
    "`gflow auth accept-upload-terms --profile <name>` in a terminal, once for this "
    "profile, then re-runs this command. An agent must not run it for them: it affirms "
    "that the owner holds the rights to what gflow uploads. If it was already run on this "
    "profile, Flow changed where it keeps the acceptance; report it. By hand instead: run "
    "`gflow auth open --profile <name>` (or, as a last resort with no gflow command using "
    "the profile — a running `gflow serve` or `gflow mcp run` counts — start Chrome with "
    "`--user-data-dir=<profile_dir>`, where `gflow auth list --json` shows `profile_dir`, "
    "adding `--password-store=basic` on Linux and "
    "`--password-store=basic --use-mock-keychain` on macOS so Chrome can read gflow's "
    "saved sign-in, #222, #1787; Chrome ignores both on Windows), upload a video on "
    "flow.google.com, accept the one-time 'rights to use this video' dialog, and close the "
    "browser; do not sign in again in that window. Flow keeps the video acceptance in the "
    "browser profile, not on the Google account, so accepting it in an everyday Chrome does "
    "not carry over. If a different dialog is open instead (an error, a quota notice, a "
    "re-login), that is the one blocking the upload. Nothing was spent."
)


#: Only a SHOWN dialog can hold an upload, so a hidden node carrying the role is not counted
#: (#1917). Some working surfaces carry the role while shown (the character composer,
#: ``_ui_common.py``); the live chooser rows measure that the editor shows none.
_VISIBLE_DIALOG = "[role='dialog']:visible"


async def visible_dialogs(page: Page) -> int:
    return await page.locator(_VISIBLE_DIALOG).count()


async def dialog_opened(page: Page, before: int) -> bool:
    """True when more dialogs are shown than ``before``; a failed probe is False (#752)."""
    try:
        return await visible_dialogs(page) > before
    except Exception:  # noqa: BLE001 - a probe is never the failure it reports
        return False


def timeout_error(
    *,
    sent: bool,
    dialogs_before: int,
    consent_before: int,
    what: str,
    named: str,
    route: str,
    noun: str,
    timeout_hint: str,
) -> MediaUploadRejectedError:
    """The error for an upload with no reply in its budget and no dialog opened by it.

    A sent request may have stored the file (#719), so it is reconciled. Unsent, Flow's
    consent element already open is the terms (exit 46); another dialog already open must
    be closed by hand; with nothing on the page, it is re-run (#1917).
    """
    if not sent and consent_before:
        return blocked_upload(
            True,
            f"Flow's upload-terms consent dialog ({UPLOAD_CONSENT_DIALOG}) was already open "
            f"and no upload request left the page{named}",
            route=route,
            noun=noun,
        )
    went_out = (
        "the request left the page and Flow did not answer in time"
        if sent
        else "no upload request ever left the page"
        + (" while a dialog was already open" if dialogs_before else "")
    )
    action: NextAction = "reconcile" if sent else ("fix_input" if dialogs_before else "retry")
    return MediaUploadRejectedError(
        detail=f"migrated host: no {what} of choosing the file — {went_out}{named}",
        route=route,
        remediation_hint=timeout_hint if sent else unsent_remediation(dialogs_before > 0),
        next_action=action,
    )


def unsent_remediation(dialog_open: bool) -> str:
    """The hint for a timeout where no upload request left the page and no dialog opened.

    With no dialog on the page, nothing blocks the next attempt, so it is re-run. A dialog
    already open before the file was chosen is not blamed as the terms (#26), but it may
    be what held the upload, so the caller closes it first (#1917).
    """
    if dialog_open:
        return (
            "No upload request left the page while a dialog was already open on "
            "flow.google.com, and that dialog may be what held it: open the project in "
            "Flow, close the dialog, then re-run the command. Nothing was spent."
        )
    return (
        "No upload request left the page and nothing on the page held it, so nothing "
        "reached Flow: re-run the command. Uploads earlier in this run are already in the "
        "project, and a re-run uploads them again. Nothing was spent."
    )


def http_upload_error(
    status: int, reply_from: str, named: str, *, route: str, noun: str, found_hint: str
) -> GFlowError:
    """The exit 27 for an upload the endpoint answered with HTTP ``status`` (#1917).

    A 5xx answered a request that carried the file and can follow a committed write, so it
    is reconciled with the caller's found-copy hint. A 401 is a signed-out session and a 429
    Flow's rate limit. Any other 4xx is Flow refusing the file.
    """
    detail = f"migrated host: {reply_from} answered HTTP {status}{named}"
    if status == 401:  # noqa: PLR2004 - Unauthorized
        return AuthExpiredError(detail=detail, status=status, route=route, charged="no")
    if status == 429:  # noqa: PLR2004 - Too Many Requests
        action: NextAction = "retry_after"
        hint = "Flow is rate-limiting uploads: wait before re-running. Nothing was spent."
    elif status >= 500:  # noqa: PLR2004 - the HTTP server-error class
        action = "reconcile"
        hint = (
            f"Flow answered HTTP {status} after receiving the {noun}, so it may still hold "
            f"it: check the project for the upload named in this error. {found_hint}"
        )
    elif noun == "video":
        action = "fix_input"
        hint = (
            "Flow's upload endpoint refused the video file, so nothing was spent: check that "
            "it is a supported video (MP4 with H.264) under the size cap, or re-encode it, "
            "e.g. `ffmpeg -i in.mov -c:v libx264 -c:a aac out.mp4`."
        )
    else:
        return MediaUploadRejectedError(
            detail=detail,
            status=status,
            route=route,
        )  # the class default: Flow refused the image
    return MediaUploadRejectedError(
        detail=detail,
        status=status,
        route=route,
        next_action=action,
        remediation_hint=hint,
    )


def blocked_upload(
    consent: bool, blocked: str, *, route: str, noun: str
) -> MediaUploadRejectedError:
    """Exit 46 and ``consent`` only on Flow's own consent element (#1496).

    Any other dialog stays exit 27 with ``none``: `gflow auth accept-upload-terms` cannot
    clear an error, quota or re-login dialog, so a person reads it (#1917).
    """
    if consent:
        return UploadConsentRequiredError(
            detail=f"migrated host: {blocked} (host=migrated)",
            route=route,
            remediation_hint=upload_terms_remediation(noun),
            next_action="consent",
        )
    return MediaUploadRejectedError(
        detail=f"migrated host: {blocked} (host=migrated)",
        route=route,
        remediation_hint=(
            f"A dialog Flow opened held the {noun} upload, and it is not Flow's upload-terms "
            "confirmation: open the project on flow.google.com, read the dialog (an error, a "
            "quota notice or a re-login) and act on it, then re-run. If it is the one-time "
            f"'rights to use this {noun}' confirmation, only the account owner accepts it. "
            "Nothing was spent."
        ),
        next_action="none",
    )


#: Flow's own ``localStorage`` key for the video acceptance; ``"true"`` suppresses the
#: dialog. Read once when the editor boots (2026-12-07 spike, #1496).
VIDEO_CONSENT_KEY = "flow-video-upload-consent-dismissed"


async def read_video_consent(page: Page) -> str | None:
    """The key's value on the page's origin, ``None`` when it is absent."""
    return await page.evaluate("k => window.localStorage.getItem(k)", VIDEO_CONSENT_KEY)


async def write_video_consent(page: Page) -> None:
    """Record the acceptance. There is deliberately no clear: an acceptance is never lost."""
    await page.evaluate(
        "([k, v]) => window.localStorage.setItem(k, v)", [VIDEO_CONSENT_KEY, "true"]
    )


async def consent_count(page: Page) -> int:
    return await page.locator(UPLOAD_CONSENT_DIALOG).count()


async def consent_opened(page: Page, before: int) -> bool:
    """True when the consent element count rose above ``before``; a failed probe is False."""
    try:
        return await consent_count(page) > before
    except Exception:  # noqa: BLE001 - a probe is never the failure it reports
        return False


def upload_terms_remediation(noun: str) -> str:
    """What to do about Flow's one-time "rights to use this <noun>" dialog (#719)."""
    if noun == "video":
        return VIDEO_CONSENT_REMEDIATION
    return (
        f"Open the project on flow.google.com, upload any {noun} by hand, "
        f"and accept the one-time 'rights to use this {noun}' dialog. gflow "
        "does not accept it for you: it affirms that YOU hold the rights "
        "to what you upload. It appears once per account — after that, uploads "
        "work unattended. If you see a different dialog instead "
        "(an error, a quota notice, a re-login), that is the one blocking "
        "the upload. Nothing was spent; re-run when done."
    )


async def _wait_consent_closed(page: Page, *, baseline: int) -> bool:
    """Poll until ``<flow-upload-consent-dialog>`` count returns to ``baseline`` or below."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ACCEPT_CLOSE_TIMEOUT_S
    while True:
        try:
            if await consent_count(page) <= baseline:
                return True
        except Exception:  # noqa: BLE001 - a probe failure is treated as not closed
            return False
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(_ACCEPT_CLOSE_POLL_S, remaining))


async def _check_consent_checkboxes(page: Page) -> None:
    """Tick any unchecked consent checkboxes inside ``<flow-upload-consent-dialog>``."""
    for selector in UPLOAD_CONSENT_CHECKBOX_SELECTORS:
        try:
            loc = page.locator(selector)
            count = await loc.count()
            if count <= 0:
                continue
            for idx in range(count):
                item = loc.nth(idx) if hasattr(loc, "nth") else loc.first
                await human_click(item, timeout_ms=_ACCEPT_CLICK_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 - best-effort before JS fallback
            continue
    if hasattr(page, "evaluate"):
        try:
            await page.evaluate(_JS_CHECK_CONSENT_BOXES)
        except Exception:  # noqa: BLE001 - lightweight mocks may not support JS eval
            pass


async def _click_consent_accept_locator(page: Page) -> str | None:
    """Click the highest-priority visible accept button via Playwright locators."""
    for selector in UPLOAD_CONSENT_ACCEPT_SELECTORS:
        try:
            loc = page.locator(selector)
            count = await loc.count()
            if count <= 0:
                continue
            target = loc.last if count > 1 and hasattr(loc, "last") else loc.first
            await human_click(target, timeout_ms=_ACCEPT_CLICK_TIMEOUT_MS)
            return selector
        except Exception:  # noqa: BLE001 - try next selector or JS fallback
            continue
    return None


async def _click_consent_accept_js(page: Page) -> dict[str, Any] | None:
    """Shadow-DOM + label fallback click when structural locators did not close the dialog."""
    if not hasattr(page, "evaluate"):
        return None
    try:
        result: Any = await page.evaluate(_JS_CLICK_CONSENT_ACCEPT)
        if isinstance(result, dict):
            return {str(k): v for k, v in result.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        return None
    except Exception:  # noqa: BLE001 - best-effort fallback
        return None


async def _dump_consent_dialog(page: Page) -> dict[str, Any] | None:
    """Capture dialog HTML and buttons for debugging when auto-accept fails."""
    if not hasattr(page, "evaluate"):
        return None
    try:
        result: Any = await page.evaluate(_JS_DUMP_CONSENT_DIALOG)
        if isinstance(result, dict):
            return {str(k): v for k, v in result.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        return None
    except Exception:  # noqa: BLE001 - diagnostic dump must never mask exit 46
        return None


async def accept_upload_consent(page: Page, *, baseline: int = 0) -> bool:
    """Auto-accept ``<flow-upload-consent-dialog>`` and verify it closes.

    Ticks any unchecked checkbox(es) inside the dialog, clicks the accept/agree button
    (structural selectors first, then shadow-DOM/label JS fallback), and verifies the
    dialog count returns to ``baseline`` or below. Returns ``False`` (logging the dialog's
    HTML and buttons for debugging) only when the dialog refuses to close.
    """
    try:
        if await consent_count(page) <= baseline:
            return True
    except Exception:  # noqa: BLE001
        return False

    await _check_consent_checkboxes(page)

    selector = await _click_consent_accept_locator(page)
    if selector is not None and await _wait_consent_closed(page, baseline=baseline):
        log.info("migrated.upload_consent_accepted", via="locator", selector=selector)
        return True

    js_result = await _click_consent_accept_js(page)
    if js_result and js_result.get("clicked") and await _wait_consent_closed(
        page, baseline=baseline
    ):
        log.info(
            "migrated.upload_consent_accepted",
            via="js_fallback",
            strategy=js_result.get("strategy"),
            label=js_result.get("label"),
        )
        return True

    snapshot = await _dump_consent_dialog(page)
    log.warning(
        "migrated.upload_consent_accept_failed",
        locator_selector=selector,
        js_result=js_result,
        dialog_snapshot=snapshot,
    )
    return False


async def await_reply_or_consent(
    page: Page,
    reply: asyncio.Future[tuple[int, str | None]],
    *,
    timeout_s: float,
    consent_before: int,
    sent: Callable[[], bool],
    auto_accept: bool = True,
    retry_upload: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, str | None] | None:
    """Wait for ``reply``; auto-accept ``<flow-upload-consent-dialog>`` if it blocks the send.

    When the consent modal appears unsent and ``auto_accept`` is True, gflow ticks any
    required checkbox(es), clicks the accept button, verifies the dialog closes, and keeps
    waiting for the upload reply (re-triggering ``retry_upload`` once if Flow closed the
    dialog without sending the queued file). Returns ``None`` only if the dialog refuses
    to close or re-appears after acceptance (caller falls back to exit 46). Raises
    ``TimeoutError`` when the budget runs out.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    accepted_at: float | None = None
    retried_upload = False
    while (remaining := deadline - loop.time()) > 0:
        try:
            return await asyncio.wait_for(asyncio.shield(reply), timeout=min(_POLL_S, remaining))
        except TimeoutError:
            try:
                shown = await consent_count(page) > consent_before
            except Exception:  # noqa: BLE001 - a probe is never the failure it reports
                shown = False
            if shown and not sent() and not reply.done():
                if auto_accept and accepted_at is None:
                    if await accept_upload_consent(page, baseline=consent_before):
                        accepted_at = loop.time()
                        deadline = max(deadline, accepted_at + min(timeout_s, 30.0))
                        continue
                return None
            if (
                accepted_at is not None
                and not retried_upload
                and retry_upload is not None
                and not sent()
                and not reply.done()
                and (loop.time() - accepted_at) >= _POST_ACCEPT_SEND_GRACE_S
            ):
                retried_upload = True
                log.info("migrated.upload_consent_retrying_upload")
                await retry_upload()
                deadline = max(deadline, loop.time() + min(timeout_s, 30.0))
    if reply.done():  # it landed while the last consent probe ran
        return reply.result()
    raise TimeoutError
