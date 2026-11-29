# Nova Backend

Backend FastAPI para el Asistente Tecnológico Inteligente: REST + OpenAPI, WebSocket,
PostgreSQL, Redis, APScheduler y FCM, organizado en capas DDD.

## Estructura

```
src/nova/domain        entidades, value objects y eventos (sin frameworks)
src/nova/application   casos de uso y puertos (Protocol)
src/nova/infrastructure adaptadores: SQLAlchemy, Redis, FCM, JWT, APScheduler
src/nova/interface     routers HTTP, WebSockets y esquemas
```

Las dependencias apuntan hacia adentro: `interface → application → domain` e
`infrastructure → application → domain`. Ver `AGENTS.md`.

## Arranque local

```bash
uv sync
cp .env.example .env
./scripts/generate_dev_keys.sh
docker compose up --build
```

Coloca tu cuenta de servicio de Firebase en `secrets/firebase-service-account.json`
(o usa `FIREBASE_CREDENTIALS_JSON` con el JSON en base64). Nunca subas estos archivos.

- API: `https://localhost/api/v1`
- OpenAPI: `https://localhost/openapi.json`
- Docs: `https://localhost/docs`
- WebSocket: `wss://localhost/ws/v1/events` con `Sec-WebSocket-Protocol: bearer, <jwt>`

## Mock de dispositivo (solo desarrollo)

`scripts/fake_device.py` simula el emparejamiento y el cliente REST/WSS del Raspberry Pi sin
hardware. La contraseña se pide por prompt o se lee de `NOVA_MOCK_PASSWORD` (nunca se guarda
en el script).

```bash
uv run python scripts/fake_device.py --email owner@example.com --demo
```

Por defecto usa `http://127.0.0.1:8000` y deriva el WSS de ahí. Los fallos se registran con
timestamp, método/ruta, cuerpo completo de la respuesta y el request redactado: `password`,
tokens y código de emparejamiento nunca se imprimen. Añade `--verbose` para ver también las
llamadas correctas y el traceback completo.

El agente `mock-server` mantiene este script sincronizado cuando el backend cambia los
contratos REST/WSS (por ejemplo, al implementar una nueva épica).

## Calidad

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
docker compose config
```
