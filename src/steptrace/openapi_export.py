"""Writes the API's OpenAPI schema for the web UI's generated TypeScript types.

Run `uv run python -m steptrace.openapi_export` after changing an operation's models;
a test fails while web/src/api/openapi.json is stale.
"""

import json
import secrets
from pathlib import Path
from typing import Any

from steptrace.api import create_app
from steptrace.auth import AuthStore
from steptrace.operations import default_registry

TARGET = Path(__file__).resolve().parents[2] / "web" / "src" / "api" / "openapi.json"


def build_schema() -> dict[str, Any]:
    # The schema only depends on the registry; the security settings are irrelevant here.
    app = create_app(
        default_registry(),
        auth=AuthStore.in_memory(secrets.token_urlsafe()),
        allowed_hosts=set(),
        allowed_origins=set(),
        static_dir=None,
    )
    return app.openapi()


def render() -> str:
    return json.dumps(build_schema(), indent=2, sort_keys=True) + "\n"


def main() -> None:
    TARGET.write_text(render(), encoding="utf-8", newline="")
    print(f"wrote {TARGET}")


if __name__ == "__main__":
    main()
