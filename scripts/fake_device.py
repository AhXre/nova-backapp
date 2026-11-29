"""Development-only fake Raspberry Pi client for the Nova backend.

It walks the real REST + WebSocket contract: device-side pairing QR (no bearer),
device token, state, sync, settings, reminders (including recurring series via
`series_id`) and fires. Turn history is sent with `POST /api/v1/turns` (Epic-08
handoff: no WSS topic and no GET); pass `--turn-*` flags or NOVA_MOCK_TURN_* env
vars, or use the `turn` command. Repeat with the same id / use `turn-retry` to
see 201 -> 200; 409 and 422 are reported too. No hardware or device/ code.
Passwords come from an env var or an interactive prompt; pairing codes are
redacted in logs.

Epic-11 local fault injection (development only, no REST/WSS contract change):
`--fail-health` simulates a failed health probe, `--force-error` publishes
`device.state=ERROR` through the existing state flow, `--drop-wss` drops the
socket so the existing reconnect loop runs, and `--hold-cursor N` freezes the
sync cursor. The interactive `health-fail`, `health`, `wss-drop`, `cursor-hold`
and `cursor-reset` commands toggle those faults and release the cursor to demo
outage and catch-up. No mic, skill or STT/LLM faults are simulated here (those
belong to the real device team).

Epic-12 local performance demo (development only, no REST/WSS contract change):
`--simulate-timings` prints a deterministic per-stage budget sample clearly
labelled as a LOCAL SIMULATION, never a measurement. `--cache-phrase <texto>`
seeds a small local phrase cache; `cache-check`, `cache-stats` and `cache-seed`
demo hit (no synthesis) and miss (bounded local store). No timing field is
added to any REST/WSS event, Turn or /sync change, and no mic/skill/STT fault
is simulated here.

Example:
    uv run python scripts/fake_device.py --email owner@example.com --demo --verbose

Example with an injected outage:
    uv run python scripts/fake_device.py --email owner@example.com --fail-health --drop-wss

Example with local performance demos:
    uv run python scripts/fake_device.py --email owner@example.com --simulate-timings
    uv run python scripts/fake_device.py --email owner@example.com --cache-phrase "Listo"
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import shlex
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import websockets

from nova.domain.reminder.fire_ids import canonical_fire_id

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

API_PREFIX = "/api/v1"
WS_PATH = "/ws/v1/events"
STATES = (
    "ESPERA",
    "ESCUCHA",
    "PROCESAMIENTO",
    "EJECUCIÓN",
    "RESPUESTA",
    "NOTIFICACIÓN",
    "ERROR",
)
DEMO_STATES = ("ESCUCHA", "PROCESAMIENTO", "RESPUESTA", "ESPERA")
COMMAND_HELP = (
    "state <NAME> | sync | settings | refresh | "
    "health | health-fail [on|off] | wss-drop | cursor-hold [value] | cursor-reset | "
    'create "<content>" <due_at_iso> | create-id <uuid> "<content>" <due_at_iso> | '
    "create-next <parent_uuid> <new_due_at_iso> | "
    'update <uuid> "<content>" <due_at_iso> [version] | delete <uuid> | '
    "snooze <uuid> <snooze_until_iso> [version] | done <uuid> | "
    "fire <uuid> <fire_id> [fired_at_iso] | fire-auto <uuid> <due_at_iso> <version> | "
    'turn [uuid|- "<user_text>" "<intent>" "<response_text>" <created_at_iso> [device_uuid]] | '
    "turn-retry | timings | "
    'cache-check "<texto>" | cache-stats | cache-seed "<texto>" | '
    "help | quit"
)
# Epic-08 handoff: a bare `turn` uses the --turn-* / NOVA_MOCK_TURN_* values;
# explicit args override them. "-" omits id so the 422 path can be exercised.
TURN_USAGE = (
    'turn <uuid|-> "<user_text>" "<intent>" "<response_text>" <created_at_iso> [device_uuid]'
)
SENSITIVE_KEYS = frozenset(
    {"password", "access_token", "refresh_token", "token", "authorization", "code"}
)
# Epic-12 handoff: canonical stage budgets from the approved plan (§1.1, §3).
# Local simulation constants only: never measured, never serialized on the wire.
TIMING_BUDGET_MS: tuple[tuple[str, int], ...] = (
    ("vad", 300),
    ("stt", 700),
    ("nlu", 900),
    ("skill", 200),
    ("tts", 500),
)
TIMING_TARGET_MS = 3000
# Local demo bound for the phrase cache; the real eviction policy belongs to
# device/tts and is deliberately not defined by this contract.
CACHE_MAX_ENTRIES = 8

log = logging.getLogger("nova.mock")
T = TypeVar("T")


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class FakeDeviceError(Exception):
    """Base error for the fake device."""


class ApiError(FakeDeviceError):
    def __init__(self, status_code: int, detail: str, context: str) -> None:
        super().__init__(f"{context}: HTTP {status_code} {detail}")
        self.status_code = status_code
        self.detail = detail
        self.context = context


def redact(payload: dict[str, object] | None) -> dict[str, object] | None:
    if payload is None:
        return None
    return {
        key: "***" if key.lower() in SENSITIVE_KEYS else value for key, value in payload.items()
    }


def response_detail(response: httpx.Response) -> str:
    text = response.text.strip()
    try:
        payload = response.json()
    except ValueError:
        return text or "<empty body>"
    if isinstance(payload, dict) and "detail" in payload:
        detail = payload["detail"]
        return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    return text or "<empty body>"


def describe_response(response: httpx.Response) -> str:
    body = response_detail(response)
    if len(body) > 2000:
        body = f"{body[:2000]}...(truncated)"
    return (
        f"HTTP {response.status_code} {response.reason_phrase} "
        f"| content-type={response.headers.get('content-type', '?')} "
        f"| body={body}"
    )


def log_call(
    method: str,
    path: str,
    payload: dict[str, object] | None,
    response: httpx.Response,
) -> None:
    safe_payload = redact(payload)
    if response.status_code >= 400:
        log.error(
            "%s %s -> %s | request=%s",
            method,
            path,
            describe_response(response),
            safe_payload,
        )
    else:
        log.debug("%s %s -> HTTP %s | request=%s", method, path, response.status_code, safe_payload)


def log_timing_sample() -> None:
    """Print the deterministic Epic-12 stage budget sample as a LOCAL SIMULATION.

    Nothing is measured here and nothing leaves the process: no REST/WSS field,
    Turn, /sync change or device.state value is affected.
    """
    total = sum(ms for _, ms in TIMING_BUDGET_MS)
    log.info("[timings] LOCAL SIMULATION (not a measurement) — Epic-12 stage budgets")
    for stage, ms in TIMING_BUDGET_MS:
        log.info("[timings] %s=%s ms (budget)", stage, ms)
    log.info(
        "[timings] LOCAL SIMULATION total=%s ms (sum of stages), target <%s ms, margin=%s ms",
        total,
        TIMING_TARGET_MS,
        TIMING_TARGET_MS - total,
    )


class PhraseCache:
    """Tiny LOCAL-ONLY phrase cache used to demo Epic-12 hit/miss behaviour.

    A hit skips synthesis (this client never synthesises at all); a miss stores
    the phrase in a bounded dict. Nothing is sent on the wire or reported as a
    measurement. The eviction policy here is a demo detail, not a device contract.
    """

    def __init__(self, seed: str | None = None, max_entries: int = CACHE_MAX_ENTRIES) -> None:
        self.max_entries = max_entries
        self._phrases: dict[str, None] = {}
        if seed:
            self.add(seed)

    def add(self, phrase: str) -> None:
        """Store a phrase locally, evicting the oldest entry at the bound."""
        if phrase in self._phrases:
            return
        if len(self._phrases) >= self.max_entries:
            oldest = next(iter(self._phrases))
            del self._phrases[oldest]
            log.info("[cache] evicted %r (LOCAL bound=%s)", oldest, self.max_entries)
        self._phrases[phrase] = None

    def check(self, phrase: str) -> bool:
        """Return True on a hit (no synthesis); on a miss store the phrase."""
        if phrase in self._phrases:
            log.info("[cache] HIT %r: no synthesis (LOCAL cache)", phrase)
            return True
        log.info("[cache] MISS %r: storing in LOCAL cache (no synthesis)", phrase)
        self.add(phrase)
        return False

    @property
    def size(self) -> int:
        return len(self._phrases)


@dataclass(frozen=True)
class HealthProbe:
    """Local result of a health check; never sent on the wire."""

    ok: bool
    detail: str
    unreachable: bool = False


async def probe_health(http: httpx.AsyncClient, *, fail: bool = False) -> HealthProbe:
    """GET /health, or simulate its failure locally (Epic-11 --fail-health).

    The endpoint and payload are unchanged. A simulated failure makes no HTTP
    call, so an outage can be demonstrated while the backend is actually up.
    """
    if fail:
        detail = "simulated outage: /health unreachable (local fault injection)"
        log.error("GET %s/health failed: %s", API_PREFIX, detail)
        return HealthProbe(ok=False, detail=detail, unreachable=True)
    try:
        response = await http.get(f"{API_PREFIX}/health")
    except httpx.RequestError as exc:
        log.error("GET %s/health failed: %s", API_PREFIX, exc)
        return HealthProbe(ok=False, detail=str(exc), unreachable=True)
    log_call("GET", "/health", None, response)
    if response.status_code != 200:
        return HealthProbe(ok=False, detail=describe_response(response))
    log.info("[http] backend health ok at %s", http.base_url)
    return HealthProbe(ok=True, detail="")


def warn_created_at_offset(value: str) -> None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        log.warning("[turn] created_at is not ISO 8601: %r (expect HTTP 422)", value)
        return
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        log.warning("[turn] created_at has no UTC offset: %r (expect HTTP 422)", value)


def env_or_none(name: str) -> str | None:
    return os.environ.get(name) or None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog=f"Interactive commands: {COMMAND_HELP}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--email", required=True, help="Existing backend account email")
    parser.add_argument(
        "--password-env",
        default="NOVA_MOCK_PASSWORD",
        help="Env var holding the password (prompted if unset)",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--ws-url", help="Defaults to <base-url> with /ws/v1/events")
    parser.add_argument("--name", default="Nova Pi mock", help="Device name sent on pairing")
    parser.add_argument("--app-version", default="1.0.0")
    parser.add_argument(
        "--code",
        help="Override the QR code requested by the device (no bearer; redacted in logs)",
    )
    parser.add_argument("--state", default="ESCUCHA", choices=STATES)
    parser.add_argument("--demo", action="store_true", help="Cycle states automatically")
    parser.add_argument("--seconds", type=int, default=20, help="Demo duration")
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Dev only: skip TLS verification for https/wss (self-signed Caddy)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="DEBUG level: successful calls and tracebacks for unexpected failures",
    )
    # Epic-11 handoff: local fault injection only; the REST/WSS contract is untouched.
    faults = parser.add_argument_group("local fault injection (Epic-11, no contract change)")
    faults.add_argument(
        "--fail-health",
        action="store_true",
        help="simulate a failed /api/v1/health probe locally (no real call); continues so "
        "recovery can be demoed with `health-fail off` then `health`",
    )
    faults.add_argument(
        "--force-error",
        action="store_true",
        help="publish device.state=ERROR via PATCH /devices/me/state after pairing",
    )
    faults.add_argument(
        "--drop-wss",
        action="store_true",
        help="drop the WSS connection once after connecting to exercise the reconnect loop",
    )
    faults.add_argument(
        "--hold-cursor",
        type=int,
        default=None,
        metavar="N",
        help="hold the sync cursor at N (>=0) so `sync` keeps since=N without advancing; "
        "release with `cursor-reset` to catch up",
    )
    # Epic-12 handoff: local-only performance demo; no REST/WSS contract change.
    performance = parser.add_argument_group("local performance demo (Epic-12, no contract change)")
    performance.add_argument(
        "--simulate-timings",
        action="store_true",
        help="print a deterministic LOCAL SIMULATION of the Epic-12 stage budgets "
        "(vad/stt/nlu/skill/tts); not a measurement, nothing sent on the wire",
    )
    performance.add_argument(
        "--cache-phrase",
        metavar="TEXTO",
        help="seed the LOCAL phrase cache with this text; `cache-check` then demos "
        "hit (no synthesis) / miss (bounded local store)",
    )
    # Epic-08 handoff: all Turn fields are caller-supplied; no sample payload is invented.
    turn_flags = (
        ("--turn-id", "NOVA_MOCK_TURN_ID", "Turn UUID (use '-' to omit it and get 422)"),
        (
            "--turn-device-id",
            "NOVA_MOCK_TURN_DEVICE_ID",
            "device_id UUID (defaults to paired device)",
        ),
        ("--turn-user-text", "NOVA_MOCK_TURN_USER_TEXT", "user_text for the Turn"),
        ("--turn-intent", "NOVA_MOCK_TURN_INTENT", "intent for the Turn"),
        ("--turn-response-text", "NOVA_MOCK_TURN_RESPONSE_TEXT", "response_text for the Turn"),
        (
            "--turn-created-at",
            "NOVA_MOCK_TURN_CREATED_AT",
            "created_at as ISO 8601 with UTC offset, e.g. 2026-11-29T10:15:00-06:00",
        ),
    )
    for flag, env_name, help_text in turn_flags:
        parser.add_argument(
            flag, default=env_or_none(env_name), help=f"{help_text} (env: {env_name})"
        )
    return parser.parse_args()


def derive_ws_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{WS_PATH}"


def get_password(args: argparse.Namespace) -> str:
    password = os.environ.get(args.password_env)
    return password if password else getpass.getpass(f"Password for {args.email}: ")


def log_event(raw: str) -> None:
    # Epic-06 handoff: reminder events include nullable series_id; the whole raw
    # JSON is echoed, so no event-specific parsing is needed to observe it.
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError:
        payload = raw
    log.info("[event] %s", json.dumps(payload, ensure_ascii=False))


class EventListener:
    """Keeps one WSS connection open and reconnects when the device token rotates.

    Epic-11 handoff: ``drop_on_connect`` and :meth:`drop` are local-only fault
    injection; both reuse the existing reconnect loop without a contract change.
    """

    def __init__(
        self,
        url: str,
        token: str,
        *,
        insecure: bool,
        drop_on_connect: bool = False,
    ) -> None:
        self.url = url
        self.token = token
        self.insecure = insecure
        self.drop_on_connect = drop_on_connect
        self._ws: Any | None = None
        self._task: asyncio.Task[None] | None = None
        self._injected_drop = False

    async def drop(self) -> None:
        """Close the live socket; the listen loop reconnects with backoff."""
        if self._ws is None:
            log.warning("[ws] no active connection to drop")
            return
        self._injected_drop = True
        await self._ws.close()
        log.info("[ws] injected WSS drop (Epic-11); reconnect will follow")

    async def start(self) -> None:
        self._task = asyncio.create_task(self._listen())

    async def stop(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def set_token(self, token: str) -> None:
        self.token = token
        if self._ws is not None:
            await self._ws.close()  # the listen loop reconnects with the new token

    async def _listen(self) -> None:
        delay = 1
        ssl_context = ssl.CERT_NONE if self.insecure else None
        while True:
            try:
                async with websockets.connect(
                    self.url,
                    subprotocols=["bearer", self.token],
                    ssl=ssl_context,
                ) as websocket:
                    self._ws = websocket
                    log.info("[ws] connected to %s", self.url)
                    delay = 1
                    if self.drop_on_connect:
                        self.drop_on_connect = False
                        self._injected_drop = True
                        log.info("[ws] injected drop (--drop-wss, Epic-11); exercising reconnect")
                        await websocket.close()
                    async for raw in websocket:
                        log_event(str(raw))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - dev tool must survive disconnects
                if self._injected_drop:
                    self._injected_drop = False
                    log.warning("[ws] injected drop closed the socket; retry in %ss", delay)
                else:
                    log.warning("[ws] disconnected from %s: %s; retry in %ss", self.url, exc, delay)
                log.debug("[ws] disconnect traceback", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
            finally:
                self._ws = None


@dataclass(frozen=True)
class TurnInput:
    """Caller-supplied Turn fields; None means the field is omitted from the body."""

    id: str | None = None
    device_id: str | None = None
    user_text: str | None = None
    intent: str | None = None
    response_text: str | None = None
    created_at: str | None = None


@dataclass
class FakeDevice:
    http: httpx.AsyncClient
    email: str
    password: str
    name: str
    app_version: str
    initial_state: str
    user_token: str = ""
    device_token: str = ""
    device_id: str = ""
    cursor: int = 0
    # Epic-11 handoff: local fault state only; neither value enters a REST/WSS payload.
    held_cursor: int | None = None
    fail_health: bool = False
    listener: EventListener | None = None
    turn_input: TurnInput = field(default_factory=TurnInput)
    last_turn_body: dict[str, object] | None = None
    # Epic-12 handoff: local-only demo state; never part of a request or event.
    phrase_cache: PhraseCache | None = None

    async def _request_with_status(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json_body: dict[str, object] | None = None,
        expected: int | tuple[int, ...] = 200,
    ) -> tuple[int, dict[str, Any] | None]:
        allowed = expected if isinstance(expected, tuple) else (expected,)
        headers = {"Authorization": f"Bearer {token}"} if token else None
        response = await self.http.request(
            method,
            f"{API_PREFIX}{path}",
            headers=headers,
            json=json_body,
        )
        if response.status_code >= 400 and response.status_code in allowed:
            log.debug("%s %s -> HTTP %s (accepted)", method, path, response.status_code)
        else:
            log_call(method, path, json_body, response)
        if response.status_code not in allowed:
            raise ApiError(
                response.status_code,
                response_detail(response),
                f"{method} {API_PREFIX}{path}",
            )
        if response.status_code == 204:
            return response.status_code, None
        return response.status_code, response.json()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json_body: dict[str, object] | None = None,
        expected: int | tuple[int, ...] = 200,
    ) -> dict[str, Any] | None:
        _, body = await self._request_with_status(
            method, path, token=token, json_body=json_body, expected=expected
        )
        return body

    async def _with_refresh(self, call: Callable[[str], Awaitable[T]]) -> T:
        try:
            return await call(self.device_token)
        except ApiError as exc:
            if exc.status_code != 401:
                raise
            log.info("[auth] 401 received, refreshing device token")
            await self.refresh()
            return await call(self.device_token)

    async def bootstrap(self, code: str | None) -> None:
        login = await self._request(
            "POST",
            "/auth/login",
            json_body={"email": self.email, "password": self.password},
        )
        self.user_token = str((login or {})["access_token"])
        log.info("[auth] logged in as %s", self.email)

        pairing_code = code
        if pairing_code is None:
            # Epic-06 handoff: the device requests its own QR without a bearer;
            # the user bearer below only claims it through /auth/pair.
            issued = await self._request("POST", "/auth/pairing-code/device")
            pairing_code = str((issued or {})["code"])
            log.info("[auth] pairing code issued device-side (value redacted)")

        paired = await self._request(
            "POST",
            "/auth/pair",
            token=self.user_token,
            json_body={
                "code": pairing_code,
                "name": self.name,
                "app_version": self.app_version,
            },
        )
        self.device_token = str((paired or {})["access_token"])
        self.device_id = str((paired or {})["device_id"])
        log.info("[auth] paired device %s", self.device_id)
        await self.update_state(self.initial_state)

    async def refresh(self) -> None:
        try:
            renewed = await self._request("POST", "/auth/device/refresh", token=self.device_token)
        except ApiError as exc:
            if exc.detail == "pairing required":
                raise FakeDeviceError("device revoked: a new pairing is required") from exc
            raise
        self.device_token = str((renewed or {})["access_token"])
        if self.listener is not None:
            await self.listener.set_token(self.device_token)
        log.info("[auth] device token renewed")

    async def update_state(self, state: str) -> None:
        async def send(token: str) -> None:
            await self._request(
                "PATCH",
                "/devices/me/state",
                token=token,
                json_body={"state": state, "app_version": self.app_version},
                expected=204,
            )

        await self._with_refresh(send)
        log.info("[state] %s", state)

    async def sync(self) -> None:
        # Epic-11 handoff: a held cursor keeps `since` fixed and never advances
        # locally, simulating changes queued while offline. `cursor-reset`
        # releases it so the next call catches up with GET /sync?since=<cursor>.
        since = self.held_cursor if self.held_cursor is not None else self.cursor

        async def fetch(token: str) -> dict[str, Any]:
            result = await self._request("GET", f"/sync?since={since}", token=token)
            return result or {}

        result = await self._with_refresh(fetch)
        changes = result.get("changes", [])
        if self.held_cursor is not None:
            log.info(
                "[sync] cursor held at %s: %s change(s) seen but not applied "
                "(use `cursor-reset` to catch up)",
                since,
                len(changes),
            )
        else:
            self.cursor = int(result.get("next_cursor", self.cursor))
            log.info("[sync] %s change(s), cursor=%s", len(changes), self.cursor)
        for change in changes:
            log.info("[sync] change %s", json.dumps(change, ensure_ascii=False))

    async def settings(self) -> None:
        async def fetch(token: str) -> dict[str, Any]:
            # Epic-06 handoff: current_principal accepts the device JWT here.
            result = await self._request("GET", "/settings", token=token)
            return result or {}

        result = await self._with_refresh(fetch)
        log.info("[settings] read with device JWT: %s", json.dumps(result, ensure_ascii=False))

    async def record_turn(self, turn_input: TurnInput | None = None) -> None:
        # Epic-08 handoff: POST /turns is the only Turn surface (no WSS topic, no
        # GET). user_id comes from the principal, never from the request body.
        given = turn_input or self.turn_input
        body: dict[str, object] = {}
        for key, value in (
            ("id", given.id),
            ("device_id", given.device_id or self.device_id or None),
            ("user_text", given.user_text),
            ("intent", given.intent),
            ("response_text", given.response_text),
            ("created_at", given.created_at),
        ):
            # "-" is the explicit "omit this field" marker for validation probes.
            if value is not None and value != "-":
                body[key] = value
        if not body:
            log.warning("[turn] no fields supplied: use --turn-* flags / env or `turn ...` args")
            return
        await self._send_turn(body)

    async def retry_turn(self) -> None:
        if self.last_turn_body is None:
            log.warning("[turn] nothing to retry: run `turn` first")
            return
        await self._send_turn(dict(self.last_turn_body))  # same id and payload

    async def _send_turn(self, body: dict[str, object]) -> None:
        if "created_at" in body:
            warn_created_at_offset(str(body["created_at"]))

        async def send(token: str) -> None:
            status_code, result = await self._request_with_status(
                "POST",
                "/turns",
                token=token,
                json_body=body,
                expected=(201, 200, 409, 422),
            )
            meanings = {
                201: "created",
                200: "retry with identical id and payload",
                409: "conflict: same id with different user/payload or device",
                422: "validation error: id/uuid/offset-aware created_at required",
            }
            self.last_turn_body = dict(body)
            log.info(
                "[turn] id=%s device_id=%s HTTP %s %s | request=%s | response=%s",
                body.get("id", "<missing>"),
                body.get("device_id", "<missing>"),
                status_code,
                meanings.get(status_code, "unexpected status"),
                json.dumps(redact(body), ensure_ascii=False),
                json.dumps(redact(result), ensure_ascii=False),
            )

        await self._with_refresh(send)

    async def create_reminder(
        self,
        content: str,
        due_at: str,
        *,
        recurrence: str | None = None,
        reminder_id: str | None = None,
        series_id: str | None = None,
    ) -> dict[str, Any]:
        # Epic-06 handoff: series_id is nullable and part of the idempotency
        # payload; omit it when absent so retries keep the same (null) value.
        chosen_id = reminder_id or str(uuid4())
        body: dict[str, object] = {
            "id": chosen_id,
            "content": content,
            "due_at": due_at,
            "recurrence": recurrence,
            "origin": "device",
        }
        if series_id is not None:
            body["series_id"] = series_id

        async def send(token: str) -> dict[str, Any]:
            # Epic-06 handoff: 201 on first write, 200 on a retry with the same id.
            status, result = await self._request_with_status(
                "POST", "/reminders", token=token, json_body=body, expected=(201, 200)
            )
            outcome = "created" if status == 201 else "retry (existing id)"
            log.info("[reminder] id=%s series_id=%s %s", chosen_id, series_id, outcome)
            return result or {}

        return await self._with_refresh(send)

    async def get_reminder(self, reminder_id: str) -> dict[str, Any]:
        async def send(token: str) -> dict[str, Any]:
            result = await self._request("GET", f"/reminders/{reminder_id}", token=token)
            return result or {}

        return await self._with_refresh(send)

    async def create_next_occurrence(self, parent_id: str, due_at: str) -> None:
        # Epic-06 handoff: the device expands the series locally — new UUID,
        # same content/recurrence/series_id as the parent, new due_at.
        parent = await self.get_reminder(parent_id)
        series_id = parent.get("series_id")
        if not series_id:
            log.warning("[reminder] %s has no series_id; nothing to expand", parent_id)
            return
        recurrence = parent.get("recurrence")
        await self.create_reminder(
            str(parent["content"]),
            due_at,
            recurrence=str(recurrence) if recurrence else None,
            series_id=str(series_id),
        )

    async def update_reminder(
        self,
        reminder_id: str,
        content: str,
        due_at: str,
        *,
        recurrence: str | None = None,
        expected_version: int | None = None,
        series_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, object] = {
            "content": content,
            "due_at": due_at,
            "recurrence": recurrence,
            "expected_version": expected_version,
        }
        # Epic-06 handoff: omitting series_id keeps the occurrence in its series;
        # only an explicit value can move it to another one.
        if series_id is not None:
            body["series_id"] = series_id

        async def send(token: str) -> dict[str, Any]:
            result = await self._request(
                "PATCH", f"/reminders/{reminder_id}", token=token, json_body=body
            )
            log.info("[reminder] updated %s", reminder_id)
            return result or {}

        return await self._with_refresh(send)

    async def delete_reminder(self, reminder_id: str) -> None:
        path = f"/reminders/{reminder_id}"

        async def send(token: str) -> None:
            status, _ = await self._request_with_status(
                "DELETE", path, token=token, expected=(204, 404)
            )
            if status == 404:
                log.info("[reminder] %s already deleted (tombstone)", reminder_id)
            else:
                log.info("[reminder] deleted %s", reminder_id)

        await self._with_refresh(send)

    async def snooze_reminder(
        self,
        reminder_id: str,
        snooze_until: str,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, object] = {
            "snooze_until": snooze_until,
            "expected_version": expected_version,
        }

        async def send(token: str) -> dict[str, Any]:
            result = await self._request(
                "POST",
                f"/reminders/{reminder_id}/snooze",
                token=token,
                json_body=body,
            )
            log.info("[reminder] snoozed %s until %s", reminder_id, snooze_until)
            return result or {}

        return await self._with_refresh(send)

    async def mark_done(self, reminder_id: str) -> dict[str, Any] | None:
        async def send(token: str) -> dict[str, Any] | None:
            result = await self._request(
                "POST", f"/reminders/{reminder_id}/done", token=token, expected=(200, 204)
            )
            log.info("[reminder] done %s", reminder_id)
            return result

        return await self._with_refresh(send)

    async def report_fire(
        self, reminder_id: str, fire_id: str, fired_at: str | None = None
    ) -> None:
        body: dict[str, object] = {
            "fire_id": fire_id,
            "fired_at": fired_at or datetime.now(UTC).isoformat(),
        }

        async def send(token: str) -> None:
            await self._request(
                "POST",
                f"/reminders/{reminder_id}/fires",
                token=token,
                json_body=body,
                expected=204,
            )
            log.info("[fire] reported %s for %s", fire_id, reminder_id)

        await self._with_refresh(send)

    async def fire_auto(self, reminder_id: str, due_at: str, version: int) -> None:
        # Epic-06 handoff: same canonical uuid5 formula as backend/scheduler.
        fire_id = canonical_fire_id(UUID(reminder_id), datetime.fromisoformat(due_at), version)
        log.info("[fire] canonical fire_id=%s for %s v%s", fire_id, reminder_id, version)
        await self.report_fire(reminder_id, str(fire_id))


def _check_args(args: list[str], minimum: int, usage: str, maximum: int | None = None) -> bool:
    if len(args) < minimum or (maximum is not None and len(args) > maximum):
        log.warning("Use: %s", usage)
        return False
    return True


def _optional_version(value: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"version must be an integer, got {value!r}") from exc


def _split_version(values: list[str]) -> tuple[list[str], int | None]:
    if values and values[-1].isdigit():
        return values[:-1], int(values[-1])
    return values, None


async def interactive_loop(device: FakeDevice) -> None:
    log.info("Commands: %s", COMMAND_HELP)
    while True:
        try:
            line = await asyncio.to_thread(input, "mock> ")
        except (EOFError, KeyboardInterrupt):
            log.info("exiting interactive mode")
            return
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            log.warning("could not parse command: %s", exc)
            continue
        if not parts:
            continue
        command, args = parts[0], parts[1:]
        try:
            match command:
                case "state":
                    usage = "state <NAME>"
                    if not _check_args(args, 1, usage, 1):
                        continue
                    if args[0] not in STATES:
                        log.warning("Use: %s (one of: %s)", usage, ", ".join(STATES))
                        continue
                    await device.update_state(args[0])
                case "sync":
                    await device.sync()
                case "health":
                    probe = await probe_health(device.http, fail=device.fail_health)
                    if probe.ok:
                        log.info("[health] probe ok; no injected failure active")
                    else:
                        log.error("[health] probe failed: %s", probe.detail)
                case "health-fail":
                    # Epic-11 handoff: local-only toggle; no health endpoint changes.
                    if not args:
                        device.fail_health = not device.fail_health
                    elif len(args) == 1 and args[0] in {"on", "off"}:
                        device.fail_health = args[0] == "on"
                    else:
                        log.warning("Use: health-fail [on|off]")
                        continue
                    log.info("[health] injected failure: %s", "on" if device.fail_health else "off")
                    probe = await probe_health(device.http, fail=device.fail_health)
                    log.info("[health] probe after toggle: %s", "ok" if probe.ok else probe.detail)
                case "wss-drop":
                    if device.listener is None:
                        log.warning("[ws] no listener configured; nothing to drop")
                        continue
                    await device.listener.drop()
                case "cursor-hold":
                    if len(args) > 1:
                        log.warning("Use: cursor-hold [value]")
                        continue
                    if args:
                        try:
                            value = int(args[0])
                        except ValueError:
                            log.warning("cursor-hold value must be an integer: %r", args[0])
                            continue
                    else:
                        value = device.cursor
                    if value < 0:
                        log.warning("cursor-hold value must be >= 0")
                        continue
                    device.held_cursor = value
                    log.info(
                        "[sync] cursor held at %s (Epic-11); `sync` keeps since=N "
                        "until `cursor-reset`",
                        value,
                    )
                case "cursor-reset":
                    if device.held_cursor is None:
                        log.warning("[sync] no held cursor to reset (use `cursor-hold` first)")
                        continue
                    device.cursor = device.held_cursor
                    device.held_cursor = None
                    log.info("[sync] cursor reset to %s; next `sync` catches up", device.cursor)
                case "settings":
                    await device.settings()
                case "refresh":
                    await device.refresh()
                case "create":
                    usage = 'create "<content>" <due_at_iso>'
                    if not _check_args(args, 2, usage):
                        continue
                    await device.create_reminder(" ".join(args[:-1]), args[-1])
                case "create-id":
                    usage = 'create-id <uuid> "<content>" <due_at_iso>'
                    if not _check_args(args, 3, usage):
                        continue
                    await device.create_reminder(
                        " ".join(args[1:-1]), args[-1], reminder_id=args[0]
                    )
                case "create-next":
                    usage = "create-next <parent_uuid> <new_due_at_iso>"
                    if not _check_args(args, 2, usage, 2):
                        continue
                    await device.create_next_occurrence(args[0], " ".join(args[1:]))
                case "update":
                    usage = 'update <uuid> "<content>" <due_at_iso> [version]'
                    if not _check_args(args, 3, usage):
                        continue
                    tail, version = _split_version(args[2:])
                    if not _check_args(tail, 2, usage):
                        continue
                    await device.update_reminder(
                        args[0], " ".join(tail[:-1]), tail[-1], expected_version=version
                    )
                case "delete":
                    usage = "delete <uuid>"
                    if not _check_args(args, 1, usage, 1):
                        continue
                    await device.delete_reminder(args[0])
                case "snooze":
                    usage = "snooze <uuid> <snooze_until_iso> [version]"
                    if not _check_args(args, 2, usage):
                        continue
                    tail, version = _split_version(args[1:])
                    if not _check_args(tail, 1, usage):
                        continue
                    await device.snooze_reminder(args[0], " ".join(tail), expected_version=version)
                case "done":
                    usage = "done <uuid>"
                    if not _check_args(args, 1, usage, 1):
                        continue
                    await device.mark_done(args[0])
                case "fire":
                    usage = "fire <uuid> <fire_id> [fired_at_iso]"
                    if not _check_args(args, 2, usage):
                        continue
                    fired_at = " ".join(args[2:]) or None
                    await device.report_fire(args[0], args[1], fired_at)
                case "fire-auto":
                    usage = "fire-auto <uuid> <due_at_iso> <version>"
                    if not _check_args(args, 3, usage, 3):
                        continue
                    version = _optional_version(args[-1])
                    due_at = " ".join(args[1:-1])
                    if not due_at:
                        log.warning("Use: %s", usage)
                        continue
                    await device.fire_auto(args[0], due_at, version)
                case "turn":
                    # Epic-08 handoff: bare `turn` uses the configured CLI/env values.
                    if not args:
                        await device.record_turn()
                        continue
                    if not _check_args(args, 5, TURN_USAGE, 6):
                        continue
                    await device.record_turn(
                        TurnInput(
                            id=None if args[0] == "-" else args[0],
                            device_id=args[5] if len(args) == 6 else None,
                            user_text=args[1],
                            intent=args[2],
                            response_text=args[3],
                            created_at=args[4],
                        )
                    )
                case "turn-retry":
                    await device.retry_turn()
                case "timings":
                    # Epic-12 handoff: local simulation only; no timing is measured.
                    if args:
                        log.warning("Use: timings (no arguments)")
                        continue
                    log_timing_sample()
                case "cache-check":
                    phrase = " ".join(args)
                    if not phrase:
                        log.warning('Use: cache-check "<texto>"')
                        continue
                    if device.phrase_cache is None:
                        log.warning("[cache] LOCAL cache demo is off (use --cache-phrase)")
                        continue
                    device.phrase_cache.check(phrase)
                case "cache-stats":
                    if args:
                        log.warning("Use: cache-stats (no arguments)")
                        continue
                    if device.phrase_cache is None:
                        log.warning("[cache] LOCAL cache demo is off (use --cache-phrase)")
                        continue
                    log.info(
                        "[cache] LOCAL cache entries=%s/%s (no synthesis, nothing on the wire)",
                        device.phrase_cache.size,
                        device.phrase_cache.max_entries,
                    )
                case "cache-seed":
                    phrase = " ".join(args)
                    if not phrase:
                        log.warning('Use: cache-seed "<texto>"')
                        continue
                    if device.phrase_cache is None:
                        log.warning("[cache] LOCAL cache demo is off (use --cache-phrase)")
                        continue
                    device.phrase_cache.add(phrase)
                    log.info("[cache] seeded %r in the LOCAL cache (no synthesis)", phrase)
                case "help":
                    log.info("Commands: %s", COMMAND_HELP)
                case "quit":
                    return
                case "":
                    continue
                case _:
                    log.warning("Unknown command: %s", command)
        except ValueError as exc:
            log.warning("invalid arguments for %s: %s", command, exc)
        except FakeDeviceError as exc:
            log.error("command %s failed: %s", command, exc)


async def demo_loop(device: FakeDevice, seconds: int) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    index = 0
    while loop.time() < deadline:
        await device.update_state(DEMO_STATES[index % len(DEMO_STATES)])
        await device.sync()
        index += 1
        await asyncio.sleep(2)


async def run(args: argparse.Namespace) -> None:
    if args.simulate_timings:
        # Epic-12 handoff: deterministic local sample, printed even if the backend
        # is unreachable. It is never derived from a real request or event.
        log_timing_sample()
    ws_url = args.ws_url or derive_ws_url(args.base_url)
    async with httpx.AsyncClient(
        base_url=args.base_url, timeout=10, verify=not args.insecure
    ) as http:
        if args.hold_cursor is not None and args.hold_cursor < 0:
            raise FakeDeviceError("--hold-cursor must be >= 0")
        probe = await probe_health(http, fail=args.fail_health)
        if not probe.ok and not args.fail_health:
            if probe.unreachable:
                raise FakeDeviceError(
                    f"no se pudo conectar a {args.base_url}. "
                    "Arranca el backend con `cd nova-backapp && docker compose up --build` "
                    "o revisa --base-url / --ws-url."
                )
            raise FakeDeviceError(
                f"el backend en {args.base_url} respondió {probe.detail} en /health"
            )
        if not probe.ok:
            log.warning(
                "[health] injected outage active (--fail-health, Epic-11); continuing "
                "so recovery can be demoed (`health-fail off` then `health`)"
            )

        device = FakeDevice(
            http=http,
            email=args.email,
            password=get_password(args),
            name=args.name,
            app_version=args.app_version,
            initial_state=args.state,
            held_cursor=args.hold_cursor,
            fail_health=args.fail_health,
            turn_input=TurnInput(
                id=args.turn_id,
                device_id=args.turn_device_id,
                user_text=args.turn_user_text,
                intent=args.turn_intent,
                response_text=args.turn_response_text,
                created_at=args.turn_created_at,
            ),
            phrase_cache=PhraseCache(args.cache_phrase) if args.cache_phrase else None,
        )
        if device.phrase_cache is not None:
            log.info(
                "[cache] LOCAL cache seeded with %r (Epic-12; no synthesis, no wire change)",
                args.cache_phrase,
            )
        await device.bootstrap(args.code)
        if args.force_error:
            # Epic-11 handoff: forced ERROR reuses PATCH /devices/me/state; no new
            # event, state or field is introduced.
            log.warning("[fault] --force-error: publishing device.state=ERROR (Epic-11)")
            await device.update_state("ERROR")

        listener = EventListener(
            ws_url,
            device.device_token,
            insecure=args.insecure,
            drop_on_connect=args.drop_wss,
        )
        device.listener = listener
        await listener.start()
        try:
            if args.demo:
                await demo_loop(device, args.seconds)
            else:
                await interactive_loop(device)
        finally:
            await listener.stop()


def main() -> None:
    args = parse_args()
    configure_logging(args.verbose)
    if args.insecure:
        log.warning("TLS verification disabled (development only)")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        log.info("bye")
    except FakeDeviceError as exc:
        log.error("failed: %s", exc)
        log.debug("failure traceback", exc_info=True)
        raise SystemExit(1) from None
    except httpx.RequestError as exc:
        log.error("conexión perdida con %s: %s", args.base_url, exc)
        raise SystemExit(1) from None
    except Exception as exc:  # noqa: BLE001 - dev tool should report, not crash silently
        log.error("unexpected failure: %s: %s", type(exc).__name__, exc)
        log.debug("unexpected failure traceback", exc_info=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
