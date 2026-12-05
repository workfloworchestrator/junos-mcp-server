import asyncio
import difflib
import functools
import itertools
import os
import re
import time
from dataclasses import dataclass
from functools import reduce

import httpx
from jnpr.junos import Device
from jnpr.junos.exception import ConnectError
from lxml import etree
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_CACHE: dict = {"targets": None, "at": 0.0}
_TTL = 60.0

DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024


class HttpSettings(BaseSettings):
    """Streamable-HTTP listener config from FASTMCP_* environment variables.

    FastMCP builds its own settings from constructor arguments, and those take
    precedence over FASTMCP_* env vars, so the env must be read here and passed
    in explicitly. Only used when JUNOS_MCP_TRANSPORT=streamable-http."""

    model_config = SettingsConfigDict(env_prefix="FASTMCP_")

    host: str = "127.0.0.1"
    port: int = 8000
    streamable_http_path: str = "/mcp"
    stateless_http: bool = False
    json_response: bool = False


mcp = FastMCP("junos-mcp-server", **HttpSettings().model_dump())


class Settings(BaseSettings):
    """Config from environment.

    Device login (ssh_*) is always required. In development mode
    (JUNOS_DEV_MODE=1) the orchestrator is bypassed and JUNOS_DEV_TARGETS — a
    JSON list of node hostnames — is served as the device list; otherwise the
    orchestrator URL and Basic-Auth credentials are required."""

    ssh_user: str = Field(min_length=1, validation_alias="JUNOS_SSH_USER")
    ssh_password: str = Field(min_length=1, validation_alias="JUNOS_SSH_PASSWORD")
    ssh_port: int = Field(default=830, validation_alias="JUNOS_SSH_PORT")

    dev_mode: bool = Field(default=False, validation_alias="JUNOS_DEV_MODE")
    dev_targets: list[str] = Field(default_factory=list, validation_alias="JUNOS_DEV_TARGETS")

    orchestrator_url: str = Field(default="", validation_alias="ORCHESTRATOR_URL")
    basic_user: str = Field(default="", validation_alias="GNMIC_HTTP_BASIC_USER")
    basic_password: str = Field(default="", validation_alias="GNMIC_HTTP_BASIC_PASSWORD")

    @field_validator("orchestrator_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @model_validator(mode="after")
    def _check_mode(self) -> "Settings":
        if self.dev_mode and not self.dev_targets:
            raise ValueError("JUNOS_DEV_MODE is set but JUNOS_DEV_TARGETS is empty")
        if not self.dev_mode and not (self.orchestrator_url and self.basic_user and self.basic_password):
            raise ValueError(
                "ORCHESTRATOR_URL, GNMIC_HTTP_BASIC_USER and GNMIC_HTTP_BASIC_PASSWORD "
                "are required unless JUNOS_DEV_MODE is set"
            )
        return self


def settings() -> Settings:
    return Settings()


class OutputSettings(BaseSettings):
    """Output cap from the environment. Kept apart from Settings because it has
    no required fields and must work without device credentials."""

    max_output_bytes: int = Field(
        default=DEFAULT_MAX_OUTPUT_BYTES, ge=0, validation_alias="JUNOS_MAX_OUTPUT_BYTES"
    )


class ConcurrencySettings(BaseSettings):
    """How many device commands may run at once. Kept apart from Settings so it
    works without device credentials."""

    max_concurrent: int = Field(default=8, ge=1, validation_alias="JUNOS_MAX_CONCURRENT_COMMANDS")


_SLOTS: asyncio.Semaphore | None = None


def _slots() -> asyncio.Semaphore:
    global _SLOTS
    if _SLOTS is None:
        _SLOTS = asyncio.Semaphore(ConcurrencySettings().max_concurrent)
    return _SLOTS


def offloaded(fn):
    """Expose a blocking function as an async MCP tool.

    FastMCP calls a plain `def` tool directly on the event loop, so a NETCONF
    round trip of about a second stalls every other request (tool calls, tool
    listing, the SSE stream) behind it. A client that fans out dozens of
    commands then times out on the ones queued last. This runs the function on
    a worker thread instead, at most `JUNOS_MAX_CONCURRENT_COMMANDS` at a time
    so the routers see a bounded number of NETCONF sessions."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        async with _slots():
            return await asyncio.to_thread(fn, *args, **kwargs)

    return wrapper


_WRITE_PIPE_HEADS = {"save", "append", "tee", "load"}
# Pipes evaluated on this server. PyEZ sends the command over the NETCONF <command>
# RPC, where the device does not apply filter pipes, so they are applied to the text.
_FILTER_PIPES = ("match", "except", "find", "count", "last", "no-more")
# Pipes forwarded to the device (they change how the output is rendered, e.g. 'display set').
_FORWARDED_PIPES = ("display",)
SUPPORTED_PIPES = _FILTER_PIPES + _FORWARDED_PIPES
_DEFAULT_LAST = 10

# A pipe filter: (name, argument). The argument is a compiled regex (match/except/find),
# a line count (last) or None.
Filter = tuple[str, "re.Pattern[str] | int | None"]


@dataclass(frozen=True)
class ParsedCommand:
    """A show command split into the part run on the device and the pipe filters
    applied to its output here. `device_command` is rebuilt from validated parts
    only; filter pipes never reach the device."""

    base: str
    display: tuple[str, ...]
    filters: tuple[Filter, ...]

    @property
    def device_command(self) -> str:
        return " | ".join((self.base, *self.display))


def _split_pipes(cmd: str) -> list[str]:
    """Split on '|' outside double quotes, so `match "a|b"` stays one segment."""
    if cmd.count('"') % 2:
        raise ValueError("unbalanced double quote in command")
    return [seg.strip() for seg in re.split(r'\|(?=(?:[^"]*"[^"]*")*[^"]*$)', cmd)]


def _regex_arg(head: str, rest: str) -> re.Pattern[str]:
    """Junos regex argument: bare word or "quoted string". Matching is case-insensitive."""
    quoted = len(rest) >= 2 and rest[0] == rest[-1] == '"'
    pattern = rest[1:-1] if quoted else rest
    if not pattern:
        raise ValueError(f"'| {head}' needs a regular expression, e.g. '| {head} \"a|b\"'")
    if not quoted and rest.startswith("-"):
        raise ValueError(
            f"'| {head}' takes no flags such as '{rest.split()[0]}': the regex is case-insensitive already. "
            f"Use '| {head} \"<regex>\"'"
        )
    if not quoted and '"' in rest:
        raise ValueError(
            f"'| {head}' argument has a stray double quote: quote the whole regex once, "
            f"'| {head} \"a|b\"', and send one command per call (no ';')"
        )
    if not quoted and (" " in rest or "\t" in rest):
        raise ValueError(f"'| {head}' argument with spaces must be double-quoted: '| {head} \"{rest}\"'")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid regular expression {pattern!r} in '| {head}': {exc}") from exc


def _parse_filter(head: str, rest: str) -> Filter:
    match head:
        case "match" | "except" | "find":
            return (head, _regex_arg(head, rest))
        case "last":
            if rest and not rest.isdigit():
                raise ValueError(f"'| last' takes an optional line count, got {rest!r}")
            return (head, int(rest) if rest else _DEFAULT_LAST)
        case _:  # count, no-more
            if rest:
                raise ValueError(f"'| {head}' takes no argument, got {rest!r}")
            return (head, None)


def _check_plain(part: str, what: str) -> None:
    if '"' in part or any(ord(ch) < 32 for ch in part):
        raise ValueError(f"{what} must not contain quotes or control characters")


def parse_show_command(command: str) -> ParsedCommand:
    """Parse and validate a read-only 'show' command with optional pipes.

    The first token must be 'show'. Write pipes (save/append/tee/load) are refused
    as 'only show commands' errors; any other pipe outside SUPPORTED_PIPES is an
    error naming the supported ones. 'display' pipes must precede the filters."""
    cmd = command.strip()
    base, *pipes = _split_pipes(cmd)
    if not base.split() or base.split()[0] != "show":
        raise ValueError("only show commands are allowed")
    _check_plain(base, "the command part")
    parts = [(seg.split(None, 1) + ["", ""])[:2] for seg in pipes]
    heads = [(p[0].lower(), p[1].strip()) for p in parts]
    if any(h in _WRITE_PIPE_HEADS for h, _ in heads):
        raise ValueError("only show commands are allowed (no '| save' / '| append' / '| tee' / '| load')")
    unsupported = [h or "(empty)" for h, _ in heads if h not in SUPPORTED_PIPES]
    if unsupported:
        raise ValueError(
            f"unsupported pipe(s): {', '.join(unsupported)}. "
            f"Supported pipes: {', '.join(SUPPORTED_PIPES)}"
        )
    display = [f"{h} {rest}".strip() for h, rest in heads if h in _FORWARDED_PIPES]
    for seg in display:
        _check_plain(seg, "a '| display' pipe")
    filters = tuple(_parse_filter(h, rest) for h, rest in heads if h in _FILTER_PIPES)
    first_filter = next((i for i, (h, _) in enumerate(heads) if h in _FILTER_PIPES), len(heads))
    if any(h in _FORWARDED_PIPES for h, _ in heads[first_filter:]):
        raise ValueError("'| display' must come before filter pipes such as '| match'")
    return ParsedCommand(base=base, display=tuple(display), filters=tuple(f for f in filters if f[0] != "no-more"))


class ShowCommand(BaseModel):
    """A validated read-only JUNOS 'show' command (see parse_show_command). Enforces
    the read-only invariant: first token must be 'show', and only the pipes in
    SUPPORTED_PIPES are accepted (never save/append/tee/load)."""

    command: str

    @field_validator("command")
    @classmethod
    def _must_be_read_only_show(cls, value: str) -> str:
        parse_show_command(value)
        return value.strip()


def validate_show_command(command: str) -> str:
    """Return the normalized command if read-only; raise pydantic ValidationError
    (a ValueError subclass) otherwise. Write attempts contain 'only show commands'."""
    return ShowCommand(command=command).command


def _apply_filter(lines: list[str], flt: Filter) -> list[str]:
    match flt:
        case ("match", pattern):
            return [ln for ln in lines if pattern.search(ln)]  # type: ignore[union-attr]
        case ("except", pattern):
            return [ln for ln in lines if not pattern.search(ln)]  # type: ignore[union-attr]
        case ("find", pattern):
            start = next((i for i, ln in enumerate(lines) if pattern.search(ln)), len(lines))  # type: ignore[union-attr]
            return lines[start:]
        case ("last", n):
            return lines[max(len(lines) - n, 0) :]  # type: ignore[operator]
        case ("count", _):
            return [f"Count: {len(lines)} lines"]
        case _:
            return lines


def apply_filters(text: str, filters: tuple[Filter, ...]) -> str:
    """Apply Junos pipe filters, in order, to command output."""
    lines = reduce(_apply_filter, filters, text.splitlines())
    return "\n".join(lines) + "\n" if lines else ""


def cap_output(text: str, limit: int, raw_size: int | None = None) -> str:
    """Truncate text to at most `limit` bytes (cut at a line boundary) and append a
    notice with the original size. `limit` <= 0 disables the cap."""
    data = text.encode()
    if limit <= 0 or len(data) <= limit:
        return text
    cut = data[:limit].decode(errors="ignore")
    head = cut[: cut.rfind("\n") + 1] or cut
    raw = f" ({raw_size} bytes before pipes)" if raw_size not in (None, len(data)) else ""
    return (
        f"{head}\n[output truncated: showing {len(head.encode())} of {len(data)} bytes{raw}, "
        f"{len(head.splitlines())} of {len(text.splitlines())} lines. Narrow the command "
        "(a specific interface, neighbor or prefix) or filter it with '| match \"regex\"', "
        "'| except \"regex\"', '| last N' or '| count'.]\n"
    )


def _host_only(address: str) -> str:
    return address.split(":", 1)[0]


def fetch_targets() -> dict[str, str]:
    cfg = settings()
    if cfg.dev_mode:
        return {node: node for node in cfg.dev_targets}
    # ponytail: process-wide 60s cache, fine for a single-user troubleshooting tool
    if _CACHE["targets"] is not None and (time.monotonic() - _CACHE["at"]) < _TTL:
        return _CACHE["targets"]
    url = f"{cfg.orchestrator_url}/api/surf/subscriptions/gnmi/targets"
    try:
        resp = httpx.get(
            url, auth=httpx.BasicAuth(cfg.basic_user, cfg.basic_password), timeout=10.0
        )
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            raise RuntimeError(
                "targets endpoint returned 401 — check GNMIC_HTTP_BASIC_* credentials"
            ) from exc
        raise RuntimeError(f"targets endpoint error {exc.response.status_code} at {url}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"cannot reach targets endpoint at {url}: {exc}") from exc
    try:
        targets = {name: _host_only(entry["address"]) for name, entry in resp.json().items()}
    except (ValueError, KeyError, AttributeError) as exc:
        raise RuntimeError(f"unexpected targets response shape from {url}: {exc}") from exc
    _CACHE.update(targets=targets, at=time.monotonic())
    return targets


class DeviceError(Exception):
    """The command could not be run on the device; str(exc) is a readable message."""


def run_show(fqdn: str, command: str) -> str:
    """Run `command` (no filter pipes) on the device and return the raw text.
    Raises DeviceError so error text is never mistaken for output and filtered away."""
    cfg = settings()
    dev = Device(host=fqdn, user=cfg.ssh_user, passwd=cfg.ssh_password, port=cfg.ssh_port)
    try:
        dev.open()
        out = dev.cli(command, warning=False)
    except ConnectError as exc:
        raise DeviceError(f"could not connect to {fqdn}: {exc}") from exc
    except Exception as exc:  # ponytail: PyEZ raises many subclasses; return readable text, never a traceback
        raise DeviceError(f"error running '{command}' on {fqdn}: {exc}") from exc
    finally:
        if dev.connected:
            dev.close()
    return out if isinstance(out, str) else etree.tostring(out, encoding="unicode")


_MAX_SUGGESTIONS = 5


def _short_name(fqdn: str) -> str:
    return fqdn.split(".", 1)[0]


def resolve_device(device: str, targets: dict[str, str]) -> str | None:
    """Return the key in `targets` that `device` unambiguously names, else None.

    Case-insensitive and whitespace-tolerant. An exact (FQDN) match wins;
    otherwise a short hostname matches only if it equals the part before the
    first dot of exactly one known FQDN. Never guesses: no fuzzy matching and
    no picking between several candidates."""
    name = device.strip().lower()
    exact = [key for key in targets if key.lower() == name]
    candidates = exact or [key for key in targets if _short_name(key.lower()) == name]
    return candidates[0] if len(candidates) == 1 else None


def unknown_device_message(device: str, targets: dict[str, str]) -> str:
    """Short miss message: a few close matches (as FQDNs), never the full device list."""

    def short(key: str) -> str:
        return _short_name(key.lower())

    by_short = {
        name: list(keys)
        for name, keys in itertools.groupby(sorted(targets, key=short), key=short)
    }
    close = difflib.get_close_matches(
        _short_name(device.strip().lower()), list(by_short), n=_MAX_SUGGESTIONS
    )
    suggestions = list(
        itertools.islice(
            itertools.chain.from_iterable(by_short[n] for n in close), _MAX_SUGGESTIONS
        )
    )
    hint = (
        f" Similar names of other devices: {', '.join(suggestions)}."
        " Use one only if the name was a typo; never run a command on another device in its place."
        if suggestions
        else ""
    )
    return (
        f"unknown device '{device}': not managed by this server.{hint}"
        " Call list_devices to see the managed devices."
    )


def list_devices() -> list[str]:
    """List the devices this server can reach, as lowercase FQDNs (e.g. 'aac001a-jnx-01.dcn.surf.net').

    The list comes from the orchestrator's gNMI targets and contains only Juniper
    routers. Other equipment (DCN/management switches, optical shelves) is not
    managed by this server and cannot be reached."""
    return sorted(fetch_targets())


def run_show_command(device: str, command: str) -> str:
    """Run a read-only JUNOS 'show' command on a Juniper router and return its text output.

    `device` is the FQDN (e.g. 'aac001a-jnx-01.dcn.surf.net') or the short
    hostname (e.g. 'aac001a-jnx-01'), in any case; a short hostname must match
    exactly one device. Only Juniper routers from the orchestrator's gNMI targets
    are reachable (not DCN/management switches or optical shelves); call
    list_devices to see them. An unknown name returns a short error with at most
    a few similar names of other devices, never the full list. Never run a
    command on a similar device in place of the one asked about.

    Supported pipes, chainable: | match <regex>, | except <regex>, | find <regex>,
    | count, | last [N], | no-more (ignored), | display <format> (e.g. display set,
    must come first). Regexes are case-insensitive; quote them when they contain
    spaces or '|', e.g. | match "Vendor|Part|Serial". Other pipes are rejected.
    Output is capped (default 64 KB) and truncated with a notice: prefer narrow
    commands (a specific interface/neighbor) and filter with | match or | count."""
    parsed = parse_show_command(command)
    targets = fetch_targets()
    match resolve_device(device, targets):
        case None:
            return unknown_device_message(device, targets)
        case key:
            fqdn = targets[key]
    try:
        raw = run_show(fqdn, parsed.device_command)
    except DeviceError as exc:
        return str(exc)
    out = apply_filters(raw, parsed.filters) if parsed.filters else raw
    if parsed.filters and not out:
        out = f"(no output: no lines left after applying {len(parsed.filters)} pipe filter(s))\n"
    return cap_output(out, OutputSettings().max_output_bytes, raw_size=len(raw.encode()))


# Registered after definition so the module-level names stay plain functions (callable from tests and code).
mcp.tool()(offloaded(list_devices))
mcp.tool()(offloaded(run_show_command))


def main() -> None:
    # stdio (default) or streamable-http; FastMCP rejects other values.
    mcp.run(transport=os.environ.get("JUNOS_MCP_TRANSPORT", "stdio"))  # type: ignore[arg-type]
