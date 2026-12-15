"""Lab gateway bootstrap from a cloud-init-style seed.

A seed is a UTF-8 text document. Two shapes are accepted:

  1. ``#cloud-config`` wrapper: the first non-empty line is ``#cloud-config`` and
     the remainder is a small YAML subset (scalars, nested mappings and lists)
     parsed by our own scanner — no external YAML dependency.
  2. Bare JSON object.

In both cases the result is a *Plan* (a plain dict) that can be inspected, passed
to ``apply(plan, store)``, or thrown away. ``plan()`` never touches disk; only
``apply()`` writes through the :class:`~oeg.store.Store`.

Plan shape:

    {
      "hostname": str,
      "lab_name": str,
      "config_url": str | None,
      "inline_config": dict | None,   # already-parsed oeg config object
      "source": str                    # "cloud-config" or "json"
    }

Only one of ``config_url`` and ``inline_config`` is meaningful: if both are
present, ``inline_config`` wins and the URL is recorded for audit. The seed must
populate at least ``hostname`` and ``lab_name``; everything else is optional.

Not covered here: actual HTTP fetch from ``config_url`` (that is the platform
layer's job — we just record the URL), signature verification of the seed, DNS
resolution, DHCP/option-66 seed discovery.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re
from typing import Any

from . import schema
from .store import Store, StoreError

CLOUD_CONFIG_HEADER = "#cloud-config"
MAX_SEED_BYTES = 64 * 1024  # sanity bound; seeds are tiny


class BootstrapError(ValueError):
    """Raised for any malformed seed; nothing has been written when raised."""


class InvalidInlineConfig(BootstrapError, schema.SchemaError):
    """``inline_config`` failed schema validation.

    Both a BootstrapError (the one type callers of this module must handle) and
    a SchemaError (``.problems`` stays readable, older callers keep working)."""

    def __init__(self, problems):
        schema.SchemaError.__init__(self, problems)


# ---------------------------------------------------------------------------
# YAML-subset parser
# ---------------------------------------------------------------------------

_KV = re.compile(r"^(?P<k>[A-Za-z_][A-Za-z0-9_.-]*):(?:\s+(?P<v>.*))?$")


def _coerce_scalar(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text in ("true", "True", "yes"):
        return True
    if text in ("false", "False", "no"):
        return False
    if text in ("null", "Null", "~"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def _strip_comment(line: str) -> str:
    """Drop a trailing ``# comment`` (``#`` at line start or after whitespace,
    outside quotes). A ``#`` inside a URL or quoted string is kept."""
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'" and (i == 0 or line[i - 1] in " \t[{,:"):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _parse_flow(text: str, lineno: int) -> Any:
    """Parse a one-line flow value: ``{k: v, ...}``, ``[v, ...]`` or a scalar."""
    pos = 0

    def fail(msg: str):
        raise BootstrapError(f"seed line {lineno}: bad inline value ({msg}): {text!r}")

    def skip():
        nonlocal pos
        while pos < len(text) and text[pos] == " ":
            pos += 1

    def token(stops: str) -> str:
        nonlocal pos
        skip()
        if pos < len(text) and text[pos] in "\"'":
            q = text[pos]
            end = text.find(q, pos + 1)
            if end < 0:
                fail("unterminated quote")
            tok = text[pos:end + 1]
            pos = end + 1
            return tok
        start = pos
        while pos < len(text) and text[pos] not in stops:
            pos += 1
        return text[start:pos].strip()

    def value() -> Any:
        nonlocal pos
        skip()
        if pos >= len(text):
            fail("unexpected end")
        if text[pos] == "{":
            pos += 1
            out: dict = {}
            skip()
            if pos < len(text) and text[pos] == "}":
                pos += 1
                return out
            while True:
                key = token(":,}]")
                if key[:1] in "\"'" and key:
                    key = key[1:-1]
                skip()
                if not key or pos >= len(text) or text[pos] != ":":
                    fail("expected 'key: value'")
                pos += 1
                if key in out:
                    fail(f"duplicate key {key!r}")
                out[key] = value()
                skip()
                if pos < len(text) and text[pos] == ",":
                    pos += 1
                    continue
                if pos < len(text) and text[pos] == "}":
                    pos += 1
                    return out
                fail("expected ',' or '}'")
        if text[pos] == "[":
            pos += 1
            items: list = []
            skip()
            if pos < len(text) and text[pos] == "]":
                pos += 1
                return items
            while True:
                items.append(value())
                skip()
                if pos < len(text) and text[pos] == ",":
                    pos += 1
                    continue
                if pos < len(text) and text[pos] == "]":
                    pos += 1
                    return items
                fail("expected ',' or ']'")
        return _coerce_scalar(token(",}]"))

    result = value()
    skip()
    if pos != len(text):
        fail("trailing characters")
    return result


def _scalar_or_flow(text: str, lineno: int) -> Any:
    text = text.strip()
    if text[:1] in ("{", "["):
        return _parse_flow(text, lineno)
    return _coerce_scalar(text)


def _parse_mapping_subset(text: str) -> dict:
    """Parse the small YAML subset our seeds use.

    Supported: ``key: scalar`` (quoted strings, ints, floats, bools, null),
    nested block mappings of any depth, block lists (``- scalar``,
    ``- key: value`` followed by sibling keys, bare ``-`` plus an indented
    block, nested lists), lists indented or flush with their parent key, and
    one-line flow values (``{a: 1, b: [x, y]}``, ``[x, y]``).

    Not supported (rejected, never guessed at): tabs, odd indentation, anchors
    and tags, multi-line scalars (``|``/``>``), multi-document streams,
    duplicate keys. Errors carry the seed line number.
    """
    tokens: list[list] = []  # [lineno, indent, content]
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if "\t" in raw:
            raise BootstrapError(f"seed line {lineno}: tabs are not allowed")
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent % 2:
            raise BootstrapError(
                f"seed line {lineno}: indentation must be a multiple of 2 spaces"
            )
        content = line.strip()
        if content in ("|", ">") or content.endswith((": |", ": >")):
            raise BootstrapError(f"seed line {lineno}: block scalars are not supported")
        tokens.append([lineno, indent, content])

    pos = 0

    def is_item(content: str) -> bool:
        return content == "-" or content.startswith("- ")

    def block(indent: int) -> Any:
        ln, ind, content = tokens[pos]
        if ind != indent:
            raise BootstrapError(f"seed line {ln}: unexpected indentation")
        return parse_list(indent) if is_item(content) else parse_mapping(indent)

    def child_of(key_indent: int) -> Any:
        """Value for a key/dash whose own value is empty: look at what follows."""
        if pos < len(tokens):
            ln, ind, content = tokens[pos]
            if ind > key_indent:
                return block(ind)
            if ind == key_indent and is_item(content):
                return parse_list(ind)  # list flush with its key
        return None

    def parse_mapping(indent: int) -> dict:
        nonlocal pos
        out: dict = {}
        while pos < len(tokens) and tokens[pos][1] == indent and not is_item(tokens[pos][2]):
            ln, _, content = tokens[pos]
            m = _KV.match(content)
            if not m:
                raise BootstrapError(f"seed line {ln}: expected 'key: value', got {content!r}")
            key, value = m.group("k"), (m.group("v") or "").strip()
            if key in out:
                raise BootstrapError(f"seed line {ln}: duplicate key {key!r}")
            pos += 1
            out[key] = child_of(indent) if value == "" else _scalar_or_flow(value, ln)
        if pos < len(tokens) and tokens[pos][1] > indent:
            raise BootstrapError(f"seed line {tokens[pos][0]}: unexpected indentation")
        return out

    def parse_list(indent: int) -> list:
        nonlocal pos
        items: list = []
        while pos < len(tokens) and tokens[pos][1] == indent and is_item(tokens[pos][2]):
            ln, _, content = tokens[pos]
            body = content[1:].lstrip()
            offset = len(content) - len(body)
            if body == "":
                pos += 1
                items.append(child_of(indent))
            elif is_item(body) or _KV.match(body):
                # re-seat the item body as a line at its own column so sibling
                # keys / nested dashes on following lines attach to it
                tokens[pos] = [ln, indent + offset, body]
                items.append(block(indent + offset))
            else:
                pos += 1
                items.append(_scalar_or_flow(body, ln))
        if pos < len(tokens) and tokens[pos][1] > indent:
            raise BootstrapError(f"seed line {tokens[pos][0]}: unexpected indentation")
        return items

    if not tokens:
        return {}
    if tokens[0][1] != 0:
        raise BootstrapError(f"seed line {tokens[0][0]}: first line must not be indented")
    if is_item(tokens[0][2]):
        raise BootstrapError(f"seed line {tokens[0][0]}: top level must be a mapping")
    result = parse_mapping(0)
    if pos < len(tokens):
        raise BootstrapError(f"seed line {tokens[pos][0]}: unexpected content")
    return result


# ---------------------------------------------------------------------------
# Seed entry points
# ---------------------------------------------------------------------------

def _strip_header(text: str) -> tuple[str, bool]:
    lines = text.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].strip() == CLOUD_CONFIG_HEADER:
        return "\n".join(lines[idx + 1:]), True
    return text, False


def parse_seed(text: str) -> dict:
    """Parse a seed document into its structured form. Raises BootstrapError on
    any problem; never raises from JSON/YAML library mismatches."""
    if not isinstance(text, str):
        raise BootstrapError(f"seed must be text, got {type(text).__name__}")
    if len(text) > MAX_SEED_BYTES:
        raise BootstrapError(f"seed exceeds {MAX_SEED_BYTES} bytes")
    body, had_header = _strip_header(text)

    if had_header:
        try:
            data = _parse_mapping_subset(body)
        except BootstrapError:
            raise
        except Exception as exc:  # any unexpected parse failure -> BootstrapError
            raise BootstrapError(f"cloud-config parse failed: {exc}") from exc
        source = "cloud-config"
    else:
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise BootstrapError(f"seed is neither cloud-config nor valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise BootstrapError("seed JSON root must be an object")
        source = "json"

    return {"source": source, "raw": data}


def _require_str(d: dict, key: str, where: str) -> str:
    val = d.get(key)
    if not isinstance(val, str) or not val:
        raise BootstrapError(f"{where}: {key!r} must be a non-empty string")
    return val


def plan(seed: str) -> dict:
    """Convert a seed string into a Plan. Never touches disk."""
    parsed = parse_seed(seed)
    raw = parsed["raw"]

    gateway_block = raw.get("gateway")
    if gateway_block is None:
        # cloud-config puts the fields at top level; bare-JSON might too.
        gateway_block = raw
    if not isinstance(gateway_block, dict):
        raise BootstrapError("seed: 'gateway' block must be an object")

    hostname = _require_str(gateway_block, "hostname", "seed.gateway")
    lab_name = _require_str(gateway_block, "lab_name", "seed.gateway")

    config_url = gateway_block.get("config_url")
    if config_url is not None and not isinstance(config_url, str):
        raise BootstrapError("seed.gateway.config_url must be a string")

    inline = gateway_block.get("inline_config")
    if inline is not None:
        if not isinstance(inline, dict):
            raise BootstrapError("seed.gateway.inline_config must be an object")
        # validate now so a broken inline config never reaches the store
        try:
            schema.validate(deepcopy(inline))  # validate() annotates its input
        except schema.SchemaError as exc:
            raise InvalidInlineConfig(exc.problems) from exc

    return {
        "hostname": hostname,
        "lab_name": lab_name,
        "config_url": config_url,
        "inline_config": inline,
        "source": parsed["source"],
    }


def apply(plan: dict, store: Store) -> int:
    """Apply a Plan to a Store: commit revision 1 (or next),
    return the new revision number. BootstrapError if the Plan is malformed.
    """
    if not isinstance(plan, dict):
        raise BootstrapError("plan: must be a dict")
    for key in ("hostname", "lab_name", "source"):
        _require_str(plan, key, "plan")
    for key in ("inline_config", "config_url"):
        if key not in plan:
            raise BootstrapError(f"plan: missing required key {key!r}")
    if plan["config_url"] is not None and not isinstance(plan["config_url"], str):
        raise BootstrapError("plan.config_url must be a string")

    inline = deepcopy(plan["inline_config"])
    if inline is None:
        # synthesise a minimal valid config so first boot always has a candidate
        # the operator can edit through the API.
        inline = {
            "system": {"hostname": plan["hostname"], "timezone": "UTC"},
            "interfaces": [],
            "routes": [],
            "firewall": {"zones": [], "policies": []},
            "vpn": {},
            "routing": {},
            "logging": {},
            "_meta": {"lab_name": plan["lab_name"], "bootstrap_source": plan["source"]},
        }
    else:
        if not isinstance(inline, dict):
            raise BootstrapError("plan.inline_config must be an object")
        # preserve the operator's system.hostname if they set one; otherwise
        # stamp it from the plan so the host always gets the seed hostname.
        sys = inline.setdefault("system", {})
        if not isinstance(sys, dict):
            raise BootstrapError("inline_config.system must be an object")
        sys.setdefault("hostname", plan["hostname"])
        meta = inline.setdefault("_meta", {})
        if not isinstance(meta, dict):
            raise BootstrapError("inline_config._meta must be an object")
        meta["lab_name"] = plan["lab_name"]
        meta["bootstrap_source"] = plan["source"]

    # if a config_url is given, surface it so the platform layer can fetch on
    # first boot — we do not fetch here.
    if plan.get("config_url"):
        meta = inline.setdefault("_meta", {})
        meta["config_url"] = plan["config_url"]

    try:
        return store.commit_document(inline, note=f"bootstrap from {plan['source']}")
    except schema.SchemaError as exc:
        raise InvalidInlineConfig(exc.problems) from exc
    except StoreError:
        raise
    except Exception as exc:
        raise BootstrapError(f"bootstrap apply failed: {exc}") from exc
