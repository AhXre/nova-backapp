"""Development-only fake Raspberry Pi client for the Nova backend.

It walks the real REST + WebSocket contract (pairing, device token, state updates,
sync and live events) without any hardware or device/ code. Passwords are never
stored here: they come from an env var or an interactive prompt.

Example:
    uv run python scripts/fake_device.py --email owner@example.com --demo --verbose
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import ssl
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlparse

import httpx
import websockets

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
SENSITIVE_KEYS = frozenset(
    {"password", "access_token", "refresh_token", "token", "authorization", "code"}
)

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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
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
        help="Use an already issued pairing code instead of issuing one with the user token",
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
    return parser.parse_args()


def derive_ws_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{WS_PATH}"


def get_password(args: argparse.Namespace) -> str:
    password = os.environ.get(args.password_env)
    return password if password else getpass.getpass(f"Password for {args.email}: ")


def log_event(raw: str) -> None:
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError:
        payload = raw
    log.info("[event] %s", json.dumps(payload, ensure_ascii=False))


class EventListener:
    """Keeps one WSS connection open and reconnects when the device token rotates."""

    def __init__(self, url: str, token: str, *, insecure: bool) -> None:
        self.url = url
        self.token = token
        self.insecure = insecure
        self._ws: Any | None = None
        self._task: asyncio.Task[None] | None = None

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
                    async for raw in websocket:
                        log_event(str(raw))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - dev tool must survive disconnects
                log.warning("[ws] disconnected from %s: %s; retry in %ss", self.url, exc, delay)
                log.debug("[ws] disconnect traceback", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
            finally:
                self._ws = None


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
    listener: EventListener | None = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json_body: dict[str, object] | None = None,
        expected: int = 200,
    ) -> dict[str, Any] | None:
        headers = {"Authorization": f"Bearer {token}"} if token else None
        response = await self.http.request(
            method,
            f"{API_PREFIX}{path}",
            headers=headers,
            json=json_body,
        )
        log_call(method, path, json_body, response)
        if response.status_code != expected:
            raise ApiError(
                response.status_code,
                response_detail(response),
                f"{method} {API_PREFIX}{path}",
            )
        return response.json() if expected != 204 else None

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
            issued = await self._request("POST", "/auth/pairing-code", token=self.user_token)
            pairing_code = str((issued or {})["code"])
            log.info("[auth] pairing code issued (value redacted)")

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
        async def fetch(token: str) -> dict[str, Any]:
            result = await self._request("GET", f"/sync?since={self.cursor}", token=token)
            return result or {}

        result = await self._with_refresh(fetch)
        changes = result.get("changes", [])
        self.cursor = int(result.get("next_cursor", self.cursor))
        log.info("[sync] %s change(s), cursor=%s", len(changes), self.cursor)
        for change in changes:
            log.info("[sync] change %s", json.dumps(change, ensure_ascii=False))

    async def settings(self) -> None:
        async def fetch(token: str) -> dict[str, Any]:
            result = await self._request("GET", "/settings", token=token)
            return result or {}

        log.info("[settings] %s", json.dumps(await self._with_refresh(fetch), ensure_ascii=False))


async def interactive_loop(device: FakeDevice) -> None:
    log.info("Commands: state <NAME> | sync | settings | refresh | help | quit")
    while True:
        try:
            line = await asyncio.to_thread(input, "mock> ")
        except (EOFError, KeyboardInterrupt):
            log.info("exiting interactive mode")
            return
        command, _, argument = line.strip().partition(" ")
        match command:
            case "state":
                if argument not in STATES:
                    log.error("Use one of: %s", ", ".join(STATES))
                    continue
                await device.update_state(argument)
            case "sync":
                await device.sync()
            case "settings":
                await device.settings()
            case "refresh":
                await device.refresh()
            case "help":
                log.info("Commands: state <NAME> | sync | settings | refresh | help | quit")
            case "quit":
                return
            case "":
                continue
            case _:
                log.error("Unknown command: %s", command)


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
    ws_url = args.ws_url or derive_ws_url(args.base_url)
    async with httpx.AsyncClient(
        base_url=args.base_url, timeout=10, verify=not args.insecure
    ) as http:
        try:
            health = await http.get(f"{API_PREFIX}/health")
        except httpx.RequestError as exc:
            log.error("GET %s/health failed: %s", API_PREFIX, exc)
            raise FakeDeviceError(
                f"no se pudo conectar a {args.base_url}. "
                "Arranca el backend con `cd nova-backapp && docker compose up --build` "
                "o revisa --base-url / --ws-url."
            ) from exc
        log_call("GET", "/health", None, health)
        if health.status_code != 200:
            raise FakeDeviceError(
                f"el backend en {args.base_url} respondió {describe_response(health)} en /health"
            )
        log.info("[http] backend health ok at %s", args.base_url)

        device = FakeDevice(
            http=http,
            email=args.email,
            password=get_password(args),
            name=args.name,
            app_version=args.app_version,
            initial_state=args.state,
        )
        await device.bootstrap(args.code)

        listener = EventListener(ws_url, device.device_token, insecure=args.insecure)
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
