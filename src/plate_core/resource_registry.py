"""Validation and loading for the curated outside-resource registry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


REGISTRY_SCHEMA_VERSION = 1
REQUIRED_ENTRY_FIELDS = (
    "name",
    "url",
    "maker",
    "license",
    "good_for",
    "module_tags",
    "vetted",
)


class ResourceRegistryError(ValueError):
    """Raised when an outside-resource registry is malformed."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ResourceRegistryError(message)


def _valid_url(value: object) -> bool:
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and "@" not in parsed.netloc


def validate_resource_registry(data: object) -> None:
    """Validate a decoded resource registry, raising ResourceRegistryError if invalid."""
    _require(isinstance(data, Mapping), "resource registry must be an object")
    _require(data.get("schema_version") == REGISTRY_SCHEMA_VERSION, "resource registry schema_version must be 1")

    resources = data.get("resources")
    _require(isinstance(resources, list), "resources must be an array")
    _require(bool(resources), "resources must contain at least one entry")

    seen_names: set[str] = set()
    seen_urls: set[str] = set()
    for index, entry in enumerate(resources):
        label = f"resources[{index}]"
        _require(isinstance(entry, Mapping), f"{label} must be an object")
        for field in REQUIRED_ENTRY_FIELDS:
            _require(field in entry, f"{label}.{field} is required")

        for field in ("name", "url", "maker", "license", "good_for", "vetted"):
            _require(isinstance(entry.get(field), str) and bool(entry[field].strip()), f"{label}.{field} must be a non-empty string")

        name = entry["name"].strip()
        url = entry["url"].strip()
        _require(name not in seen_names, f"{label}.name duplicates {name!r}")
        _require(url not in seen_urls, f"{label}.url duplicates {url!r}")
        seen_names.add(name)
        seen_urls.add(url)

        _require(_valid_url(url), f"{label}.url is not a valid http(s) URL")

        tags = entry["module_tags"]
        _require(isinstance(tags, list) and bool(tags), f"{label}.module_tags must be a non-empty array")
        _require(
            all(isinstance(tag, str) and bool(tag.strip()) for tag in tags),
            f"{label}.module_tags entries must be non-empty strings",
        )

        if entry["vetted"] != "unconfirmed":
            try:
                import datetime

                datetime.date.fromisoformat(entry["vetted"])
            except (TypeError, ValueError):
                raise ResourceRegistryError(f"{label}.vetted must be an ISO date or 'unconfirmed'")


def is_valid_resource_registry(data: object) -> bool:
    """Return whether a decoded registry satisfies the resource-registry contract."""
    try:
        validate_resource_registry(data)
    except ResourceRegistryError:
        return False
    return True


def load_resource_registry(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate a registry JSON file."""
    if path is None:
        path = Path(__file__).resolve().parent / "template_payload" / ".agentic" / "resources" / "registry.json"
    registry_path = Path(path)
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ResourceRegistryError(f"invalid registry JSON: {exc}") from exc
    except OSError as exc:
        raise ResourceRegistryError(f"unable to read resource registry: {exc}") from exc
    validate_resource_registry(data)
    return dict(data)


validate_registry = validate_resource_registry
