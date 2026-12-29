"""Typed action registry for hub_actions.py (Phase 4.1).

Provides `@hub_action(name, category=..., description=..., schema=...)`, lightweight
payload validation, duplicate-name detection, and a catalog for `GET /api/actions`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ActionSpec:
    name: str
    handler: Callable
    category: str = ""
    description: str = ""
    schema: dict | None = None


class ActionRegistry:
    def __init__(self) -> None:
        self._actions: dict[str, ActionSpec] = {}

    def register(
        self,
        name: str,
        *,
        category: str = "",
        description: str = "",
        schema: dict | None = None,
    ) -> Callable[[Callable], Callable]:
        def decorator(fn: Callable) -> Callable:
            if name in self._actions:
                raise ValueError(f"Duplicate hub action registered: {name!r}")
            self._actions[name] = ActionSpec(
                name=name,
                handler=fn,
                category=category,
                description=description,
                schema=schema,
            )
            return fn
        return decorator

    def has(self, name: str) -> bool:
        return name in self._actions

    def catalog(self) -> list[dict]:
        return [
            {
                "name": s.name,
                "category": s.category,
                "description": s.description,
                "schema": s.schema,
            }
            for s in sorted(self._actions.values(), key=lambda x: (x.category, x.name))
        ]

    @staticmethod
    def validate(schema: dict | None, payload: dict) -> str | None:
        """Return an error string if payload violates `schema`, else None.

        Schema format: `{"field": {"type": type | tuple, "required": bool}}`.
        """
        if not schema:
            return None
        for key, rules in schema.items():
            req = bool(rules.get("required", False))
            if key not in payload or payload[key] is None:
                if req:
                    return f"missing required field '{key}'"
                continue
            expected = rules.get("type")
            if expected:
                val = payload[key]
                allows_bool = expected is bool or (isinstance(expected, tuple) and bool in expected)
                if (isinstance(val, bool) and not allows_bool) or not isinstance(val, expected):
                    return f"field '{key}' must be {expected}"
        return None

    def dispatch(self, name: str, hub, target: str = "", body: dict | None = None) -> dict | None:
        spec = self._actions.get(name)
        if spec is None:
            return None
        payload = body if isinstance(body, dict) else {}
        err = self.validate(spec.schema, payload)
        if err:
            return {"ok": False, "why": f"Invalid payload for {name}: {err}"}
        return spec.handler(hub, target=target, body=payload)


REGISTRY = ActionRegistry()
hub_action = REGISTRY.register
