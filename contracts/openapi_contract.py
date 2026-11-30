"""The contract between the HTTP services and the frontend.

Two files in this folder describe it:

* <service>.openapi.json   - snapshot of `app.openapi()` of each service, committed.
* frontend-fields.json     - every endpoint frontend/src/api/client.js calls and the response
                             fields the pages actually read.

The service tests (<service>/tests/test_contract.py) fail when the snapshot is stale and when
the live schema lacks a field the frontend reads. `python contracts/openapi_contract.py`
(CI job "contracts") checks the committed files against each other and against client.js,
using only the standard library.

Update a snapshot after an intended API change:
    cd <service> && UPDATE_CONTRACTS=1 .venv/bin/python -m pytest tests/test_contract.py -k snapshot
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
from pathlib import Path

CONTRACTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = CONTRACTS_DIR.parent
CLIENT_JS = REPO_ROOT / "frontend" / "src" / "api" / "client.js"
FIELDS_FILE = CONTRACTS_DIR / "frontend-fields.json"
SERVICES = ("backend", "games-service")
UPDATE_ENV = "UPDATE_CONTRACTS"

NUMERIC = {"integer", "number"}


# --- snapshots ----------------------------------------------------------------------------


def snapshot_path(service: str) -> Path:
    return CONTRACTS_DIR / f"{service}.openapi.json"


def render(spec: dict) -> str:
    """Stable text: sorted keys, 2-space indent, trailing newline."""
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def update_command(service: str) -> str:
    return f"cd {service} && {UPDATE_ENV}=1 .venv/bin/python -m pytest tests/test_contract.py -k snapshot"


def check_snapshot(service: str, spec: dict) -> str | None:
    """None if the committed snapshot matches `spec`; else a message for the failed test.

    With UPDATE_CONTRACTS=1 the snapshot is rewritten instead.
    """
    path = snapshot_path(service)
    current = render(spec)
    if os.environ.get(UPDATE_ENV):
        path.write_text(current, encoding="utf-8")
        return None
    if not path.exists():
        return f"{path} does not exist. Create it: {update_command(service)}"
    committed = path.read_text(encoding="utf-8")
    if committed == current:
        return None
    diff = list(
        difflib.unified_diff(
            committed.splitlines(), current.splitlines(), "committed snapshot", "app.openapi()", lineterm="", n=2
        )
    )
    shown = "\n".join(diff[:60]) + (f"\n... ({len(diff) - 60} more diff lines)" if len(diff) > 60 else "")
    return (
        f"The API of {service} changed but {path.name} was not updated.\n"
        f"If the change is intended, update the snapshot and commit it:\n"
        f"    {update_command(service)}\n"
        f"Then check that the frontend still gets what it reads (frontend-fields.json).\n\n{shown}"
    )


# --- the list of fields the frontend reads ------------------------------------------------


def load_entries() -> list[dict]:
    return json.loads(FIELDS_FILE.read_text(encoding="utf-8"))["endpoints"]


def norm_path(path: str) -> str:
    """'/api/users/{steam_id}/library' -> '/api/users/{}/library'"""
    return re.sub(r"\{[^}]*\}", "{}", path)


def entry_key(entry: dict) -> str:
    return f"{entry['method'].upper()} {norm_path(entry['path'])}"


def validate_entries(entries: list[dict]) -> list[str]:
    problems, seen = [], set()
    for entry in entries:
        for key in ("service", "method", "path"):
            if key not in entry:
                problems.append(f"frontend-fields.json: entry without '{key}': {entry}")
        if not {"service", "method", "path"} <= entry.keys():
            continue
        key = entry_key(entry)
        if entry["service"] not in SERVICES:
            problems.append(f"{key}: unknown service '{entry['service']}' (expected one of {SERVICES})")
        if key in seen:
            problems.append(f"{key}: listed twice")
        seen.add(key)
        if entry.get("kind") == "navigation" and "fields" in entry:
            problems.append(f"{key}: a navigation entry has no response fields")
        if "fields_like" in entry and "fields" in entry:
            problems.append(f"{key}: use either 'fields' or 'fields_like'")
        if entry.get("kind") != "navigation" and "fields" not in entry and "fields_like" not in entry:
            if entry.get("status", "200") != "204":
                problems.append(f"{key}: no 'fields' (only a 204 answer or a navigation may have none)")
    return problems


# --- reading a response schema ------------------------------------------------------------


def deref(spec: dict, schema: dict) -> dict:
    while "$ref" in schema:
        node = spec
        for part in schema["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        schema = node
    return schema


def unwrap(spec: dict, schema: dict) -> tuple[list[dict], bool]:
    """Resolve $ref/anyOf/allOf: (the non-null alternatives, can it be null)."""
    schema = deref(spec, schema)
    nullable = bool(schema.get("nullable"))
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            variants: list[dict] = []
            for sub in schema[key]:
                sub_variants, sub_nullable = unwrap(spec, sub)
                variants += sub_variants
                nullable = nullable or sub_nullable
            return variants, nullable
    type_ = schema.get("type")
    if isinstance(type_, list):
        nullable = nullable or "null" in type_
        return [{**schema, "type": t} for t in type_ if t != "null"], nullable
    if type_ == "null":
        return [], True
    return [schema], nullable


def describe(variants: list[dict]) -> str:
    return " | ".join(sorted({str(v.get("type", "untyped")) for v in variants})) or "null"


def locate(spec: dict, root: dict, path: str) -> tuple[list[dict], bool, str | None]:
    """Follow 'games[].achievements.pct' through the schema.

    Returns (alternatives of the final node, may be null or absent, error). A field that is
    not in `required` counts as possibly absent.
    """
    variants, nullable = unwrap(spec, root)
    optional = False
    walked = "<response>"
    for part in path.split("."):
        match = re.fullmatch(r"([A-Za-z_]\w*)?((?:\[\])*)", part)
        if match is None:
            return [], False, f"bad field path '{path}'"
        name, brackets = match.groups()
        if name:
            found, optional = [], False
            for variant in variants:
                props = variant.get("properties", {})
                if name in props:
                    found.append((props[name], name not in variant.get("required", [])))
            if not found:
                have = sorted({p for v in variants for p in v.get("properties", {})})
                return [], False, f"no field '{name}' in {walked} (it is {describe(variants)}; fields: {have})"
            variants, nullable, optional = [], False, any(opt for _, opt in found)
            for sub, _ in found:
                sub_variants, sub_nullable = unwrap(spec, sub)
                variants += sub_variants
                nullable = nullable or sub_nullable
            walked += f".{name}"
        for _ in range(len(brackets) // 2):
            items = [v["items"] for v in variants if v.get("type") == "array" and "items" in v]
            if not items:
                return [], False, f"{walked} is {describe(variants)}, not an array (path '{path}')"
            variants, nullable, optional = [], False, False
            for sub in items:
                sub_variants, sub_nullable = unwrap(spec, sub)
                variants += sub_variants
                nullable = nullable or sub_nullable
            walked += "[]"
    return variants, nullable or optional, None


def type_matches(expected: str, variants: list[dict]) -> bool:
    if not variants:
        return False
    for variant in variants:
        actual = variant.get("type")
        if expected == "number":
            ok = actual in NUMERIC
        else:
            ok = actual == expected
        if not ok:
            return False
    return True


def parse_decl(decl: str | dict) -> tuple[str, bool, list]:
    """'integer?' -> ('integer', tolerates null, []). A dict adds 'values'."""
    raw, values = (decl, []) if isinstance(decl, str) else (decl["type"], decl.get("values", []))
    return raw.rstrip("?"), raw.endswith("?"), values


# --- checks ---------------------------------------------------------------------------------


def find_operation(spec: dict, method: str, path: str) -> dict | None:
    for spec_path, item in spec.get("paths", {}).items():
        if norm_path(spec_path) == norm_path(path) and method.lower() in item:
            return item[method.lower()]
    return None


def check_entry(spec: dict, entry: dict, by_key: dict[str, dict]) -> list[str]:
    key = entry_key(entry)
    op = find_operation(spec, entry["method"], entry["path"])
    if op is None:
        return [f"{key}: the frontend calls it, but {entry['service']}'s schema has no such endpoint"]
    problems = []

    declared_query = set(entry.get("query", []))
    schema_query = {p["name"]: p for p in op.get("parameters", []) if p.get("in") == "query"}
    for name in sorted(declared_query - schema_query.keys()):
        problems.append(f"{key}: the frontend sends query parameter '{name}', the API does not take it")
    for name, param in sorted(schema_query.items()):
        if param.get("required") and name not in declared_query:
            problems.append(f"{key}: the API requires query parameter '{name}', the frontend does not send it")

    if entry.get("kind") == "navigation":
        return problems

    status = entry.get("status", "200")
    response = op.get("responses", {}).get(status)
    if response is None:
        return problems + [f"{key}: the API declares no {status} response (has {sorted(op.get('responses', {}))})"]

    fields = entry.get("fields")
    if "fields_like" in entry:
        target = by_key.get(entry["fields_like"])
        if target is None or "fields" not in target:
            return problems + [f"{key}: fields_like '{entry['fields_like']}' is not a listed endpoint with fields"]
        fields = target["fields"]
    if not fields:
        return problems

    content = response.get("content", {}).get("application/json")
    if content is None or "schema" not in content:
        return problems + [f"{key}: the {status} response declares no JSON body, but the frontend reads fields"]

    for path, decl in fields.items():
        expected, tolerates_null, values = parse_decl(decl)
        variants, may_be_null, error = locate(spec, content["schema"], path)
        if error:
            problems.append(f"{key}: field '{path}': {error}")
            continue
        if not type_matches(expected, variants):
            problems.append(
                f"{key}: field '{path}': the frontend expects {expected}, the schema says {describe(variants)}"
            )
            continue
        if may_be_null and not tolerates_null:
            problems.append(
                f"{key}: field '{path}' may be null or absent in the schema, "
                f"but the frontend does not handle that (mark it '{expected}?' once it does)"
            )
        if values:
            enums = {v for variant in variants for v in variant.get("enum", [])}
            missing = [v for v in values if v not in enums]
            if missing:
                problems.append(f"{key}: field '{path}': the frontend compares with {missing}, the schema allows {sorted(enums)}")
    return problems


def check_service(service: str, spec: dict, entries: list[dict] | None = None) -> list[str]:
    """Every frontend-read field of the endpoints of `service` exists in `spec`."""
    entries = load_entries() if entries is None else entries
    by_key = {entry_key(e): e for e in entries if {"method", "path"} <= e.keys()}
    problems = validate_entries(entries)
    for entry in entries:
        if entry.get("service") == service and {"method", "path"} <= entry.keys():
            problems += check_entry(spec, entry, by_key)
    return problems


# --- client.js <-> the list -----------------------------------------------------------------


def scan_client_js(text: str) -> dict[str, set[str]]:
    """Endpoints client.js calls: {'GET /api/me': query parameter names, ...}."""
    text = re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE)
    found: dict[str, set[str]] = {}
    for m in re.finditer(r"request\(\s*([`'])(/[^`']*)\1\s*(?:,\s*\{([^}]*)\})?", text):
        raw, options = m.group(2), m.group(3) or ""
        method = re.search(r"method:\s*['\"](\w+)['\"]", options)
        path = norm_path(re.sub(r"\$\{[^}]*\}", "{}", raw.split("?")[0]))
        found[f"{(method.group(1) if method else 'GET').upper()} {path}"] = set(re.findall(r"[?&](\w+)=", raw))
    for m in re.finditer(r"\$\{API_BASE\}(/[\w/-]+)", text):  # a link the browser follows
        found[f"GET {m.group(1)}"] = set()
    return found


def check_client_js(entries: list[dict], client_text: str | None = None) -> list[str]:
    """Each endpoint client.js calls is listed with the right query parameters, and vice versa."""
    text = CLIENT_JS.read_text(encoding="utf-8") if client_text is None else client_text
    called = scan_client_js(text)
    listed = {entry_key(e): e for e in entries if {"method", "path"} <= e.keys()}
    problems = []
    for key in sorted(called.keys() - listed.keys()):
        problems.append(f"{key}: client.js calls it, but it is not in frontend-fields.json (list the fields the pages read)")
    for key in sorted(listed.keys() - called.keys()):
        problems.append(f"{key}: listed in frontend-fields.json, but client.js does not call it any more")
    for key in sorted(called.keys() & listed.keys()):
        if listed[key].get("kind") == "navigation":
            continue
        if called[key] != set(listed[key].get("query", [])):
            problems.append(
                f"{key}: query parameters differ: client.js sends {sorted(called[key])}, "
                f"frontend-fields.json lists {sorted(listed[key].get('query', []))}"
            )
    return problems


# --- command line: the committed files against each other ----------------------------------


def check_committed() -> list[str]:
    entries = load_entries()
    problems = check_client_js(entries)
    for service in SERVICES:
        path = snapshot_path(service)
        if not path.exists():
            problems.append(f"{path} is missing")
            continue
        spec = json.loads(path.read_text(encoding="utf-8"))
        problems += check_service(service, spec, entries)
    # check_service reports list-level problems once per service; keep each only once
    return list(dict.fromkeys(problems))


def main() -> int:
    problems = check_committed()
    if problems:
        print("Contract problems (frontend <-> API snapshots):", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print("contracts OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
