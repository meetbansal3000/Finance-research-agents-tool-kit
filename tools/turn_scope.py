"""
tools/turn_scope.py - Turn-Scoped Single-Flight Request Deduplication & Shared Concurrency Guard.

Prevents parallel research agents from issuing duplicate upstream API calls within a single
turn ("thundering herd") and bounds concurrent data calls with a shared semaphore and
cooperative cancellation event.

Outside an active TurnScope, `once_per_turn` is a zero-overhead pass-through.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import threading
import uuid
from typing import Any, Callable, Dict, Iterator, Optional, TypeVar

T = TypeVar("T")

_CURRENT_TURN_SCOPE: contextvars.ContextVar[Optional["TurnScope"]] = contextvars.ContextVar(
    "meridian_current_turn_scope",
    default=None,
)


class TurnCancelledError(RuntimeError):
    """Raised when a turn's cooperative cancellation event has been triggered."""


class TurnScope:
    """Thread-safe single-flight deduplication scope with bounded concurrency."""

    def __init__(
        self,
        turn_id: Optional[str] = None,
        max_concurrent_data_calls: int = 8,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if max_concurrent_data_calls < 1:
            raise ValueError("max_concurrent_data_calls must be >= 1")
        self.turn_id = turn_id or f"turn_{uuid.uuid4().hex[:12]}"
        self.max_concurrent_data_calls = int(max_concurrent_data_calls)
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self._semaphore = threading.Semaphore(self.max_concurrent_data_calls)
        self._lock = threading.Lock()
        self._futures: Dict[str, concurrent.futures.Future[Any]] = {}
        self._upstream_calls = 0
        self._deduped_hits = 0
        self._evicted_failures = 0
        self._in_flight = 0
        self._tls = threading.local()

    def _get_token_stack(self) -> list[contextvars.Token[Optional[TurnScope]]]:
        stack = getattr(self._tls, "tokens", None)
        if stack is None:
            stack = []
            self._tls.tokens = stack
        return stack

    def __enter__(self) -> "TurnScope":
        self._get_token_stack().append(_CURRENT_TURN_SCOPE.set(self))
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        stack = self._get_token_stack()
        if stack:
            _CURRENT_TURN_SCOPE.reset(stack.pop())

    def cancel(self) -> None:
        """Signal cooperative cancellation for all work in this turn."""
        self.cancel_event.set()

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def bind(self, fn: Callable[..., T]) -> Callable[..., T]:
        """Return a wrapper that executes `fn` inside this TurnScope on worker threads."""
        def _bound(*args: Any, **kwargs: Any) -> T:
            with self:
                return fn(*args, **kwargs)
        return _bound

    def submit(
        self,
        executor: concurrent.futures.Executor,
        fn: Callable[..., T],
        *args: Any,
        **kwargs: Any,
    ) -> concurrent.futures.Future[T]:
        """Submit `fn(*args, **kwargs)` to `executor` with this TurnScope active."""
        return executor.submit(self.bind(fn), *args, **kwargs)

    def stats(self) -> Dict[str, int]:
        """Return per-turn fetch deduplication and concurrency telemetry."""
        with self._lock:
            return {
                "upstream_calls": self._upstream_calls,
                "deduped_hits": self._deduped_hits,
                "evicted_failures": self._evicted_failures,
                "in_flight": self._in_flight,
            }

    def once_per_turn(
        self,
        key: str,
        fn: Callable[[], T],
        keep_if: Optional[Callable[[T], bool]] = None,
    ) -> T:
        """
        Execute `fn()` at most once per `key` within this turn.

        Concurrent callers requesting the same `key` wait on the leader's Future.
        If `fn()` raises or `keep_if(result)` returns False, the entry is evicted so
        subsequent callers can retry without being poisoned by transient failures.
        """
        if self.is_cancelled():
            raise TurnCancelledError(f"Turn '{self.turn_id}' was cancelled before calling '{key}'.")

        is_leader = False
        with self._lock:
            existing = self._futures.get(key)
            if existing is not None:
                self._deduped_hits += 1
                fut = existing
            else:
                fut = concurrent.futures.Future()
                self._futures[key] = fut
                self._upstream_calls += 1
                self._in_flight += 1
                is_leader = True

        if not is_leader:
            return fut.result()

        acquired = False
        try:
            while not acquired:
                if self.is_cancelled():
                    raise TurnCancelledError(f"Turn '{self.turn_id}' was cancelled waiting for slot on '{key}'.")
                acquired = self._semaphore.acquire(timeout=0.05)

            if self.is_cancelled():
                raise TurnCancelledError(f"Turn '{self.turn_id}' was cancelled before executing '{key}'.")

            result = fn()

            should_keep = True
            if keep_if is not None:
                try:
                    should_keep = bool(keep_if(result))
                except Exception:
                    should_keep = False

            if not should_keep:
                with self._lock:
                    if self._futures.get(key) is fut:
                        self._futures.pop(key, None)
                    self._evicted_failures += 1

            fut.set_result(result)
            return result
        except BaseException as exc:
            with self._lock:
                if self._futures.get(key) is fut:
                    self._futures.pop(key, None)
                self._evicted_failures += 1
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            if acquired:
                self._semaphore.release()
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)


def current_turn_scope() -> Optional[TurnScope]:
    """Return the active TurnScope for the current context, or None."""
    return _CURRENT_TURN_SCOPE.get()


def once_per_turn(
    key: str,
    fn: Callable[[], T],
    keep_if: Optional[Callable[[T], bool]] = None,
) -> T:
    """Delegate to the active TurnScope if present; otherwise call `fn()` directly."""
    scope = _CURRENT_TURN_SCOPE.get()
    if scope is None:
        return fn()
    return scope.once_per_turn(key, fn, keep_if=keep_if)


@contextlib.contextmanager
def turn_scope(
    turn_id: Optional[str] = None,
    max_concurrent_data_calls: int = 8,
    cancel_event: Optional[threading.Event] = None,
) -> Iterator[TurnScope]:
    """Convenience context manager returning a new active TurnScope."""
    scope = TurnScope(
        turn_id=turn_id,
        max_concurrent_data_calls=max_concurrent_data_calls,
        cancel_event=cancel_event,
    )
    with scope:
        yield scope
