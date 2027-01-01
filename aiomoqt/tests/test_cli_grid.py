"""The CLI grid is a contract, not a convention.

Two kinds of test here:

  grid semantics  — what each shared group adds, its defaults, and the
                    guards (datagram fit, URL-vs-listener).
  cross-tool      — every shipped tool is introspected and asserted to
                    use the grid's letters for the grid's meanings.
                    This is the test that keeps the flags from drifting
                    apart again: adding `-n` for "number of subscribers"
                    to some future tool fails here.
"""
import argparse
import importlib
import re
import subprocess
import sys

import pytest

from aiomoqt.utils import cli


TOOLS = [
    "pub_bench", "sub_bench", "loopback_bench", "adaptive_bench",
    "pub_server", "load_sim", "relay_probe",
    "moq_interop_client", "moq_interop_relay", "moqtest_origin",
    "pub_media", "sub_media", "abr_ingest", "moq_fabric_probe", "moq_fabric_bench",
    "aiomoqt.agent.mcp.bridge", "aiomoqt.agent.mcp.connect",
]

EXAMPLES = ["pub_example", "sub_example", "join_example", "server_example",
            "agent_example", "a2a_example", "mcp_example"]

# One letter, one meaning, everywhere it appears.
SHORT_FLAG_MEANING = {
    "-N": "namespace",
    "-T": "trackname",
    "-D": "datagram",
    "-s": "object_size",
    "-g": "group_size",
    "-P": "streams",
    "-r": "rate",
    "-t": "duration",
    "-i": "interval",
    "-k": "insecure",
    "-d": "debug",
    "-p": "port",
    "-Q": "quic",
    "-W": "wt",
}

# Flags another program invokes a tool with. moq_interop_client follows
# moq-interop-runner docs/TEST-CLIENT-INTERFACE.md ("Options"):
#   -r, --relay <URL>   -t, --test <NAME>   -l, --list   -v, --verbose
EXTERNAL_CONTRACT = {
    "moq_interop_client": {"-r": "--relay", "-t": "--test",
                           "-l": "--list", "-v": "--verbose"},
}


def _module(tool, package="aiomoqt.tools"):
    """A tool in `package`, or one named by its full module path."""
    return importlib.import_module(
        tool if "." in tool else f"{package}.{tool}")


def _parser_actions(mod_name, package="aiomoqt.tools"):
    """Build a tool's parser without running it, and return its actions.

    Tools construct their parser inside parse_args(); we intercept the
    ArgumentParser rather than calling parse_args (which would exit).
    """
    mod = _module(mod_name, package)
    captured = []
    real_init = argparse.ArgumentParser.__init__

    def spy(self, *a, **kw):
        real_init(self, *a, **kw)
        captured.append(self)

    argparse.ArgumentParser.__init__ = spy
    try:
        try:
            mod.parse_args([]) if _takes_argv(mod) else mod.parse_args()
        except (SystemExit, TypeError, AttributeError):
            pass          # missing required args — the parser still built
    finally:
        argparse.ArgumentParser.__init__ = real_init
    if not captured:
        pytest.skip(f"{mod_name}: no parser captured")
    return [a for p in captured for a in p._actions]


def _takes_argv(mod):
    import inspect
    try:
        return len(inspect.signature(mod.parse_args).parameters) > 0
    except (ValueError, AttributeError):
        return False


# -- grid semantics --------------------------------------------------

def test_defaults_are_single_sourced():
    p = cli.make_parser("t")
    cli.add_publisher_media(p)
    a = p.parse_args([])
    assert a.object_size == cli.DEFAULT_OBJECT_SIZE == 4096
    assert a.group_size == cli.DEFAULT_GROUP_SIZE == 4096
    assert a.streams == 1 and a.rate == 0 and a.datagram is False


def test_endpoint_is_positional_and_transport_free():
    p = cli.make_parser("t")
    cli.add_endpoint(p)
    a = p.parse_args(["moqt://h:4433/x"])
    assert a.url == "moqt://h:4433/x"
    # the scheme carries the transport — no -q anywhere on the grid
    assert not any(o == "-q" for act in p._actions for o in act.option_strings)


@pytest.mark.parametrize("argv,expect", [
    ([], (False, True)),                 # neither = WT
    (["-W"], (False, True)),
    (["-Q"], (True, False)),
    (["-Q", "-W"], (True, True)),        # both = dual serve, one port
])
def test_listener_resolution(argv, expect):
    p = cli.make_parser("t")
    cli.add_listener(p)
    assert cli.resolve_listener(p.parse_args(argv)) == expect


def test_trackname_prefix_alias_resolves():
    p = cli.make_parser("t")
    cli.add_identity(p)
    assert p.parse_args(["--track", "abc"]).trackname == "abc"


def test_datagram_guard_rejects_unfittable_object():
    p = cli.make_parser("t")
    cli.add_publisher_media(p)
    args = p.parse_args(["-D", "-s", str(cli.DGRAM_MAX_OBJECT + 1)])
    with pytest.raises(SystemExit):
        cli.check_datagram(p, args)


def test_datagram_guard_allows_fitting_object():
    p = cli.make_parser("t")
    cli.add_publisher_media(p)
    args = p.parse_args(["-D", "-s", str(cli.DGRAM_MAX_OBJECT)])
    cli.check_datagram(p, args)   # no raise


@pytest.mark.parametrize("tool,argv", [
    ("aiomoqt.tools.pub_bench", ["https://localhost:4433/moq"]),
    ("aiomoqt.tools.pub_bench", ["localhost:4433"]),
    ("aiomoqt.tools.pub_server", ["-W"]),
    ("aiomoqt.tools.loopback_bench", ["-W"]),
    ("aiomoqt.examples.pub_example", ["https://localhost:4433/moq"]),
])
def test_datagram_accepted_over_webtransport(tool, argv, monkeypatch):
    mod = importlib.import_module(tool)
    monkeypatch.setattr(sys, "argv", [tool, *argv, "--datagram", "-s", "512"])
    assert mod.parse_args().datagram is True


def test_url_and_listener_options_are_mutually_exclusive():
    p = cli.make_parser("t")
    p.add_argument("url", nargs="?")
    cli.add_listener(p)
    with pytest.raises(SystemExit):
        cli.check_url_vs_listener(p, p.parse_args(["moqt://h", "-Q"]))
    cli.check_url_vs_listener(p, p.parse_args(["moqt://h"]))       # ok
    cli.check_url_vs_listener(p, p.parse_args(["-Q"]))             # ok


def _groups():
    return [getattr(cli, n) for n in sorted(dir(cli))
            if n.startswith("add_") and callable(getattr(cli, n))]


def _group_flags(fn, **kw):
    p = cli.make_parser("t")
    fn(p, **kw)
    return sorted(tuple(a.option_strings) or (a.dest,) for a in p._actions)


def _other_value(default):
    if isinstance(default, bool):
        return not default
    if default is None:
        return "other"
    if isinstance(default, (int, float)):
        return default + 1
    return "other"


def test_groups_take_no_feature_toggles():
    """The anti-drift property: a caller cannot ask for a subset, so
    every tool that adds a group gets the identical flag set. Arguments
    may set defaults only."""
    import inspect
    groups = _groups()
    assert len(groups) >= 12
    for fn in groups:
        params = list(inspect.signature(fn).parameters.values())[1:]
        assert not [prm.name for prm in params
                    if isinstance(prm.default, bool)], fn.__name__
        base = _group_flags(fn)
        for prm in params:
            try:
                flags = _group_flags(fn, **{prm.name: _other_value(prm.default)})
            except (TypeError, ValueError):
                # An unannotated None default may be numeric.
                flags = _group_flags(fn, **{prm.name: 1})
            assert flags == base, (
                f"{fn.__name__}({prm.name}=...) changes the flag set")


# -- cross-tool consistency -----------------------------------------

@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_tool_short_flags_match_grid(tool):
    pkg = "aiomoqt.tools" if tool in TOOLS else "aiomoqt.examples"
    contract = EXTERNAL_CONTRACT.get(tool, {})
    for act in _parser_actions(tool, pkg):
        for opt in act.option_strings:
            if opt in SHORT_FLAG_MEANING and opt not in contract:
                want = SHORT_FLAG_MEANING[opt]
                assert act.dest == want, (
                    f"{tool}: {opt} means {act.dest!r} but the grid "
                    f"reserves it for {want!r}")


def test_short_flag_has_one_meaning_across_tools():
    meanings = {}
    for tool in TOOLS + EXAMPLES:
        pkg = "aiomoqt.tools" if tool in TOOLS else "aiomoqt.examples"
        contract = EXTERNAL_CONTRACT.get(tool, {})
        for act in _parser_actions(tool, pkg):
            for opt in act.option_strings:
                if opt.startswith("--") or opt in contract:
                    continue
                meanings.setdefault(opt, {}).setdefault(act.dest, []).append(
                    tool)
    clashes = {o: m for o, m in meanings.items() if len(m) > 1}
    assert not clashes


def test_setup_timeout_follows_duration():
    assert cli.setup_timeout(argparse.Namespace(duration=0)) == cli.SETUP_TIMEOUT_S
    assert cli.setup_timeout(argparse.Namespace(duration=300)) == 300


@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_streams_take_one_or_more(tool):
    package = "aiomoqt.examples" if tool in EXAMPLES else "aiomoqt.tools"
    for action in _parser_actions(tool, package):
        if "-P" in action.option_strings:
            assert action.type is cli.positive_int, tool
    with pytest.raises(argparse.ArgumentTypeError):
        cli.positive_int("0")


@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_duration_defaults_to_no_limit(tool):
    package = "aiomoqt.examples" if tool in EXAMPLES else "aiomoqt.tools"
    for action in _parser_actions(tool, package):
        if "--duration" in action.option_strings:
            assert action.default == 0, tool


# A duration flag's metavar names its unit, one spelling per unit.
TIME_METAVARS = {"MS", "SECONDS"}
_OTHER_TIME_METAVAR = re.compile(
    r"^(S|SEC|SECS|SECOND|MSEC|MSECS|MILLIS|MILLISECONDS)$", re.I)
_TIME_HELP = re.compile(r"(?<!per )\b(seconds|milliseconds|ms)\b", re.I)
# Flags whose help names a duration that is not their value.
_TIME_IN_HELP_ONLY = {"--cc-options", "--exit", "--output-file", "--quic-port",
                      "--fc-window", "--fec-block", "--msfts-packets",
                      "--max-queued-bytes"}


@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_duration_flags_state_their_unit(tool):
    package = "aiomoqt.examples" if tool in EXAMPLES else "aiomoqt.tools"
    for a in _parser_actions(tool, package):
        if not a.option_strings or a.nargs == 0 or a.choices:
            continue
        flag = max(a.option_strings, key=len)
        assert not _OTHER_TIME_METAVAR.match(str(a.metavar or "")), (
            tool, flag, a.metavar)
        timed = (flag.endswith("-ms") or a.metavar in TIME_METAVARS
                 or flag not in _TIME_IN_HELP_ONLY
                 and _TIME_HELP.search(a.help or ""))
        assert not timed or a.metavar in TIME_METAVARS, (tool, flag, a.metavar)


@pytest.mark.parametrize("tool", sorted(EXTERNAL_CONTRACT))
def test_external_contract_matches_its_interface(tool):
    contract = EXTERNAL_CONTRACT[tool]
    acts = _parser_actions(tool)
    for short, long_ in contract.items():
        owners = [a for a in acts if short in a.option_strings]
        assert len(owners) == 1, short
        assert owners[0].option_strings == [short, long_]
        assert owners[0].dest == long_[2:]
    shorts = {o for a in acts for o in a.option_strings
              if not o.startswith("--")}
    assert shorts == set(contract) | {"-h", "-?"}


@pytest.mark.parametrize("tool", TOOLS)
def test_no_tool_reintroduces_dash_q_transport(tool):
    """-q used to mean 'force raw QUIC'. The URL scheme owns that now."""
    for act in _parser_actions(tool):
        assert "-q" not in act.option_strings, (
            f"{tool}: -q is retired — the URL scheme selects transport")


@pytest.mark.parametrize("tool", TOOLS)
def test_draft_is_long_only(tool):
    for act in _parser_actions(tool):
        if act.dest == "draft":
            assert all(o.startswith("--") for o in act.option_strings), (
                f"{tool}: --draft must stay long-only ({act.option_strings})")


@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_uvloop_is_gone(tool):
    pkg = "aiomoqt.tools" if tool in TOOLS else "aiomoqt.examples"
    for act in _parser_actions(tool, pkg):
        assert "--uvloop" not in act.option_strings, (
            f"{tool}: --uvloop was removed — it never helped")


HELP_FLAGS = ("-h", "-?", "--help")


@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_help_action_is_the_shared_one(tool):
    pkg = "aiomoqt.tools" if tool in TOOLS else "aiomoqt.examples"
    helps = [a for a in _parser_actions(tool, pkg)
             if isinstance(a, argparse._HelpAction)]
    assert [tuple(a.option_strings) for a in helps] == [HELP_FLAGS]


@pytest.mark.parametrize("flag", HELP_FLAGS)
@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_help_flags_print_help(tool, flag, monkeypatch, capsys):
    pkg = "aiomoqt.tools" if tool in TOOLS else "aiomoqt.examples"
    mod = _module(tool, pkg)
    monkeypatch.setattr(sys, "argv", [tool, flag])
    with pytest.raises(SystemExit) as e:
        mod.parse_args([flag]) if _takes_argv(mod) else mod.parse_args()
    assert e.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_packaging_flag_agrees_across_media_tools():
    """--packaging is long-only and offers the same choices on both media
    tools: no new letter, no per-tool subset."""
    from aiomoqt.media import MEDIA_PACKAGINGS
    for tool in ("pub_media", "sub_media"):
        acts = [a for a in _parser_actions(tool) if a.dest == "packaging"]
        assert len(acts) == 1, tool
        assert acts[0].option_strings == ["--packaging"], tool
        assert tuple(acts[0].choices) == MEDIA_PACKAGINGS, tool


@pytest.mark.parametrize("tool,group", [
    ("pub_media", "add_analytics_request"),
    ("sub_media", "add_analytics_reporting"),
])
def test_analytics_flags_are_the_grid_group(tool, group):
    """Every --analytics* flag of a media tool comes from its grid groups:
    catalog publishers ask, catalog subscribers follow, and both take
    --analytics-allow."""
    flags = {o for a in _parser_actions(tool) for o in a.option_strings
             if o.startswith("--analytics")}
    want = {o for g in (getattr(cli, group), cli.add_analytics_allow)
            for opts in _group_flags(g) for o in opts
            if o.startswith("--analytics")}
    assert flags == want


@pytest.mark.parametrize("tool", ["pub_media", "sub_media"])
def test_session_analytics_flag_is_the_grid_group(tool):
    """--session-analytics on the media tools: the grid's, long only, off
    by default, as aiomoqt-relay's flag of that name is."""
    acts = [a for a in _parser_actions(tool) if a.dest == "session_analytics"]
    assert [tuple(a.option_strings) for a in acts] == _group_flags(
        cli.add_session_analytics) == [("--session-analytics",)]
    assert acts[0].default is False and acts[0].nargs == 0
    relay = [a for a in _parser_actions("moq_interop_relay")
             if a.dest == "session_analytics"]
    assert relay[0].option_strings == ["--session-analytics"]
    assert relay[0].nargs == 0


@pytest.mark.parametrize("tool", ["pub_media", "sub_media"])
def test_ca_file_is_the_grid_group(tool):
    """--ca-file on the media tools: the grid's, long only, the system's
    trust store by default, reaching MOQTClient as ca_file."""
    acts = [a for a in _parser_actions(tool) if a.dest == "ca_file"]
    assert [tuple(a.option_strings) for a in acts] == _group_flags(
        cli.add_ca_file) == [("--ca-file",)]
    assert acts[0].default is None
    args = argparse.Namespace(ca_file=cli.__file__)
    assert cli.transport_kwargs(args)["ca_file"] == cli.__file__
    assert "ca_file" not in cli.transport_kwargs(args, listen=True)


@pytest.mark.parametrize("tool", ["pub_media", "sub_media"])
def test_session_analytics_request_flags_are_the_grid_group(tool):
    """The client's report request on the media tools: the grid's flags,
    long only, asking nothing by default."""
    want = _group_flags(cli.add_session_analytics_request)
    assert want == [("--session-analytics-request",),
                    ("--session-analytics-request-interval",)]
    acts = [a for a in _parser_actions(tool)
            if a.dest.startswith("session_analytics_request")]
    assert sorted(tuple(a.option_strings) for a in acts) == want
    assert all(a.default is None for a in acts)


@pytest.mark.parametrize("tool,default", [
    ("sub_media", 0), ("sub_bench", 0), ("adaptive_bench", 0), ("load_sim", 0),
    ("loopback_bench", 0), ("moq_fabric_bench", 5000),
    ("aiomoqt.examples.sub_example", 0), ("aiomoqt.examples.join_example", 0),
])
def test_delivery_timeout_is_the_grid_group(tool, default):
    """--delivery-timeout on the subscribing tools: the grid's, long only,
    0 (none) by default; moq-fabric-bench keeps FabricNode's 5000."""
    acts = [a for a in _parser_actions(tool) if a.dest == "delivery_timeout"]
    assert [tuple(a.option_strings) for a in acts] == _group_flags(
        cli.add_delivery_timeout) == [("--delivery-timeout",)]
    assert acts[0].default == default and acts[0].help == next(
        a.help for a in _grid_actions(cli.add_delivery_timeout))


@pytest.mark.parametrize("tool", ["pub_media", "pub_bench", "pub_server",
                                  "aiomoqt.examples.pub_example"])
def test_publisher_delivery_timeout_is_the_grid_group(tool):
    """--delivery-timeout on the publishing tools: the grid's publisher
    group, long only, 0 (none) by default."""
    acts = [a for a in _parser_actions(tool) if a.dest == "delivery_timeout"]
    assert [tuple(a.option_strings) for a in acts] == _group_flags(
        cli.add_publisher_delivery_timeout) == [("--delivery-timeout",)]
    assert acts[0].default == 0 and acts[0].help == next(
        a.help for a in _grid_actions(cli.add_publisher_delivery_timeout))


def test_on_done_is_the_grid_group():
    """--on-done on sub_media: the grid's, long only, stop by default."""
    acts = [a for a in _parser_actions("sub_media") if a.dest == "on_done"]
    assert [tuple(a.option_strings) for a in acts] == _group_flags(
        cli.add_on_done) == [("--on-done",)]
    assert tuple(acts[0].choices) == cli.ON_DONE == ("stop", "resubscribe")
    assert acts[0].default == "stop" and acts[0].help == next(
        a.help for a in _grid_actions(cli.add_on_done))


@pytest.mark.parametrize("tool,gone", [
    ("sub_media", ("--deadline", "--resubscribe")),
    ("adaptive_bench", ("--too-far-behind",)),
])
def test_retired_flag_names_are_gone(tool, gone):
    flags = {f for a in _parser_actions(tool) for f in a.option_strings}
    assert not flags & set(gone), flags & set(gone)


def _grid_actions(fn):
    p = cli.make_parser("t")
    fn(p)
    return p._actions


def test_load_sim_draft_takes_a_draft_list():
    acts = [a for a in _parser_actions("load_sim") if a.dest == "draft"]
    assert acts[0].type("22,20") == [22, 20]
    assert "22" in acts[0].help


@pytest.mark.parametrize("argv,insecure", [
    ([], True), (["-k"], True), (["--insecure"], True),
    (["--cert", "c.pem", "--key", "k.pem"], False),
    (["--cert", "c.pem", "--key", "k.pem", "-k"], True),
])
def test_loopback_bench_insecure(monkeypatch, argv, insecure):
    from aiomoqt.tools import loopback_bench
    monkeypatch.setattr(sys, "argv", ["loopback_bench", *argv])
    args = loopback_bench.parse_args()
    assert args.insecure is insecure
    assert args.cert


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_takes_the_logging_flags(tool):
    flags = {o for a in _parser_actions(tool) for o in a.option_strings}
    assert {"--log-level", "--log"} <= flags


@pytest.mark.parametrize("argv, expected", [
    ([], {}),
    (["--cc-algo", "cubic", "--cc-options", "Q0.02", "--batching",
      "--fc-window", "67108864",
      "--max-queued-bytes", "0", "--max-inflight-bytes", "0", "--keepalive", "2.5"],
     {"congestion_control_algorithm": "cubic",
      "congestion_control_options": "Q0.02", "batching": True,
      "flow_control_window": 67108864, "tx_max_queued_bytes": 0,
      "tx_max_inflight_bytes": None, "keep_alive_interval": 2.5}),
    (["--max-inflight-bytes", "4096"], {"tx_max_inflight_bytes": 4096}),
])
def test_transport_kwargs(argv, expected):
    p = argparse.ArgumentParser()
    cli.add_session(p)
    cli.add_keepalive(p)
    cc_default = p.get_default("cc_algo")
    if cc_default is not None:
        expected.setdefault("congestion_control_algorithm", cc_default)
    assert cli.transport_kwargs(p.parse_args(argv)) == expected


def test_pub_server_batching_is_the_grid_flag():
    assert ("--batching",) in _group_flags(cli.add_session)
    p = cli.make_parser("t")
    cli.add_batching(p)
    want = [(a.option_strings, a.default, a.help) for a in p._actions]
    acts = [a for a in _parser_actions("pub_server") if a.dest == "batching"]
    assert [(a.option_strings, a.default, a.help) for a in acts] == want


def test_pub_server_workers_means_what_the_relays_does():
    def workers(tool):
        return [(a.option_strings, a.type, a.default, a.help)
                for a in _parser_actions(tool) if a.dest == "workers"]
    assert workers("pub_server") == workers("moq_interop_relay")
    assert workers("pub_server")[0][0] == ["--workers"]


FABRIC_NODE_FLAGS = {"--peer", "--node-id", "--node-metric"}
MOQ_FABRIC_LISTENER_FLAGS = {"--bind", "-p", "--port", "--cert", "--key"}


@pytest.mark.parametrize("tool", ["moq_fabric_probe", "moq_fabric_bench",
                                  "moq_interop_relay"])
def test_moq_fabric_node_flags_are_the_grid_group(tool):
    acts = {o: a for a in _parser_actions(tool) for o in a.option_strings}
    assert FABRIC_NODE_FLAGS <= set(acts)
    assert acts["--peer"].type is cli.peer_address
    assert acts["--peer"].default is None
    from aiomoqt.moq_fabric import LEAF_METRIC
    from aiomoqt.moq_fabric.wire import DEFAULT_NODE_METRIC
    want = (DEFAULT_NODE_METRIC if tool == "moq_interop_relay"
            else LEAF_METRIC)
    assert acts["--node-metric"].default == want
    if tool == "moq_interop_relay":
        # The relay's own --bind/--port/--cert/--key; the fabric listens
        # on --peer-port, and -p stays unused.
        assert acts["--peer-port"].default is None
        assert "-p" not in acts
        assert acts["--port"].default == 4443
    else:
        assert MOQ_FABRIC_LISTENER_FLAGS <= set(acts)
        assert "--peer-port" not in acts


def test_relay_moq_fabric_flags_parse():
    from aiomoqt.tools import moq_interop_relay as relay
    a = relay.parse_args([])
    assert a.peer is None and a.peer_port is None
    assert a.node_id is None and a.node_metric == 100
    a = relay.parse_args(["--peer", "10.0.0.1", "--peer", "[::1]:9",
                          "--peer-port", "0", "--node-id", "9.9:1",
                          "--node-metric", "200"])
    assert a.peer == [("10.0.0.1", 33434), ("::1", 9)]
    assert (a.peer_port, a.node_id, a.node_metric) == (0, "9.9:1", 200)
    with pytest.raises(SystemExit):
        relay.parse_args(["--peer", "h:0"])


CLIENT_CERT_FLAGS = {"--client-cert", "--client-key"}
CLIENT_AUTH_FLAGS = {"--client-ca", "--client-auth"}


def test_mutual_tls_flags_are_long_only_grid_groups():
    session = {o for opts in _group_flags(cli.add_session) for o in opts}
    tls = {o for opts in _group_flags(cli.add_tls) for o in opts}
    assert CLIENT_CERT_FLAGS <= session and not CLIENT_AUTH_FLAGS & session
    assert CLIENT_AUTH_FLAGS <= tls and not CLIENT_CERT_FLAGS & tls
    fabric = {o for opts in _group_flags(cli.add_moq_fabric_listener)
              for o in opts}
    assert not (CLIENT_CERT_FLAGS | CLIENT_AUTH_FLAGS) & fabric
    base = set(_group_flags(lambda p: None))
    for fn in (cli.add_client_cert, cli.add_client_auth):
        added = set(_group_flags(fn)) - base
        assert len(added) == 2
        assert all(len(o) == 1 and o[0].startswith("--") for o in added)


@pytest.mark.parametrize("tool", ["moq_interop_relay", "sub_media"])
def test_listening_tools_take_the_mutual_tls_flags(tool):
    flags = {o for a in _parser_actions(tool) for o in a.option_strings}
    assert CLIENT_AUTH_FLAGS <= flags
    if tool == "moq_interop_relay":
        assert CLIENT_CERT_FLAGS <= flags


@pytest.fixture
def pem_files(tmp_path, monkeypatch):
    for name in ("c.pem", "k.pem", "ca.pem"):
        (tmp_path / name).write_text("x")
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("argv, listen, expected", [
    (["--client-cert", "c.pem", "--client-key", "k.pem"], False,
     {"client_cert": "c.pem", "client_key": "k.pem"}),
    (["--client-cert", "c.pem", "--client-key", "k.pem"], True, {}),
    (["--client-ca", "ca.pem"], True,
     {"client_ca": "ca.pem", "client_cert_required": True}),
    (["--client-ca", "ca.pem", "--client-auth", "optional"], True,
     {"client_ca": "ca.pem", "client_cert_required": False}),
    (["--client-ca", "ca.pem"], False, {}),
])
def test_transport_kwargs_mutual_tls(argv, listen, expected, pem_files):
    p = argparse.ArgumentParser()
    cli.add_session(p)
    cli.add_tls(p)
    kw = cli.transport_kwargs(p.parse_args(argv), listen=listen)
    kw.pop("congestion_control_algorithm", None)
    assert kw == expected


@pytest.mark.parametrize("argv, listen, message", [
    (["--client-cert", "c.pem"], False, "give both"),
    (["--client-key", "k.pem"], False, "give both"),
    (["--client-auth", "optional"], True, "needs --client-ca"),
    (["--client-cert", "c.pem", "--client-key", "gone.pem"], False,
     "--client-key: no such file"),
    (["--client-cert", "gone.pem", "--client-key", "k.pem"], False,
     "--client-cert: no such file"),
    (["--client-ca", "gone.pem"], True, "--client-ca: no such file"),
])
def test_transport_kwargs_mutual_tls_refuses_misuse(argv, listen, message,
                                                    pem_files):
    p = argparse.ArgumentParser()
    cli.add_session(p)
    cli.add_tls(p)
    with pytest.raises(SystemExit, match=message):
        cli.transport_kwargs(p.parse_args(argv), listen=listen)


@pytest.mark.parametrize("mod,script", [
    ("load_sim", "moq-load-sim"), ("relay_probe", "moq-relay-probe")])
def test_usage_names_the_console_script(mod, script):
    out = subprocess.run(
        [sys.executable, "-m", f"aiomoqt.tools.{mod}", "--help"],
        capture_output=True, text=True, timeout=60)
    assert out.returncode == 0
    assert out.stdout.startswith(f"usage: {script} ")
