"""Regenerate the Bruno collection in api-docs/ from FastAPI's OpenAPI schema.

Usage (from nova-backapp/): uv run python scripts/generate_api_docs.py

The OpenAPI document is generated from the routes; this script only translates it into
Bruno's file layout. Never edit api-docs/ by hand.
"""

import json
from http import HTTPStatus
from pathlib import Path
from typing import Any

from nova.bootstrap import Container
from nova.infrastructure.config import Settings
from nova.interface.http.app import create_app

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "api-docs" / "Nova Assistant Backend"
SETTINGS_BLOCK = [
    "settings:",
    "  encodeUrl: true",
    "  timeout: 0",
    "  followRedirects: true",
    "  maxRedirects: 5",
    "  forwardAuthorizationHeader: false",
]
VALIDATION_BODY = {"detail": [{"loc": [], "msg": "", "type": "", "input": "", "ctx": {}}]}


def _sample(
    schema: dict[str, Any],
    components: dict[str, Any],
    depth: int = 0,
    key: str = "",
    for_request: bool = False,
) -> Any:
    if depth > 10:
        return ""
    if "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        return _sample(components.get(name, {}), components, depth + 1, key, for_request)
    for keyword in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(keyword)
        if branches:
            usable = [branch for branch in branches if branch.get("type") != "null"]
            branch = usable[0] if usable else branches[0]
            return _sample(branch, components, depth + 1, key, for_request)
    if "enum" in schema:
        return schema["enum"][0]
    if for_request:
        if key == "email" and schema.get("format") == "email":
            return "a@a.com"
        if key == "password":
            return "12345678"
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        return {
            str(name): _sample(property_schema, components, depth + 1, str(name), for_request)
            for name, property_schema in schema.get("properties", {}).items()
        }
    if kind == "array":
        return [_sample(schema.get("items", {}), components, depth + 1, key, for_request)]
    if for_request:
        return ""
    if kind in ("integer", "number"):
        return 0
    if kind == "boolean":
        return False
    return ""


def _schema_for_response(response: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    content = response.get("content", {})
    media = content.get("application/json") or next(iter(content.values()), {})
    return media.get("schema", {})


def _bruno_url(path: str) -> str:
    for name in path.split("/"):
        if name.startswith("{") and name.endswith("}"):
            path = path.replace(name, f":{name[1:-1]}")
    return "{{baseUrl}}" + path


def _param_lines(params: list[dict[str, Any]], indent: str) -> list[str]:
    lines: list[str] = []
    if not params:
        return lines
    lines.append(f"{indent}params:")
    for param in params:
        where = param.get("in", "query")
        default = param.get("schema", {}).get("default", "")
        lines.append(f"{indent}  - name: {param['name']}")
        lines.append(f'{indent}    value: "{default}"')
        lines.append(f"{indent}    type: {where}")
    return lines


def _json_block(value: Any, indent: str) -> list[str]:
    if value == {} or value == []:
        return [f'{indent}data: "{json.dumps(value, separators=(",", ":"))}"']
    lines = [f"{indent}data: |-"]
    lines.extend(f"{indent}  {line}" for line in json.dumps(value, indent=2).splitlines())
    return lines


def _http_block(
    method: str,
    url: str,
    params: list[dict[str, Any]],
    body: Any,
    secured: bool,
    indent: str = "",
) -> list[str]:
    lines = [
        f'{indent}url: "{url}"',
        *_param_lines(params, indent),
    ]
    if body is not None:
        lines.extend([f"{indent}body:", f"{indent}  type: json", *_json_block(body, f"{indent}  ")])
    if secured:
        lines.extend(
            [
                f"{indent}auth:",
                f"{indent}  type: bearer",
                f'{indent}  token: "{{{{token}}}}"',
            ]
        )
    else:
        lines.append(f"{indent}auth: inherit")
    return lines


def _render(
    name: str,
    tag: str,
    seq: int,
    method: str,
    path: str,
    operation: dict[str, Any],
    components: dict[str, Any],
    *,
    first: bool,
) -> str:
    url = _bruno_url(path)
    params = list(operation.get("parameters", []))
    body: Any = None
    if "requestBody" in operation:
        body_schema = _schema_for_response(operation["requestBody"], components)
        body = _sample(body_schema, components, for_request=True)
    secured = bool(operation.get("security"))

    lines = [
        "info:",
        f"  name: {name}",
        "  type: http",
        f"  seq: {seq}",
        "  tags:",
        f"    - {tag}",
        "",
        "http:",
        f"  method: {method.upper()}",
        *_http_block(method, url, params, body, secured, "  "),
    ]
    if first:
        lines.extend(
            [
                "",
                "runtime:",
                "  variables:",
                "    - name: baseUrl",
                "      value: localhost",
            ]
        )
    lines.extend(["", *SETTINGS_BLOCK, "", "examples:"])

    for status_text, response in sorted(operation.get("responses", {}).items()):
        status = int(status_text)
        if status not in (200, 201, 204, 422):
            continue
        lines.extend(
            [
                f"  - name: {status} Response",
                f"    description: {response.get('description', '')}",
                "    request:",
                f'      url: "{url}"',
                f"      method: {method.upper()}",
                *_param_lines(params, "      "),
            ]
        )
        if body is not None:
            lines.extend(["      body:", "        type: json", *_json_block(body, "        ")])
        lines.extend(["    response:", f"      status: {status}"])
        phrase = "Unprocessable Entity" if status == 422 else HTTPStatus(status).phrase
        lines.append(f"      statusText: {phrase}")
        if status != 204:
            lines.extend(
                [
                    "      headers:",
                    "        - name: Content-Type",
                    "          value: application/json",
                ]
            )
        lines.append("      body:")
        if status == 204:
            lines.extend(["        type: text", '        data: ""'])
        elif status == 422:
            lines.extend(["        type: json", *_json_block(VALIDATION_BODY, "        ")])
        else:
            sample = _sample(_schema_for_response(response, components), components)
            lines.extend(["        type: json", *_json_block(sample, "        ")])
    return "\n".join(lines) + "\n"


def main() -> None:
    settings = Settings(
        _env_file=None,
        fcm_enabled=False,
        jwt_private_key_path="unused",
        jwt_public_key_path="unused",
    )
    container = Container(
        settings=settings,
        database=None,  # type: ignore[arg-type]
        redis=None,  # type: ignore[arg-type]
        clock=None,  # type: ignore[arg-type]
        hasher=None,  # type: ignore[arg-type]
        tokens=None,  # type: ignore[arg-type]
        publisher=None,  # type: ignore[arg-type]
        push=None,  # type: ignore[arg-type]
        rate_limiter=None,  # type: ignore[arg-type]
    )
    schema = create_app(settings=settings, container=container).openapi()
    components = schema.get("components", {}).get("schemas", {})
    DOCS.mkdir(parents=True, exist_ok=True)

    counters: dict[str, int] = {}
    first = True
    for path, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            tag = operation.get("tags", ["general"])[0]
            counters[tag] = counters.get(tag, 0) + 1
            folder = DOCS / tag
            folder.mkdir(parents=True, exist_ok=True)
            name = operation.get("summary", path)
            content = _render(
                name,
                tag,
                counters[tag],
                method,
                path,
                operation,
                components,
                first=first,
            )
            (folder / f"{name}.yml").write_text(content, encoding="utf-8")
            first = False

    for tag in counters:
        (DOCS / tag / "folder.yml").write_text(
            f"info:\n  name: {tag}\n  type: folder\n\nrequest:\n  auth: inherit\n",
            encoding="utf-8",
        )
    print(f"Generated {sum(counters.values())} requests from OpenAPI in {DOCS}")


if __name__ == "__main__":
    main()
