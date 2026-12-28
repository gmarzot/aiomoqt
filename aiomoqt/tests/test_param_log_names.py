"""Logged messages name their parameters from the negotiated draft's table:
0x04 is MAX_CACHE_DURATION at d16 and RENDEZVOUS_TIMEOUT from d18."""
from types import SimpleNamespace

import pytest

from aiomoqt.context import profile_for
from aiomoqt.messages import ClientSetup, PublishNamespace, Subscribe
from aiomoqt.messages.base import without_query
from aiomoqt.messages.d18 import Setup
from aiomoqt.messages.d20 import Setup as D20Setup
from aiomoqt.messages.params import param_name
from aiomoqt.protocol import _MOQTSessionMixin
from aiomoqt.types import SetupParamType


def _msg():
    return PublishNamespace(request_id=1, namespace=(b"ns",),
                            parameters={0x02: 100, 0x04: 5000})


@pytest.mark.parametrize("draft", [16])
def test_pre_d18_names(draft):
    text = _msg().describe(profile_for(draft))
    assert "MAX_CACHE_DURATION=5000" in text
    assert "DELIVERY_TIMEOUT=100" in text
    assert "RENDEZVOUS_TIMEOUT" not in text


@pytest.mark.parametrize("draft", [18, 20, 22])
def test_d18_on_names(draft):
    text = _msg().describe(profile_for(draft))
    assert "RENDEZVOUS_TIMEOUT=5000" in text
    assert "OBJECT_DELIVERY_TIMEOUT=100" in text
    assert "MAX_CACHE_DURATION" not in text


def test_d20_filter_names():
    assert param_name(0x21, profile_for(18)) == "SUBSCRIPTION_FILTER"
    assert param_name(0x21, profile_for(20)) == "LOCATION_FILTER"
    assert param_name(0x23, profile_for(22)) == "FILL_PARAMETERS"
    assert param_name(0x23, profile_for(18)) == "0x23"


def test_str_keeps_draft_free_names():
    assert "MAX_CACHE_DURATION=5000" in str(_msg())


def test_session_renders_at_its_draft():
    fake = SimpleNamespace(_profile=profile_for(18))
    msg = Subscribe(request_id=0, track_namespace=(b"ns",), track_name=b"t",
                    parameters={0x04: 7})
    text = str(_MOQTSessionMixin._msgstr(fake, msg))
    assert "RENDEZVOUS_TIMEOUT=7" in text
    assert str(_MOQTSessionMixin._msgstr(fake, None)) == "None"


@pytest.mark.parametrize("path", ["/live?token=secret", b"/live?token=secret"])
@pytest.mark.parametrize("make", [
    lambda o: ClientSetup(parameters=o), lambda o: Setup(options=o),
    lambda o: D20Setup(options=o)], ids=["d16", "d18", "d20"])
def test_a_setup_line_leaves_out_the_path_query(make, path):
    options = {SetupParamType.PATH: path}
    msg = make(options)
    for line in (str(msg), repr(msg), msg.describe()):
        assert "secret" not in line and "token" not in line
        assert "/live" in line
    assert options == {SetupParamType.PATH: path}


def test_without_query():
    assert without_query("/a/b") == "/a/b" and without_query(b"/") == b"/"
    assert without_query("/a?b=c?d") == "/a?..."
