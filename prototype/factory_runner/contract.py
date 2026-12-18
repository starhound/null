"""Pure contract canonicalization helpers shared by the fixture and tests.

Kept free of server/store imports so the contract suite can run against an
external product API given only FACTORY_API_URL (plus client.py / worker.py).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canon(obj).encode()).hexdigest()


def checks_digest(checks: list[dict[str, Any]]) -> str:
    return digest(sorted(checks, key=lambda c: c["name"]))


def test_revision_for(test_files: list[dict[str, str]]) -> str:
    ordered = sorted(
        ({"path": f["path"], "content": f["content"]} for f in test_files),
        key=lambda f: f["path"],
    )
    return digest(ordered)
