"""Unit tests for automatic detection & dismissal of ``<flow-upload-consent-dialog>``."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from gflow_cli.api.transports import _mc_common as mc_common
from gflow_cli.api.transports import _mc_upload_consent as consent_mod
from gflow_cli.api.transports import _mc_upload_video as uv
from gflow_cli.api.transports import migrated_character as mc_char
from gflow_cli.errors import MediaUploadRejectedError, UploadConsentRequiredError
from gflow_cli.json_output import exit_code_for

PID = "00000000-0000-4000-8000-000000000001"
MEDIA_ID = "00000000-0000-4000-8000-000000000002"
WORKFLOW_ID = "00000000-0000-4000-8000-000000000003"


async def _coro(val: Any) -> Any:
    return val


class _FakeConsentPage:
    """Simulated Flow page with configurable consent dialog, checkboxes, shadow DOM, and reply."""

    UPLOAD_URL = "https://aisandbox-pa.googleapis.com/upload/v1/flow/upload/video/abc"

    def __init__(
        self,
        *,
        on_set_files: Any,
        require_checkbox: bool = False,
        shadow_only: bool = False,
        refuse_close: bool = False,
        send_on_accept: bool = True,
        reply_body: str | None = None,
    ) -> None:
        self.on_set_files = on_set_files
        self.require_checkbox = require_checkbox
        self.shadow_only = shadow_only
        self.refuse_close = refuse_close
        self.send_on_accept = send_on_accept
        self.reply_body = reply_body or json.dumps(
            {"mediaId": WORKFLOW_ID, "media": {"workflowId": MEDIA_ID}}
        )
        self.dialogs = 0
        self.consent = 0
        self.checkbox_checked = not require_checkbox
        self.clicks: list[str] = []
        self.js_calls: list[str] = []
        self.set_files_calls = 0
        self.listeners: dict[str, list[Any]] = {}

    def on(self, event: str, fn: Any) -> None:
        self.listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Any) -> None:
        self.listeners[event].remove(fn)

    async def fire(self, *, status: int | None = None, body: str | None = None) -> None:
        for fn in list(self.listeners.get("request", [])):
            fn(SimpleNamespace(url=self.UPLOAD_URL))
        if status is not None:
            text_val = self.reply_body if body is None else body
            resp = SimpleNamespace(
                url=self.UPLOAD_URL, status=status, text=lambda: _coro(text_val)
            )
            for fn in list(self.listeners.get("response", [])):
                await fn(resp)

    def _is_checkbox_selector(self, selector: str) -> bool:
        return "checkbox" in selector

    def _is_accept_selector(self, selector: str) -> bool:
        return selector in consent_mod.UPLOAD_CONSENT_ACCEPT_SELECTORS

    async def _perform_accept(self) -> bool:
        if self.require_checkbox and not self.checkbox_checked:
            return False
        if self.refuse_close:
            return False
        self.consent = 0
        self.dialogs = max(0, self.dialogs - 1)
        if self.send_on_accept:
            await self.fire(status=200)
        return True

    def locator(self, selector: str) -> Any:
        page = self

        class _Loc:
            @property
            def first(self) -> _Loc:
                return self

            @property
            def last(self) -> _Loc:
                return self

            def nth(self, _idx: int) -> _Loc:
                return self

            async def count(self) -> int:
                if selector == consent_mod.UPLOAD_CONSENT_DIALOG:
                    return page.consent
                if page._is_checkbox_selector(selector):
                    if page.consent <= 0 or page.shadow_only or page.checkbox_checked:
                        return 0
                    return 1 if "mat-checkbox" in selector else 0
                if page._is_accept_selector(selector):
                    if page.consent <= 0 or page.shadow_only:
                        return 0
                    if page.require_checkbox and not page.checkbox_checked:
                        return 0
                    return 1
                if "dialog" in selector:
                    return page.dialogs
                return 1

            async def click(self, **_kw: Any) -> None:
                page.clicks.append(selector)
                if page._is_checkbox_selector(selector):
                    page.checkbox_checked = True
                elif page._is_accept_selector(selector):
                    await page._perform_accept()

            async def wait_for(self, **_kw: Any) -> None:
                return None

        return _Loc()

    async def evaluate(self, script: str, _arg: Any = None) -> Any:
        self.js_calls.append(script[:40])
        if script == consent_mod._JS_CHECK_CONSENT_BOXES:
            if self.consent > 0 and self.require_checkbox and not self.checkbox_checked:
                self.checkbox_checked = True
                return 1
            return 0
        if script == consent_mod._JS_CLICK_CONSENT_ACCEPT:
            if self.consent <= 0:
                return {"clicked": False, "reason": "no_dialog"}
            if self.require_checkbox and not self.checkbox_checked:
                return {"clicked": False, "reason": "no_accept_button", "buttons": []}
            if self.refuse_close:
                return {
                    "clicked": True,
                    "strategy": "agree_group_cdkfocusinitial",
                    "label": "I agree",
                }
            await self._perform_accept()
            return {
                "clicked": True,
                "strategy": "agree_group_cdkfocusinitial",
                "label": "I agree",
            }
        if script == consent_mod._JS_DUMP_CONSENT_DIALOG:
            return {
                "found": self.consent > 0,
                "html": (
                    "<flow-upload-consent-dialog>"
                    "<button>I agree</button>"
                    "</flow-upload-consent-dialog>"
                ),
                "buttons": [{"tag": "button", "cls": "", "disabled": False, "text": "I agree"}],
            }
        return None

    def expect_file_chooser(self, **_kw: Any) -> Any:
        page = self

        class _Chooser:
            async def set_files(self, _files: Any) -> None:
                page.set_files_calls += 1
                await page.on_set_files(page)

        class _Info:
            async def __aenter__(self) -> _Info:
                return self

            async def __aexit__(self, *_a: object) -> None:
                return None

            @property
            def value(self) -> Any:
                async def chooser() -> _Chooser:
                    return _Chooser()

                return chooser()

        return _Info()


@pytest.fixture(autouse=True)
def _fast_consent_timers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(consent_mod, "_POLL_S", 0.01)
    monkeypatch.setattr(consent_mod, "_ACCEPT_CLOSE_TIMEOUT_S", 0.08)
    monkeypatch.setattr(consent_mod, "_ACCEPT_CLOSE_POLL_S", 0.01)
    monkeypatch.setattr(consent_mod, "_POST_ACCEPT_SEND_GRACE_S", 0.05)


@pytest.mark.asyncio
async def test_image_upload_auto_accepts_consent_dialog_and_continues() -> None:
    async def open_consent(page: _FakeConsentPage) -> None:
        page.dialogs += 1
        page.consent += 1

    page = _FakeConsentPage(on_set_files=open_consent, reply_body="ok-image")
    result = await mc_common.toolbar_upload(
        page,  # type: ignore[arg-type]
        {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
        is_upload_url=lambda u: "upload" in u,
        read_reply=lambda r: _coro((r.status, "ok-image")),
        timeout_s=2.0,
        noun="image",
        request_name="maseQ",
        reply_from="maseQ",
        route="batchexecute:maseQ",
        timeout_hint="",
        found_hint="",
    )
    assert result == "ok-image"
    assert page.consent == 0
    assert any("agree-actions-group" in sel for sel in page.clicks)


@pytest.mark.asyncio
async def test_video_upload_auto_accepts_consent_dialog_and_succeeds(tmp_path: Any) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00")

    async def open_consent(page: _FakeConsentPage) -> None:
        page.dialogs += 1
        page.consent += 1

    page = _FakeConsentPage(on_set_files=open_consent)
    media_id = await uv.upload_video(page, PID, clip)  # type: ignore[arg-type]
    assert media_id == MEDIA_ID
    assert page.consent == 0


@pytest.mark.asyncio
async def test_consent_dialog_ticks_required_checkbox_before_clicking_agree() -> None:
    async def open_consent(page: _FakeConsentPage) -> None:
        page.dialogs += 1
        page.consent += 1

    page = _FakeConsentPage(on_set_files=open_consent, require_checkbox=True)
    result = await mc_common.toolbar_upload(
        page,  # type: ignore[arg-type]
        {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
        is_upload_url=lambda u: "upload" in u,
        read_reply=lambda r: _coro((r.status, "ok")),
        timeout_s=2.0,
        noun="image",
        request_name="maseQ",
        reply_from="maseQ",
        route="batchexecute:maseQ",
        timeout_hint="",
        found_hint="",
    )
    assert result == "ok"
    assert page.checkbox_checked is True
    cb_idx = next(i for i, s in enumerate(page.clicks) if "checkbox" in s)
    agree_idx = next(i for i, s in enumerate(page.clicks) if "agree-actions-group" in s)
    assert cb_idx < agree_idx


@pytest.mark.asyncio
async def test_consent_dialog_uses_shadow_dom_js_fallback_when_locators_miss() -> None:
    async def open_consent(page: _FakeConsentPage) -> None:
        page.dialogs += 1
        page.consent += 1

    page = _FakeConsentPage(
        on_set_files=open_consent, require_checkbox=True, shadow_only=True
    )
    result = await mc_common.toolbar_upload(
        page,  # type: ignore[arg-type]
        {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
        is_upload_url=lambda u: "upload" in u,
        read_reply=lambda r: _coro((r.status, "shadow-ok")),
        timeout_s=2.0,
        noun="image",
        request_name="maseQ",
        reply_from="maseQ",
        route="batchexecute:maseQ",
        timeout_hint="",
        found_hint="",
    )
    assert result == "shadow-ok"
    assert page.consent == 0
    assert page.checkbox_checked is True
    assert not any("agree-actions-group" in sel for sel in page.clicks)
    assert len(page.js_calls) >= 2


@pytest.mark.asyncio
async def test_consent_dialog_retries_chooser_once_if_flow_drops_queued_file() -> None:
    async def open_then_send(page: _FakeConsentPage) -> None:
        if page.set_files_calls == 1:
            page.dialogs += 1
            page.consent += 1
        else:
            await page.fire(status=200)

    page = _FakeConsentPage(on_set_files=open_then_send, send_on_accept=False)
    result = await mc_common.toolbar_upload(
        page,  # type: ignore[arg-type]
        {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
        is_upload_url=lambda u: "upload" in u,
        read_reply=lambda r: _coro((r.status, "retried-ok")),
        timeout_s=2.0,
        noun="image",
        request_name="maseQ",
        reply_from="maseQ",
        route="batchexecute:maseQ",
        timeout_hint="",
        found_hint="",
    )
    assert result == "retried-ok"
    assert page.set_files_calls == 2


@pytest.mark.asyncio
async def test_preexisting_consent_dialog_is_cleared_before_set_files() -> None:
    async def send_immediately(page: _FakeConsentPage) -> None:
        await page.fire(status=200)

    page = _FakeConsentPage(on_set_files=send_immediately, send_on_accept=False)
    page.dialogs = 1
    page.consent = 1
    result = await mc_common.toolbar_upload(
        page,  # type: ignore[arg-type]
        {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
        is_upload_url=lambda u: "upload" in u,
        read_reply=lambda r: _coro((r.status, "cleared-ok")),
        timeout_s=2.0,
        noun="image",
        request_name="maseQ",
        reply_from="maseQ",
        route="batchexecute:maseQ",
        timeout_hint="",
        found_hint="",
    )
    assert result == "cleared-ok"
    assert page.consent == 0
    assert page.set_files_calls == 1


@pytest.mark.asyncio
async def test_stuck_consent_dialog_falls_back_to_exit_46_and_dumps_dom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        consent_mod.log,
        "warning",
        lambda event, **kw: logged.append((event, kw)),
    )

    async def open_stuck(page: _FakeConsentPage) -> None:
        page.dialogs += 1
        page.consent += 1

    page = _FakeConsentPage(on_set_files=open_stuck, refuse_close=True)
    with pytest.raises(UploadConsentRequiredError) as caught:
        await mc_common.toolbar_upload(
            page,  # type: ignore[arg-type]
            {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
            is_upload_url=lambda u: "upload" in u,
            read_reply=lambda r: _coro((r.status, "never")),
            timeout_s=2.0,
            noun="image",
            request_name="maseQ",
            reply_from="maseQ",
            route="batchexecute:maseQ",
            timeout_hint="",
            found_hint="",
        )
    assert exit_code_for(caught.value) == 46
    assert any(
        ev == "migrated.upload_consent_accept_failed"
        and kw.get("dialog_snapshot", {}).get("found") is True
        for ev, kw in logged
    )


@pytest.mark.asyncio
async def test_generic_non_consent_dialog_is_never_clicked() -> None:
    async def open_generic(page: _FakeConsentPage) -> None:
        page.dialogs += 1

    page = _FakeConsentPage(on_set_files=open_generic)
    with pytest.raises(MediaUploadRejectedError) as caught:
        await mc_common.toolbar_upload(
            page,  # type: ignore[arg-type]
            {"name": "frame.png", "mimeType": "image/png", "buffer": b"\x89PNG"},
            is_upload_url=lambda u: "upload" in u,
            read_reply=lambda _r: _coro(None),
            timeout_s=0.05,
            noun="image",
            request_name="maseQ",
            reply_from="maseQ",
            route="batchexecute:maseQ",
            timeout_hint="",
            found_hint="",
        )
    assert type(caught.value) is MediaUploadRejectedError
    assert exit_code_for(caught.value) == 27
    assert not any("consent" in sel for sel in page.clicks)


@pytest.mark.asyncio
async def test_character_upload_auto_accepts_consent_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    portrait = tmp_path / "p.png"
    portrait.write_bytes(b"\x89PNG")

    page = _FakeConsentPage(on_set_files=lambda _p: _coro(None), send_on_accept=False)
    calls = 0

    async def fake_open_draft(_page: Any, _pid: str) -> None:
        return None

    async def fake_clear_overlays(_page: Any) -> None:
        return None

    async def fake_rpc_replies(
        _page: Any, _rpcids: Any, _action: Any, *, timeout_s: float, sent: set[str] | None = None
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            page.dialogs = 1
            page.consent = 1
            return {}
        if sent is not None:
            sent.add(mc_char.UPLOAD_RPC)
        return {mc_char.UPLOAD_RPC: {"ok": True}}

    monkeypatch.setattr(mc_char, "_open_draft", fake_open_draft)
    monkeypatch.setattr(mc_char, "clear_overlays", fake_clear_overlays)
    monkeypatch.setattr(mc_char, "_rpc_replies", fake_rpc_replies)

    got, sent = await mc_char._create_attempt(page, PID, portrait, set())  # type: ignore[arg-type]
    assert calls == 2
    assert mc_char.UPLOAD_RPC in got
    assert mc_char.UPLOAD_RPC in sent
    assert page.consent == 0
