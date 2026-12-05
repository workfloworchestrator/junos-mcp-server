# junos-mcp-server

Read-only JUNOS troubleshooting MCP server. Discovers devices dynamically from
the SURF orchestrator's gNMI-targets endpoint and runs **`show` commands only**
over NETCONF (PyEZ). It has no configuration/write capability by design.

## Tools

- `list_devices()` — lowercase FQDNs of the Juniper routers from the orchestrator
  (DCN/management switches and optical shelves are not managed by this server).
- `run_show_command(device, command)` — runs a `show` command; rejects anything else.
  `device` is the FQDN or the short hostname (e.g. `aac001a-jnx-01`), in any case; a
  short name must match exactly one device. An unknown name returns a short error
  with at most 5 similar names of other devices, never the full device list.
  Supports Junos pipes and caps the output size (see below).

## Pipes and output cap

PyEZ sends commands over the NETCONF `<command>` RPC, and the device does not apply
filter pipes there. The server therefore strips the filter pipes from the command,
runs only the `show` part on the device and applies the filters to the returned text.
Pipes can be chained, e.g. `show route protocol isis | match "10.0.0.1|10.0.0.2" | count`.

| Pipe | Behaviour |
|---|---|
| `match <regex>` | keep lines matching the regex |
| `except <regex>` | drop lines matching the regex |
| `find <regex>` | output from the first matching line onwards |
| `count` | `Count: N lines` |
| `last [N]` | last N lines (default 10) |
| `no-more` | accepted and ignored |
| `display <format>` | forwarded to the device (e.g. `display set`); must come before the filters. Evaluated by the device, not by this server. |

Regexes are Python regexes, matched case-insensitively per line. Wrap arguments with
spaces or `|` in double quotes: `| match "Vendor|Part|Serial"`. Any other pipe (`resolve`,
`hold`, `trim`, abbreviations such as `mat`, ...) is rejected with an error listing the
supported pipes; filters are never silently ignored. Pipes that write on the device
(`save`, `append`, `tee`, `load`) are rejected as non-`show` commands. If a filter chain
leaves no lines, the tool says so instead of returning an empty string.

Output larger than `JUNOS_MAX_OUTPUT_BYTES` (default 65536; `0` disables) is cut at a
line boundary, after the pipes have been applied, and ends with a notice stating the
shown and original size and suggesting a narrower command or `| match`. Device errors
(connect failures, RPC errors) are returned as-is and never filtered.

## Environment

| Var | Required | Default | Purpose |
|---|---|---|---|
| `ORCHESTRATOR_URL` | yes¹ | — | orchestrator base URL, e.g. `https://api.automation.surf.net` |
| `GNMIC_HTTP_BASIC_USER` | yes¹ | — | Basic Auth user for the targets endpoint |
| `GNMIC_HTTP_BASIC_PASSWORD` | yes¹ | — | Basic Auth password for the targets endpoint |
| `JUNOS_SSH_USER` | yes | — | read-only device login user |
| `JUNOS_SSH_PASSWORD` | yes | — | device login password |
| `JUNOS_SSH_PORT` | no | `830` | NETCONF port |
| `JUNOS_MAX_OUTPUT_BYTES` | no | `65536` | cap on the output returned per command, in bytes (`0` = unlimited) |
| `JUNOS_MAX_CONCURRENT_COMMANDS` | no | `8` | device commands run in parallel (each on a worker thread); further calls wait their turn |
| `JUNOS_DEV_MODE` | no | `0` | development mode — serve `JUNOS_DEV_TARGETS` instead of querying the orchestrator |
| `JUNOS_DEV_TARGETS` | dev² | `[]` | JSON list of node hostnames, e.g. `["r1.lab.net","r2.lab.net"]` |

¹ Not required when `JUNOS_DEV_MODE` is set. &nbsp; ² Required (non-empty) when `JUNOS_DEV_MODE` is set.

## Development mode

Set `JUNOS_DEV_MODE=1` and `JUNOS_DEV_TARGETS` to a JSON list of your own nodes
to bypass the orchestrator entirely — `list_devices()` then returns exactly that
list and `run_show_command` connects to those hostnames. SSH credentials are
still required; orchestrator/Basic-Auth vars are not.

```bash
JUNOS_DEV_MODE=1 JUNOS_DEV_TARGETS='["r1.lab.net","r2.lab.net"]' \
  JUNOS_SSH_USER=ro JUNOS_SSH_PASSWORD=... uvx --from . junos-mcp-server
```

## Run

```bash
uvx --from . junos-mcp-server                 # from a local checkout
uvx --from git+<repo-url> junos-mcp-server    # from git
```

## HTTP transport

By default the server speaks MCP over stdio. Set `JUNOS_MCP_TRANSPORT=streamable-http`
to serve MCP over streamable HTTP instead (e.g. behind kmcp with `transportType: http`);
any other value than `stdio` / `streamable-http` is rejected at startup. The HTTP
listener is configured with these `FASTMCP_*` environment variables (read by this
server and passed to FastMCP):

| Var | Default | Purpose |
|---|---|---|
| `JUNOS_MCP_TRANSPORT` | `stdio` | `stdio` or `streamable-http` |
| `FASTMCP_HOST` | `127.0.0.1` | bind address; use `0.0.0.0` in a container |
| `FASTMCP_PORT` | `8000` | listen port |
| `FASTMCP_STATELESS_HTTP` | `false` | `true` = no per-session state, so clients need no session affinity |

The endpoint is `/mcp` (e.g. `http://localhost:8000/mcp`).

```bash
JUNOS_MCP_TRANSPORT=streamable-http FASTMCP_HOST=0.0.0.0 FASTMCP_PORT=8000 \
  FASTMCP_STATELESS_HTTP=true uvx --from . junos-mcp-server
```

## MCP client config (stdio)

```json
{
  "mcpServers": {
    "junos": {
      "command": "uvx",
      "args": ["--from", "git+<repo-url>", "junos-mcp-server"],
      "env": {
        "ORCHESTRATOR_URL": "https://api.automation.surf.net",
        "GNMIC_HTTP_BASIC_USER": "gnmic",
        "GNMIC_HTTP_BASIC_PASSWORD": "...",
        "JUNOS_SSH_USER": "...",
        "JUNOS_SSH_PASSWORD": "..."
      }
    }
  }
}
```

Requires NETCONF enabled on devices (`set system services netconf ssh`).
