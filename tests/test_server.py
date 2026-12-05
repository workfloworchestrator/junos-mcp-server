import asyncio
import re
import threading
import time

import pytest

from junos_mcp_server import server


@pytest.mark.parametrize(
    "command",
    [
        "show interfaces",
        "  show version ",
        "show route table inet.0",
        "show interfaces | match ge-0/0/0",
        "show configuration | display set",  # display is read-only
        'show interfaces diagnostics optics et-1/0/0 | match "Vendor|Part|Serial"',
        "show route | except inactive | count | no-more",
    ],
)
def test_validate_accepts_show(command):
    assert server.validate_show_command(command) == command.strip()


@pytest.mark.parametrize(
    "command",
    [
        "",
        "   ",
        "configure",
        "request system reboot",
        "clear interfaces statistics",
        "set cli timestamp",
        "show interfaces | save /var/tmp/x",
        "show configuration | load merge x",
        "show interfaces | append /var/tmp/x",
        "show interfaces | tee /var/tmp/x",
        "show foo | SAVE x",
        'show foo | match "a|b" | save x',
        "show foo | match x | Tee /var/tmp/x",
    ],
)
def test_validate_rejects_non_show(command):
    with pytest.raises(ValueError, match="only show commands"):
        server.validate_show_command(command)


@pytest.mark.parametrize(
    "command,fragment",
    [
        ("show foo | resolve", "unsupported pipe(s): resolve"),
        ("show foo | hold", "unsupported pipe(s): hold"),
        ("show foo | match x | trim 2", "unsupported pipe(s): trim"),
        ("show foo |", "unsupported pipe(s): (empty)"),
        ("show foo | mat x", "Supported pipes: match, except, find, count, last, no-more, display"),
        ("show foo | match", "needs a regular expression"),
        ("show foo | match a b", "must be double-quoted"),
        ("show foo | match -i drenthe", "takes no flags"),
        ('show foo | match "a|b" ; show bar', "stray double quote"),
        ("show foo | match (", "invalid regular expression"),
        ("show foo | count 3", "takes no argument"),
        ("show foo | last x", "optional line count"),
        ('show foo | match "a', "unbalanced double quote"),
        ('show "foo|bar"', "must not contain quotes"),
        ("show foo\nrequest system reboot", "must not contain quotes or control"),
        ("show foo | match x | display set", "must come before filter"),
    ],
)
def test_parse_rejects_bad_pipes(command, fragment):
    with pytest.raises(ValueError, match=re.escape(fragment)):
        server.parse_show_command(command)


@pytest.mark.parametrize(
    "command,device_command,filter_names",
    [
        ("show version", "show version", []),
        ("show route | no-more", "show route", []),
        ('show route | match "a|b" | except c | last 5', "show route", ["match", "except", "last"]),
        ("show config | display set | match x", "show config | display set", ["match"]),
        ("show a | display xml | count", "show a | display xml", ["count"]),
        ("show a | MATCH x", "show a", ["match"]),
    ],
)
def test_parse_splits_device_part_from_filters(command, device_command, filter_names):
    parsed = server.parse_show_command(command)
    assert parsed.device_command == device_command
    assert [name for name, _ in parsed.filters] == filter_names


def test_parse_keeps_quoted_pipe_in_regex():
    (name, pattern), = server.parse_show_command('show a | match "x|y"').filters
    assert name == "match" and pattern.pattern == "x|y"


SAMPLE = "Vendor name : ACME\nPart number : P-1\nserial number : S9\nlaser bias : 3\nvendor rev : B\n"


@pytest.mark.parametrize(
    "pipes,expected",
    [
        ('| match "Vendor|Part|Serial"', "Vendor name : ACME\nPart number : P-1\nserial number : S9\nvendor rev : B\n"),
        ("| match nomatch", ""),
        ('| except "vendor|laser"', "Part number : P-1\nserial number : S9\n"),
        ("| find part", "Part number : P-1\nserial number : S9\nlaser bias : 3\nvendor rev : B\n"),
        ("| find nomatch", ""),
        ("| count", "Count: 5 lines\n"),
        ("| match vendor | count", "Count: 2 lines\n"),
        ("| last 2", "laser bias : 3\nvendor rev : B\n"),
        ("| last", SAMPLE),
        ("| last 0", ""),
        ("| last 99", SAMPLE),
        ("| no-more", SAMPLE),
        ('| match "vendor|laser" | except rev | last 1', "laser bias : 3\n"),
    ],
)
def test_apply_filters(pipes, expected):
    parsed = server.parse_show_command(f"show x {pipes}")
    assert server.apply_filters(SAMPLE, parsed.filters) == expected


@pytest.mark.parametrize(
    "text,limit,raw_size,kept,notice",
    [
        ("a\nb\nc\n", 100, None, "a\nb\nc\n", None),
        ("a\nb\nc\n", 0, None, "a\nb\nc\n", None),  # 0 disables the cap
        ("aaaa\nbbbb\ncccc\n", 10, None, "aaaa\nbbbb\n", "showing 10 of 15 bytes, 2 of 3 lines"),
        ("aaaa\nbbbb\ncccc\n", 12, 99, "aaaa\nbbbb\n", "(99 bytes before pipes)"),
        ("x" * 50, 10, None, "x" * 10, "showing 10 of 50 bytes"),  # no newline: hard cut
        ("\u00e9" * 10, 5, None, "\u00e9\u00e9", "of 20 bytes"),  # multi-byte safe
    ],
)
def test_cap_output(text, limit, raw_size, kept, notice):
    out = server.cap_output(text, limit, raw_size)
    if notice is None:
        assert out == text
    else:
        assert out.startswith(kept) and notice in out and "| match" in out and "Narrow the command" in out
        assert "output truncated" in out


@pytest.mark.parametrize(
    "env,expected",
    [(None, 65536), ("1024", 1024), ("0", 0)],
)
def test_output_settings(monkeypatch, env, expected):
    monkeypatch.delenv("JUNOS_MAX_OUTPUT_BYTES", raising=False)
    if env is not None:
        monkeypatch.setenv("JUNOS_MAX_OUTPUT_BYTES", env)
    assert server.OutputSettings().max_output_bytes == expected


@pytest.mark.parametrize(
    "address,expected",
    [("host.surf.net:32767", "host.surf.net"), ("host.surf.net", "host.surf.net")],
)
def test_host_only(address, expected):
    assert server._host_only(address) == expected


def test_fetch_targets_strips_port(monkeypatch):
    server._CACHE.update(targets=None, at=0.0)  # reset cache

    class FakeResp:
        def raise_for_status(self): pass
        def json(self):
            return {"r1.surf.net": {"address": "r1.surf.net:32767", "subscriptions": []}}

    monkeypatch.setattr(server.httpx, "get", lambda *a, **k: FakeResp())
    monkeypatch.setenv("ORCHESTRATOR_URL", "https://api.example.net")
    monkeypatch.setenv("GNMIC_HTTP_BASIC_USER", "gnmic")
    monkeypatch.setenv("GNMIC_HTTP_BASIC_PASSWORD", "secret")
    monkeypatch.setenv("JUNOS_SSH_USER", "ro")
    monkeypatch.setenv("JUNOS_SSH_PASSWORD", "pw")
    assert server.fetch_targets() == {"r1.surf.net": "r1.surf.net"}


def test_fetch_targets_dev_mode_bypasses_orchestrator(monkeypatch):
    server._CACHE.update(targets=None, at=0.0)  # reset cache

    def boom(*a, **k):  # orchestrator must not be called in dev mode
        raise AssertionError("httpx.get called in dev mode")

    monkeypatch.setattr(server.httpx, "get", boom)
    monkeypatch.setenv("JUNOS_DEV_MODE", "1")
    monkeypatch.setenv("JUNOS_DEV_TARGETS", '["r1.lab.net", "r2.lab.net"]')
    monkeypatch.setenv("JUNOS_SSH_USER", "ro")
    monkeypatch.setenv("JUNOS_SSH_PASSWORD", "pw")
    monkeypatch.delenv("ORCHESTRATOR_URL", raising=False)  # not required in dev mode
    assert server.fetch_targets() == {"r1.lab.net": "r1.lab.net", "r2.lab.net": "r2.lab.net"}
    assert server.list_devices() == ["r1.lab.net", "r2.lab.net"]


FLEET = {
    "aac001a-jnx-01.dcn.surf.net": "aac001a-jnx-01.dcn.surf.net",
    "aac001a-jnx-02.dcn.surf.net": "aac001a-jnx-02.dcn.surf.net",
    "lw003a-jnx-03.dcn.surf.net": "lw003a-jnx-03.dcn.surf.net",
    # two FQDNs sharing the short name "dup-jnx-01"
    "dup-jnx-01.dcn.surf.net": "dup-jnx-01.dcn.surf.net",
    "dup-jnx-01.other.surf.net": "dup-jnx-01.other.surf.net",
}
# many near-identical names, to prove suggestions are capped
CROWDED = {f"cr{n:03d}a-jnx-01.dcn.surf.net": f"cr{n:03d}a-jnx-01.dcn.surf.net" for n in range(40)}


@pytest.mark.parametrize(
    "device,expected",
    [
        pytest.param("aac001a-jnx-01.dcn.surf.net", "aac001a-jnx-01.dcn.surf.net", id="exact-fqdn"),
        pytest.param("AAC001A-JNX-01", "aac001a-jnx-01.dcn.surf.net", id="uppercase-short"),
        pytest.param("aac001a-jnx-01", "aac001a-jnx-01.dcn.surf.net", id="lowercase-short"),
        pytest.param("  Aac001A-Jnx-01.DCN.surf.NET\n", "aac001a-jnx-01.dcn.surf.net", id="mixed-case-fqdn-whitespace"),
        pytest.param("dup-jnx-01", None, id="ambiguous-short-never-picked"),
        pytest.param("dup-jnx-01.other.surf.net", "dup-jnx-01.other.surf.net", id="ambiguous-short-full-fqdn-ok"),
        pytest.param("aac001a-jnx", None, id="prefix-is-not-a-match"),
        pytest.param("lw003a-mer01-dist-03", None, id="unmanaged-switch-not-fuzzy-resolved"),
    ],
)
def test_resolve_device(device, expected):
    assert server.resolve_device(device, FLEET) == expected


@pytest.mark.parametrize(
    "targets,device,must_contain,must_not_contain,max_suggestions",
    [
        pytest.param(
            FLEET, "nope", ["unknown device 'nope': not managed by this server", "list_devices"],
            ["lw003a-jnx-03", "aac001a-jnx-01"], 0, id="unknown-short-error-no-full-list",
        ),
        pytest.param(
            FLEET, "aac001a-jnx-1", ["Similar names of other devices:", "aac001a-jnx-01.dcn.surf.net"],
            ["dup-jnx-01"], 5, id="near-miss-suggested",
        ),
        pytest.param(
            FLEET, "dup-jnx-01", ["dup-jnx-01.dcn.surf.net", "dup-jnx-01.other.surf.net"],
            [], 5, id="ambiguous-lists-candidates",
        ),
        pytest.param(
            CROWDED, "cr0xxa-jnx-01", ["Similar names of other devices:"],
            [], 5, id="suggestions-capped-at-5",
        ),
    ],
)
def test_run_show_command_unknown_device(monkeypatch, targets, device, must_contain, must_not_contain, max_suggestions):
    monkeypatch.setattr(server, "fetch_targets", lambda: targets)
    monkeypatch.setattr(server, "run_show", lambda *a: pytest.fail("must not run on an unresolved device"))
    out = server.run_show_command(device, "show version")
    assert all(text in out for text in must_contain)
    assert not any(text in out for text in must_not_contain)
    assert out.count(".dcn.surf.net") + out.count(".other.surf.net") <= max_suggestions
    assert len(out) < 600


@pytest.mark.parametrize(
    "device",
    [
        pytest.param("r1.surf.net", id="exact-fqdn"),
        pytest.param("R1", id="uppercase-short"),
        pytest.param(" R1.Surf.NET ", id="mixed-case-fqdn"),
    ],
)
def test_run_show_command_resolves_device(monkeypatch, device):
    monkeypatch.setattr(server, "fetch_targets", lambda: {"r1.surf.net": "r1.surf.net"})
    monkeypatch.setattr(server, "run_show", lambda fqdn, cmd: f"OUT {fqdn} {cmd}")
    assert server.run_show_command(device, "show version") == "OUT r1.surf.net show version"


def test_run_show_command_dispatches(monkeypatch):
    monkeypatch.setattr(server, "fetch_targets", lambda: {"r1": "r1.surf.net"})
    monkeypatch.setattr(server, "run_show", lambda fqdn, cmd: f"OUT {fqdn} {cmd}")
    out = server.run_show_command("r1", "  show version ")
    assert out == "OUT r1.surf.net show version"


@pytest.fixture
def fake_device(monkeypatch):
    """Patch the device so run_show_command returns `output`; records the command sent."""
    sent = []

    def install(output):
        monkeypatch.setattr(server, "fetch_targets", lambda: {"r1": "r1.surf.net"})
        monkeypatch.setattr(server, "run_show", lambda fqdn, cmd: sent.append(cmd) or output)
        return sent

    return install


def test_run_show_command_filters_server_side(fake_device):
    sent = fake_device(SAMPLE)
    out = server.run_show_command("r1", 'show interfaces diagnostics optics x | match "vendor|part"')
    assert sent == ["show interfaces diagnostics optics x"]  # filter pipes never reach the device
    assert out == "Vendor name : ACME\nPart number : P-1\nvendor rev : B\n"


def test_run_show_command_forwards_display_pipe(fake_device):
    sent = fake_device(SAMPLE)
    server.run_show_command("r1", "show configuration | display set | match x")
    assert sent == ["show configuration | display set"]


def test_run_show_command_no_match_says_so(fake_device):
    fake_device(SAMPLE)
    assert "no lines left" in server.run_show_command("r1", "show x | match zzz")


def test_run_show_command_caps_output(fake_device, monkeypatch):
    monkeypatch.setenv("JUNOS_MAX_OUTPUT_BYTES", "100")
    fake_device("line of text\n" * 1000)
    out = server.run_show_command("r1", "show route")
    assert len(out) < 600 and "output truncated: showing" in out and "of 13000 bytes" in out


def test_run_show_command_cap_applies_after_filters(fake_device, monkeypatch):
    monkeypatch.setenv("JUNOS_MAX_OUTPUT_BYTES", "100")
    fake_device("keep\n" + "drop\n" * 1000)
    assert server.run_show_command("r1", "show route | match keep") == "keep\n"


def test_run_show_command_device_error_not_filtered(monkeypatch):
    def boom(fqdn, cmd):
        raise server.DeviceError("could not connect to r1.surf.net: timeout")

    monkeypatch.setattr(server, "fetch_targets", lambda: {"r1": "r1.surf.net"})
    monkeypatch.setattr(server, "run_show", boom)
    assert "could not connect" in server.run_show_command("r1", "show x | match nothing")


def test_run_show_command_unsupported_pipe(monkeypatch):
    monkeypatch.setattr(server, "fetch_targets", lambda: {"r1": "r1.surf.net"})
    with pytest.raises(ValueError, match="Supported pipes"):
        server.run_show_command("r1", "show x | resolve")


def test_run_show_command_rejects_non_show(monkeypatch):
    monkeypatch.setattr(server, "fetch_targets", lambda: {"r1": "r1.surf.net"})
    with pytest.raises(ValueError, match="only show commands"):
        server.run_show_command("r1", "request system reboot")


def test_list_devices(monkeypatch):
    monkeypatch.setattr(server, "fetch_targets", lambda: {"b": "b.net", "a": "a.net"})
    assert server.list_devices() == ["a", "b"]


@pytest.mark.parametrize(
    "env,expected",
    [
        pytest.param({}, "stdio", id="default-stdio"),
        pytest.param({"JUNOS_MCP_TRANSPORT": "stdio"}, "stdio", id="explicit-stdio"),
        pytest.param({"JUNOS_MCP_TRANSPORT": "streamable-http"}, "streamable-http", id="streamable-http"),
    ],
)
def test_main_passes_transport_from_env(monkeypatch, env, expected):
    monkeypatch.delenv("JUNOS_MCP_TRANSPORT", raising=False)
    [monkeypatch.setenv(name, value) for name, value in env.items()]
    calls = []
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: calls.append(kwargs))
    server.main()
    assert calls == [{"transport": expected}]


@pytest.mark.parametrize(
    "env,expected",
    [
        pytest.param({}, ("127.0.0.1", 8000, "/mcp", False, False), id="defaults"),
        pytest.param(
            {"FASTMCP_HOST": "0.0.0.0", "FASTMCP_PORT": "9000", "FASTMCP_STATELESS_HTTP": "true"},
            ("0.0.0.0", 9000, "/mcp", True, False),
            id="container-stateless",
        ),
        pytest.param(
            {"FASTMCP_STREAMABLE_HTTP_PATH": "/x", "FASTMCP_JSON_RESPONSE": "1"},
            ("127.0.0.1", 8000, "/x", False, True),
            id="path-and-json",
        ),
    ],
)
def test_http_settings(monkeypatch, env, expected):
    [monkeypatch.delenv(name, raising=False) for name in ("FASTMCP_HOST", "FASTMCP_PORT", "FASTMCP_STATELESS_HTTP",
                                                           "FASTMCP_STREAMABLE_HTTP_PATH", "FASTMCP_JSON_RESPONSE")]
    [monkeypatch.setenv(name, value) for name, value in env.items()]
    got = server.HttpSettings()
    assert (got.host, got.port, got.streamable_http_path, got.stateless_http, got.json_response) == expected


def _call_tool(name, arguments):
    return asyncio.run(server.mcp.call_tool(name, arguments))


def test_tools_are_registered_async_with_original_schema():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(tools) == {"list_devices", "run_show_command"}
    assert tools["run_show_command"].inputSchema["required"] == ["device", "command"]
    assert "read-only JUNOS" in tools["run_show_command"].description


def test_blocking_commands_do_not_stall_the_event_loop(monkeypatch):
    """A slow device call must not block other requests; concurrency is capped."""
    monkeypatch.setenv("JUNOS_MAX_CONCURRENT_COMMANDS", "2")
    monkeypatch.setattr(server, "_SLOTS", None)
    monkeypatch.setattr(server, "fetch_targets", lambda: {"r1": "r1.example.net"})
    lock, running, peak = threading.Lock(), [0], [0]

    def slow_run_show(fqdn, command):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)
        with lock:
            running[0] -= 1
        return "ok\n"

    monkeypatch.setattr(server, "run_show", slow_run_show)
    ticks = []

    async def ticker():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    async def main():
        task = asyncio.create_task(ticker())
        await asyncio.gather(*(server.mcp.call_tool("run_show_command", {"device": "r1", "command": "show x"}) for _ in range(6)))
        task.cancel()

    asyncio.run(main())
    assert peak[0] == 2
    # six 0.2 s commands, two at a time, take ~0.6 s; a blocked loop would tick only a handful of times
    assert len(ticks) > 20


@pytest.mark.parametrize(
    "env, expected",
    [
        ({}, 8),
        ({"JUNOS_MAX_CONCURRENT_COMMANDS": "3"}, 3),
    ],
)
def test_concurrency_settings(monkeypatch, env, expected):
    monkeypatch.delenv("JUNOS_MAX_CONCURRENT_COMMANDS", raising=False)
    [monkeypatch.setenv(name, value) for name, value in env.items()]
    assert server.ConcurrencySettings().max_concurrent == expected
