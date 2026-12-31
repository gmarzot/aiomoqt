"""aiomoqt-relay --config: flags from a TOML file keyed by long flag name;
the command line overrides it; an unknown key is ignored with a WARNING."""
import pathlib
import re

import pytest

from aiomoqt.tools import moq_interop_relay as relay

_DEPLOY_TOML = (pathlib.Path(__file__).resolve().parents[2]
                / "deploy" / "aiomoqt-relay" / "relay.toml")


def _config(tmp_path, text):
    path = tmp_path / "relay.toml"
    path.write_text(text)
    return str(path)


def _refused(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        relay.parse_args(list(argv))
    assert e.value.code == 2
    return capsys.readouterr().err


def test_the_file_sets_flags(tmp_path):
    path = _config(tmp_path, """
cache-bytes = 1048576
catalog-probe = true
cc-algo = "bbr"
cc-options = "Q0.02"
batching = true
watchdog = 30
draft = "22,18"
upstream = ["moqt://origin.example:4433/", "https://origin.example/moq"]
log = ["relay=debug"]
stream-scheduling = "round_robin"
""")
    args = relay.parse_args(["--config", path])
    assert args.cache_bytes == 1048576
    assert args.catalog_probe is True
    assert args.cc_algo == "bbr"
    assert args.cc_options == "Q0.02"
    assert args.batching is True
    assert args.watchdog == 30.0 and isinstance(args.watchdog, float)
    assert args.draft == [22, 18]
    assert args.upstream == ["moqt://origin.example:4433/",
                             "https://origin.example/moq"]
    assert args.log == ["relay=debug"]
    assert args.stream_scheduling == "round_robin"
    # Untouched flags keep their defaults.
    assert args.port == 4443 and args.quic is False


def test_the_command_line_overrides_the_file(tmp_path):
    path = _config(tmp_path, """
cache-bytes = 1048576
cc-algo = "bbr"
upstream = ["moqt://a.example:4433/"]
""")
    args = relay.parse_args(["--cache-bytes", "2048", "--config", path,
                             "--upstream", "moqt://b.example:4433/"])
    assert args.cache_bytes == 2048
    assert args.upstream == ["moqt://b.example:4433/"]
    assert args.cc_algo == "bbr"


def test_an_unknown_key_is_ignored_with_a_warning(tmp_path, caplog):
    path = _config(tmp_path, "cache-byte = 1048576\ncatalog-probe = true\n")
    args = relay.parse_args(["--config", path])
    assert args.config_ignored == ["cache-byte"]
    assert args.cache_bytes == relay.CACHE_BUDGET_BYTES
    assert args.catalog_probe is True
    with caplog.at_level("WARNING", logger=relay.logger.name):
        relay._log_config_ignored(args)
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [f"RELAY: --config {path}: unknown key 'cache-byte' "
                     f"ignored"], lines


def test_a_retired_key_names_its_replacement(tmp_path, caplog):
    path = _config(tmp_path, "lag-limit = 2.0\n")
    args = relay.parse_args(["--config", path])
    assert args.config_ignored == ["lag-limit"]
    assert args.max_queue_age == relay.MAX_QUEUE_AGE_MS
    with caplog.at_level("WARNING", logger=relay.logger.name):
        relay._log_config_ignored(args)
    assert [r.getMessage() for r in caplog.records] == [
        f"RELAY: --config {path}: unknown key 'lag-limit' ignored (now "
        f"max-queue-age, in ms)"]


def test_a_retired_key_beside_its_replacement_leaves_it_set(tmp_path):
    path = _config(tmp_path, "lag-limit = 2.0\nmax-queue-age = 3000\n")
    args = relay.parse_args(["--config", path])
    assert args.config_ignored == ["lag-limit"]
    assert args.max_queue_age == 3000


def test_no_config_ignores_nothing():
    assert relay.parse_args([]).config_ignored == []


@pytest.mark.parametrize("text,key", [
    ('cache-bytes = "big"\n', "cache-bytes"),
    ("cache-bytes = 1.5\n", "cache-bytes"),
    ('catalog-probe = "yes"\n', "catalog-probe"),
    ("cc-algo = 3\n", "cc-algo"),
    ('upstream = "moqt://a.example:4433/"\n', "upstream"),
    ('stream-scheduling = "lifo"\n', "stream-scheduling"),
    ("watchdog = true\n", "watchdog"),
    ("max-queue-age = 1.5\n", "max-queue-age"),
])
def test_a_wrong_type_is_an_error(tmp_path, capsys, text, key):
    err = _refused(capsys, "--config", _config(tmp_path, text))
    assert f": {key}: " in err, err


@pytest.mark.parametrize("text,key", [("config = 'x.toml'\n", "config"),
                                      ("help = true\n", "help")])
def test_config_and_help_are_not_keys(tmp_path, text, key):
    args = relay.parse_args(["--config", _config(tmp_path, text)])
    assert args.config_ignored == [key]


def test_a_missing_or_malformed_file_is_an_error(tmp_path, capsys):
    assert "--config" in _refused(capsys, "--config",
                                  str(tmp_path / "missing.toml"))
    assert "--config" in _refused(capsys, "--config",
                                  _config(tmp_path, "cache-bytes = \n"))


@pytest.mark.skipif(not _DEPLOY_TOML.exists(), reason="no deploy tree")
def test_the_deploy_config_loads():
    args = relay.parse_args(["--config", str(_DEPLOY_TOML)])
    assert args.config_ignored == [], (
        f"relay.toml keys that name no flag: {args.config_ignored}")
    assert args.draft == [22, 20, 18, 16]
    assert args.watchdog == 30.0
    assert args.status_dir == "/status" and args.log_dir == "/logs"
    assert args.control == "/status/control.sock"
    assert args.catalog_probe is True
    assert args.cache_bytes == 2147483648
    assert args.cc_algo == "bbr"
    assert args.workers == 3 and args.stall_trace == 100 and args.idle_timeout == 60
    assert args.gc_freeze == 10
    assert args.fabric_local == [(b"moq-test",)]


def test_max_queue_age_is_whole_milliseconds(tmp_path, capsys):
    assert relay.parse_args([]).max_queue_age == relay.MAX_QUEUE_AGE_MS == 5000
    assert relay.parse_args(["--max-queue-age", "2500"]).max_queue_age == 2500
    path = _config(tmp_path, "max-queue-age = 0\n")
    assert relay.parse_args(["--config", path]).max_queue_age == 0
    assert "invalid int value" in _refused(capsys, "--max-queue-age", "1.5")
    assert "unrecognized" in _refused(capsys, "--lag-limit", "5")


def test_fabric_local_takes_namespaces(tmp_path, capsys):
    path = _config(tmp_path, 'fabric-local = ["moq-test", "a/b"]\n')
    assert relay.parse_args(["--config", path]).fabric_local == [
        (b"moq-test",), (b"a", b"b")]
    assert "non-empty fields" in _refused(capsys, "--fabric-local", "a//b")


@pytest.mark.skipif(not _DEPLOY_TOML.exists(), reason="no deploy tree")
def test_the_deploy_config_holds_no_addresses_or_hosts():
    text = _DEPLOY_TOML.read_text()
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)
    assert not re.search(r"[0-9a-fA-F]{1,4}(:[0-9a-fA-F]{0,4}){2,}", text)
    assert not re.search(r"[A-Za-z0-9-]+\.(net|com|org|io|dev)\b", text)
