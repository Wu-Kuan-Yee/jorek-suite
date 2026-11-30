"""Metadata and portable presets for JOREK compile-time integer parameters."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


PARAMETER_GROUPS = (
    (
        "Mesh and memory capacities",
        ("n_nodes_max", "n_elements_max", "n_boundary_max", "n_pieces_max"),
    ),
    (
        "Toroidal and spectral resolution",
        (
            "n_tor", "n_coord_tor", "n_period", "n_coord_period",
            "n_plane", "n_order", "l_pol_domm",
        ),
    ),
)

PRESET_FORMAT = "jorek-build-studio-compile-time-parameters"
PRESET_VERSION = 1
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INTEGER = re.compile(r"^[0-9]+$")


def _as_integer(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _INTEGER.fullmatch(value.strip()):
        return int(value.strip())
    return None


def validate_parameter_overrides(
    values: Any,
    known_names: Optional[Iterable[str]] = None,
) -> List[str]:
    """Validate explicit compile-time overrides without filling source defaults."""
    if not isinstance(values, dict):
        return ["Compile-time parameter overrides must be a name/value object."]

    known = set(known_names) if known_names is not None else None
    parsed: Dict[str, int] = {}
    errors: List[str] = []
    for raw_name, raw_value in values.items():
        name = str(raw_name).strip()
        if not _IDENTIFIER.fullmatch(name):
            errors.append("Invalid compile-time parameter name: %r" % raw_name)
            continue
        if known is not None and name not in known:
            errors.append("Unknown compile-time parameter: %s" % name)
            continue
        value = _as_integer(raw_value)
        if value is None:
            errors.append("%s must be a non-negative integer." % name)
            continue
        if value < 0 or (value == 0 and name != "l_pol_domm"):
            errors.append("%s must be positive." % name)
            continue
        if name in ("n_tor", "n_coord_tor", "n_order") and value % 2 == 0:
            errors.append("%s must be odd." % name)
            continue
        parsed[name] = value

    if "n_tor" in parsed and "n_plane" in parsed:
        minimum = 2 * (parsed["n_tor"] - 1)
        if parsed["n_plane"] < minimum:
            errors.append(
                "n_plane=%d is too small for n_tor=%d (need at least %d)." %
                (parsed["n_plane"], parsed["n_tor"], minimum)
            )
    return errors


def save_parameter_preset(path: Path, values: Dict[str, Any]) -> Path:
    """Write an explicit-override preset; omitted values continue to inherit defaults."""
    errors = validate_parameter_overrides(values)
    if errors:
        raise ValueError("\n".join(errors))
    parameters = {name: int(value) for name, value in sorted(values.items())}
    payload = {
        "format": PRESET_FORMAT,
        "version": PRESET_VERSION,
        "parameters": parameters,
    }
    target = Path(path).expanduser()
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


def load_parameter_preset(
    path: Path,
    known_names: Optional[Iterable[str]] = None,
) -> Dict[str, int]:
    """Load and validate a versioned compile-time parameter preset."""
    target = Path(path).expanduser()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Cannot read parameter preset %s: %s" % (target, exc)) from exc
    if not isinstance(payload, dict):
        raise ValueError("Parameter preset root must be a JSON object.")
    if payload.get("format") != PRESET_FORMAT:
        raise ValueError("This file is not a JOREK Build Studio compile-time parameter preset.")
    if payload.get("version") != PRESET_VERSION:
        raise ValueError("Unsupported compile-time parameter preset version: %r" %
                         payload.get("version"))
    parameters = payload.get("parameters")
    errors = validate_parameter_overrides(parameters, known_names=known_names)
    if errors:
        raise ValueError("\n".join(errors))
    return {str(name): int(value) for name, value in parameters.items()}
