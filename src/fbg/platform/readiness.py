from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Protocol, cast

from fbg.diaglog import diag_log

PAGE_READY_TIMEOUT_MS: Final[int] = 60_000
_QUIET_WINDOW_S: Final[float] = 0.5
_DIAGNOSTICS_AFTER_S: Final[float] = 2.0
_POLL_INTERVAL_S: Final[float] = 0.05
_POLLING_THRESHOLD: Final[int] = 2
_IGNORED_RESOURCE_TYPES: Final[frozenset[str]] = frozenset(
    {"eventsource", "ping", "websocket"}
)
_TRANSIENT_NAVIGATION_ERRORS: Final[tuple[str, ...]] = (
    "execution context was destroyed",
    "execution context is not available",
    "cannot find context",
    "frame was detached",
)

_SNAPSHOT_SCRIPT: Final[str] = """async (diagnose) => {
  const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
  const snapshot = () => {
    if (document.readyState !== 'complete' || !document.body) {
      return {ready: false, signature: '', reason: 'document is not complete'};
    }
    if (!document.body.getClientRects().length) {
      return {ready: false, signature: '', reason: 'document is not rendered'};
    }
    const documents = [document];
    for (const frame of document.querySelectorAll('iframe')) {
      try {
        if (frame.contentDocument) documents.push(frame.contentDocument);
      } catch (error) { /* Cross-origin frames are covered by request tracking. */ }
    }
    for (const doc of documents) {
      if (doc.fonts && doc.fonts.status !== 'loaded') {
        return {ready: false, signature: '', reason: 'fonts are loading'};
      }
      for (const image of doc.images) {
        if (image.complete) continue;
        const rect = image.getBoundingClientRect();
        const offscreen = rect.bottom < 0 || rect.top > window.innerHeight ||
          rect.right < 0 || rect.left > window.innerWidth;
        if (image.loading !== 'lazy' || !offscreen) {
          return {ready: false, signature: '', reason: 'images are loading'};
        }
      }
    }
    const animations = document.getAnimations();
    const finiteAnimation = animations.some(animation => {
      if (animation.playState !== 'running' || !animation.effect) return false;
      return Number.isFinite(animation.effect.getComputedTiming().endTime);
    });
    if (finiteAnimation) {
      return {ready: false, signature: '', reason: 'animations are finishing'};
    }
    const infiniteTransforms = new WeakSet();
    for (const animation of animations) {
      if (animation.playState !== 'running' || !animation.effect ||
          animation.effect.getComputedTiming().endTime !== Infinity) continue;
      const target = animation.effect.target;
      if (target instanceof Element &&
          animation.effect.getKeyframes().some(frame => 'transform' in frame)) {
        infiniteTransforms.add(target);
      }
    }
    const transformCache = new WeakMap();
    const hasInfiniteTransform = element => {
      if (transformCache.has(element)) return transformCache.get(element);
      const parent = element.parentElement;
      const animated = infiniteTransforms.has(element) ||
        (parent !== null && hasInfiniteTransform(parent));
      transformCache.set(element, animated);
      return animated;
    };
    let hash = 2166136261;
    const add = value => { hash = Math.imul(hash ^ value, 16777619); };
    const addText = value => {
      add(value.length);
      for (let index = 0; index < value.length; index++) add(value.charCodeAt(index));
    };
    const trace = [];
    const styles = new Map();
    const styleOf = element => {
      if (!styles.has(element)) styles.set(element, getComputedStyle(element));
      return styles.get(element);
    };
    const clipped = (element, rect, style) => {
      if (style.position === 'fixed' && element.offsetParent === null) return false;
      let containingBlock = style.position === 'absolute' || style.position === 'fixed'
        ? element.offsetParent : null;
      for (let parent = element.parentElement; parent; parent = parent.parentElement) {
        if (containingBlock !== null && parent !== containingBlock) continue;
        if (parent === containingBlock) containingBlock = null;
        const parentStyle = styleOf(parent);
        const clipX = /^(auto|scroll|hidden|clip|overlay)$/.test(parentStyle.overflowX);
        const clipY = /^(auto|scroll|hidden|clip|overlay)$/.test(parentStyle.overflowY);
        if (!clipX && !clipY) continue;
        const bounds = parent.getBoundingClientRect();
        const left = bounds.left + parent.clientLeft;
        const top = bounds.top + parent.clientTop;
        const right = left + parent.clientWidth;
        const bottom = top + parent.clientHeight;
        if ((clipX && (rect.right <= left || rect.left >= right)) ||
            (clipY && (rect.bottom <= top || rect.top >= bottom))) return true;
      }
      return false;
    };
    const isBusy = element => {
      if (element.getAttribute('aria-busy') === 'true') return true;
      if (element instanceof HTMLProgressElement) {
        return !element.hasAttribute('value') || element.value < element.max;
      }
      if (element.getAttribute('role') !== 'progressbar') return false;
      const value = element.getAttribute('aria-valuenow');
      if (value === null) return true;
      const max = Number(element.getAttribute('aria-valuemax') || '100');
      return Number(value) < max;
    };
    for (const element of document.querySelectorAll(
      '[aria-busy="true"], [role="progressbar"], progress',
    )) {
      if (!isBusy(element) || element.getClientRects().length === 0) continue;
      const rect = element.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0 ||
          rect.bottom <= 0 || rect.top >= window.innerHeight ||
          rect.right <= 0 || rect.left >= window.innerWidth) continue;
      if (!element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) ||
          clipped(element, rect, styleOf(element))) continue;
      return {ready: false, signature: '', reason: 'loading indicator is still visible'};
    }
    const scrollX = Math.round(window.scrollX * 10);
    const scrollY = Math.round(window.scrollY * 10);
    add(scrollX);
    add(scrollY);
    if (diagnose) trace.push(`window scroll:${scrollX},${scrollY}`);
    for (const element of document.body.querySelectorAll('*')) {
      if (element.getClientRects().length === 0) continue;
      const rect = element.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0 ||
          rect.bottom <= 0 || rect.top >= window.innerHeight ||
          rect.right <= 0 || rect.left >= window.innerWidth) continue;
      if (!element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
      const style = styleOf(element);
      if (clipped(element, rect, style)) continue;
      addText(element.tagName);
      if (!hasInfiniteTransform(element)) {
        add(Math.round(rect.x * 10));
        add(Math.round(rect.y * 10));
        add(Math.round(rect.width * 10));
        add(Math.round(rect.height * 10));
      }
      add(Math.round(element.scrollLeft * 10));
      add(Math.round(element.scrollTop * 10));
      add(Math.round(Number(style.opacity) * 1000));
      for (const value of [
        style.visibility, style.color, style.backgroundColor, style.backgroundImage,
      ]) addText(value);
      if (element instanceof HTMLImageElement) addText(element.currentSrc);
      if (element instanceof HTMLInputElement ||
          element instanceof HTMLTextAreaElement ||
          element instanceof HTMLSelectElement) addText(element.value);
      for (const child of element.childNodes) {
        if (child.nodeType === Node.TEXT_NODE) addText(child.nodeValue || '');
      }
      if (diagnose) {
        const name = element.tagName.toLowerCase() + (element.id ? `#${element.id}` : '');
        trace.push(`${name}[${trace.length}]:${hash >>> 0}`);
      }
    }
    return {
      ready: true,
      signature: String(hash >>> 0),
      reason: '',
      ...(diagnose ? {trace} : {}),
    };
  };
  return Promise.race([
    (async () => {
      if (!document.hidden) {
        await frame();
        await frame();
      }
      return snapshot();
    })(),
    new Promise(resolve => setTimeout(
      () => resolve(document.hidden ? snapshot() : {
        ready: false,
        signature: '',
        reason: 'paint frames did not arrive while document is visible',
      }),
      1000,
    )),
  ]);
}"""


class ReadinessPage(Protocol):
    async def evaluate(self, script: str, arg: object = None) -> object: ...

    def on(self, event: str, f: Callable[..., None]) -> None: ...


class Readiness(Protocol):
    async def wait(self, timeout_ms: int = PAGE_READY_TIMEOUT_MS) -> None: ...


class ReadinessFailed(RuntimeError):
    pass


@dataclass
class _PendingRequest:
    request: object
    signature: str
    blocking: bool
    started_at: float


class PageReadiness:
    def __init__(self, page: ReadinessPage) -> None:
        self._page = page
        self._pending: dict[int, _PendingRequest] = {}
        self._request_counts: dict[str, int] = {}
        self._last_network_activity = time.monotonic()
        page.on("request", self._on_request)
        page.on("requestfinished", self._on_request_finished)
        page.on("requestfailed", self._on_request_finished)

    async def wait(self, timeout_ms: int = PAGE_READY_TIMEOUT_MS) -> None:
        self._reset_request_window()
        started = time.monotonic()
        deadline = started + timeout_ms / 1000.0
        diagnostics_started = started + min(_DIAGNOSTICS_AFTER_S, timeout_ms / 2000.0)
        signature: str | None = None
        stable_since: float | None = None
        previous_trace: list[str] | None = None
        reason = "page has not responded"
        while time.monotonic() < deadline:
            diagnose = time.monotonic() >= diagnostics_started
            try:
                raw = await self._page.evaluate(_SNAPSHOT_SCRIPT, diagnose)
            except Exception as exc:
                if not _is_transient_navigation_error(exc):
                    raise ReadinessFailed(f"page readiness check failed: {exc}") from exc
                reason = "navigation is still replacing the document"
                signature = None
                stable_since = None
                previous_trace = None
                await asyncio.sleep(_POLL_INTERVAL_S)
                continue
            if not isinstance(raw, dict):
                raise ReadinessFailed("page readiness check returned an invalid result")
            snapshot = cast("dict[str, object]", raw)
            reason = str(snapshot.get("reason") or "page is still changing")
            now = time.monotonic()
            requests_quiet = (
                self._blocking_request_count(now) == 0
                and now - self._last_network_activity >= _QUIET_WINDOW_S
            )
            if snapshot.get("ready") is True:
                current_signature = snapshot.get("signature")
                if not isinstance(current_signature, str):
                    raise ReadinessFailed("page readiness check returned an invalid signature")
                trace = _snapshot_trace(snapshot) if diagnose else None
                if current_signature != signature:
                    change = _visible_change(previous_trace, trace)
                    if change:
                        reason = f"page is still changing; last visible change: {change}"
                    signature = current_signature
                    stable_since = now
                previous_trace = trace
                if (
                    requests_quiet
                    and stable_since is not None
                    and now - stable_since >= _QUIET_WINDOW_S
                ):
                    return
            else:
                signature = None
                stable_since = None
                previous_trace = None
            await asyncio.sleep(_POLL_INTERVAL_S)
        pending = self._blocking_request_count()
        detail = f"; blocking requests: {pending}" if pending else ""
        message = (
            f"page was not fully loaded and rendered within {timeout_ms} ms: {reason}{detail}"
        )
        diag_log(f"[readiness] {message}")
        raise ReadinessFailed(message)

    def _reset_request_window(self) -> None:
        self._request_counts.clear()
        for pending in self._pending.values():
            count = self._request_counts.get(pending.signature, 0) + 1
            self._request_counts[pending.signature] = count
            pending.blocking = count <= _POLLING_THRESHOLD
        self._last_network_activity = time.monotonic()

    def _on_request(self, *payload: object) -> None:
        request = payload[-1] if payload else None
        if request is None or _resource_type(request) in _IGNORED_RESOURCE_TYPES:
            return
        method = getattr(request, "method", "")
        url = getattr(request, "url", "")
        post_data = getattr(request, "post_data", None) or ""
        signature = f"{method}\0{url}\0{_resource_type(request)}\0{post_data}"
        count = self._request_counts.get(signature, 0) + 1
        self._request_counts[signature] = count
        blocking = count <= _POLLING_THRESHOLD
        self._pending[id(request)] = _PendingRequest(
            request, signature, blocking, time.monotonic()
        )
        if blocking:
            self._last_network_activity = time.monotonic()

    def _on_request_finished(self, *payload: object) -> None:
        request = payload[-1] if payload else None
        pending = self._pending.pop(id(request), None)
        if pending is not None and pending.blocking:
            self._last_network_activity = time.monotonic()

    def _blocking_request_count(self, now: float | None = None) -> int:
        checked_at = time.monotonic() if now is None else now
        return sum(
            pending.blocking or checked_at - pending.started_at >= _QUIET_WINDOW_S
            for pending in self._pending.values()
        )


def _snapshot_trace(snapshot: dict[str, object]) -> list[str] | None:
    trace = snapshot.get("trace")
    if not isinstance(trace, list) or not all(isinstance(item, str) for item in trace):
        return None
    return cast("list[str]", trace)


def _visible_change(previous: list[str] | None, current: list[str] | None) -> str:
    if previous is None or current is None:
        return ""
    for old, new in zip(previous, current, strict=False):
        if old != new:
            return new.rsplit(":", 1)[0]
    if len(previous) != len(current):
        trace = current if len(current) > len(previous) else previous
        return trace[min(len(previous), len(current))].rsplit(":", 1)[0]
    return ""


def _resource_type(request: object) -> str:
    value = getattr(request, "resource_type", "")
    return value if isinstance(value, str) else ""


def _is_transient_navigation_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(fragment in message for fragment in _TRANSIENT_NAVIGATION_ERRORS)
