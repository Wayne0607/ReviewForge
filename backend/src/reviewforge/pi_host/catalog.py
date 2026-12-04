"""One tool contract shared by the Python gateway and the Pi SDK."""

from __future__ import annotations

import json
from importlib.resources import files

from jsonschema import Draft202012Validator

CATALOG = json.loads(files(__package__).joinpath("tool_catalog.json").read_text(encoding="utf-8"))["tools"]
VALIDATORS = {tool["name"]: Draft202012Validator(tool["parameters"]) for tool in CATALOG}


def tools_for(role: str) -> list[dict]:
    return [
        {key: tool[key] for key in ("name", "description", "parameters")} for tool in CATALOG if role in tool["roles"]
    ]


def validate_tool(role: str, name: str, args: dict) -> None:
    if name not in {tool["name"] for tool in tools_for(role)}:
        raise ValueError("tool is unavailable for this session role")
    error = next(VALIDATORS[name].iter_errors(args), None)
    if error:
        location = ".".join(map(str, error.path)) or "arguments"
        # The validator's full message can echo untrusted argument content.
        raise ValueError("tool arguments violate the advertised schema at " + location)
