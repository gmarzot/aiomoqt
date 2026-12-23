"""sub_bench --rendezvous-timeout through aiomoqt-relay: a SUBSCRIBE sent
before its publisher exists is held for it, and refused without the flag."""
import pytest

from aiomoqt.tests._certs import CERT, KEY, requires_certs
from aiomoqt.tests._procs import (free_udp_port, objects_received, run, spawn,
                                  stop, wait_for)
from aiomoqt.utils import cli

HELD = "held up to"


def _url(scheme, port):
    return (f"moqt://127.0.0.1:{port}" if scheme == "quic"
            else f"https://127.0.0.1:{port}/")


@pytest.fixture
def relay(tmp_path):
    procs = []

    def start():
        port = free_udp_port()
        log = tmp_path / "relay.log"
        procs.append(spawn("moq_interop_relay", "--bind", "127.0.0.1",
                           "--port", port, "--dual", "--cert", CERT,
                           "--key", KEY, "--startup-hold", 0,
                           "--log-level", "info", "--log", "relay=debug",
                           log=log))
        wait_for(log, "Listening on", procs[-1])
        return port, log

    yield start
    for p in procs:
        stop(p)


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("scheme", ["quic", "wt"])
def test_held_subscribe_receives_from_a_late_publisher(relay, tmp_path,
                                                       scheme, draft):
    port, rlog = relay()
    url = _url(scheme, port)
    slog, plog = tmp_path / "sub.log", tmp_path / "pub.log"
    sub = spawn("sub_bench", url, "-k", "-T", "late", "-t", 2, "-i", 1,
                "--draft", draft, "--rendezvous-timeout", 10, log=slog)
    pub = None
    try:
        assert "startup hold" not in wait_for(rlog, HELD, sub)
        pub = spawn("pub_bench", url, "-k", "-T", "late", "-t", 30,
                    "-s", 512, "-r", 200, "--draft", draft, log=plog)
        rc = sub.wait(timeout=30)
    finally:
        stop(sub)
        if pub is not None:
            stop(pub)
    out = slog.read_text(errors="replace")
    assert "rendezvous:  10s" in out, out
    assert objects_received(out) > 0, out
    assert rc == 0, out


@requires_certs
@pytest.mark.parametrize("draft", [18, 22])
@pytest.mark.parametrize("scheme", ["quic", "wt"])
def test_without_the_flag_the_subscribe_is_refused(relay, scheme, draft):
    port, rlog = relay()
    rc, out = run("sub_bench", _url(scheme, port), "-k", "-T", "late",
                  "-t", 2, "--draft", draft, timeout=30)
    assert rc != 0, out
    assert "Request error" in out, out
    assert "No data received" in out, out
    assert HELD not in rlog.read_text(errors="replace")


def _parser():
    p = cli.make_parser("t")
    cli.add_identity(p)
    cli.add_session(p)
    cli.add_rendezvous(p)
    return p


def test_rendezvous_seconds_go_out_as_integer_ms():
    p = _parser()
    assert cli.rendezvous_ms(p.parse_args([])) is None
    assert cli.rendezvous_ms(
        p.parse_args(["--rendezvous-timeout", "2.5"])) == 2500
    assert cli.rendezvous_ms(
        p.parse_args(["--rendezvous-timeout", "0.0001"])) == 1


@pytest.mark.parametrize("value", ["0", "-1", "soon", "nan", "inf"])
def test_rendezvous_must_be_positive_seconds(value):
    with pytest.raises(SystemExit):
        _parser().parse_args(["--rendezvous-timeout", value])


@pytest.mark.parametrize("draft,ok", [("16", False), ("18", True),
                                      ("22,16", True)])
def test_rendezvous_refused_when_no_offered_draft_has_it(draft, ok):
    p = _parser()
    args = p.parse_args(["--draft", draft, "--rendezvous-timeout", "1"])
    if ok:
        cli.check_rendezvous(p, args)
    else:
        with pytest.raises(SystemExit):
            cli.check_rendezvous(p, args)


@pytest.mark.parametrize("argv", [
    ["moqt://h", "--rendezvous-timeout", "1"],
    ["moqt://h", "-T", "x", "--draft", "16", "--rendezvous-timeout", "1"],
])
def test_sub_bench_refuses_a_rendezvous_it_cannot_send(argv, monkeypatch):
    from aiomoqt.tools import sub_bench
    monkeypatch.setattr("sys.argv", ["sub_bench", *argv])
    with pytest.raises(SystemExit) as e:
        sub_bench.parse_args()
    assert e.value.code == 2
