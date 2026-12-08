"""cli.run: Ctrl-C reaches the main task through the event loop."""
import ast
import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from aiomoqt.tests._procs import ENV, REPO
from aiomoqt.tests.test_cli_grid import EXAMPLES, TOOLS
from aiomoqt.utils import cli

posix_only = pytest.mark.skipif(not hasattr(signal, "pthread_kill"),
                                reason="needs POSIX signals")

# Tools whose coroutine installs its own SIGINT handler.
OWN_SIGINT = {"moq_interop_relay", "abr_ingest", "load_sim"}


@pytest.fixture(autouse=True)
def default_sigint():
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    term = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, term)


@pytest.fixture
def sigterm_as_sigint():
    """SIGTERM mapped as pub_media maps it, so a miss raises, not kills."""
    signal.signal(signal.SIGTERM, signal.default_int_handler)


@posix_only
def test_sigint_runs_between_callbacks():
    async def main():
        signal.raise_signal(signal.SIGINT)
        pending = asyncio.current_task().cancelling()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return pending
    # asyncio.run would have cancelled inside raise_signal().
    assert cli.run(main()) == 0


@posix_only
def test_sigint_raises_after_cleanup():
    cleaned = []

    async def main():
        asyncio.get_running_loop().call_later(
            0.05, signal.raise_signal, signal.SIGINT)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.append(True)
    with pytest.raises(KeyboardInterrupt):
        cli.run(main())
    assert cleaned == [True]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@posix_only
def test_swallowed_cancel_returns():
    async def main():
        asyncio.get_running_loop().call_later(
            0.05, signal.raise_signal, signal.SIGINT)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return 7
    assert cli.run(main()) == 7


@posix_only
def test_second_sigint_interrupts_a_wedged_loop():
    async def main():
        asyncio.get_running_loop().call_later(
            0.05, signal.raise_signal, signal.SIGINT)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            threading.Timer(0.05, os.kill,
                            (os.getpid(), signal.SIGINT)).start()
            time.sleep(10)
    t0 = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        cli.run(main())
    assert time.monotonic() - t0 < 5


def test_non_default_handler_is_left_alone():
    def mine(*_):
        pass
    signal.signal(signal.SIGINT, mine)

    async def main():
        return signal.getsignal(signal.SIGINT)
    assert cli.run(main()) is mine
    assert signal.getsignal(signal.SIGINT) is mine


def test_off_main_thread_is_asyncio_run():
    out = []

    async def main():
        return 3
    t = threading.Thread(target=lambda: out.append(cli.run(main())))
    t.start()
    t.join()
    assert out == [3]


@posix_only
def test_sigterm_runs_between_callbacks(sigterm_as_sigint):
    async def main():
        signal.raise_signal(signal.SIGTERM)
        pending = asyncio.current_task().cancelling()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return pending
    assert cli.run(main(), sigterm=True) == 0


@posix_only
def test_sigterm_raises_after_cleanup(sigterm_as_sigint):
    cleaned = []

    async def main():
        asyncio.get_running_loop().call_later(
            0.05, signal.raise_signal, signal.SIGTERM)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.append(True)
    with pytest.raises(KeyboardInterrupt):
        cli.run(main(), sigterm=True)
    assert cleaned == [True]
    assert signal.getsignal(signal.SIGTERM) is signal.default_int_handler
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@posix_only
@pytest.mark.parametrize("prev", [signal.SIG_DFL, signal.default_int_handler],
                         ids=["SIG_DFL", "default_int_handler"])
def test_sigterm_handler_restored(prev):
    signal.signal(signal.SIGTERM, prev)

    async def main():
        return signal.getsignal(signal.SIGTERM)
    assert cli.run(main(), sigterm=True) not in (prev, None)
    assert signal.getsignal(signal.SIGTERM) is prev


@posix_only
def test_second_sigterm_interrupts_a_wedged_loop(sigterm_as_sigint):
    async def main():
        asyncio.get_running_loop().call_later(
            0.05, signal.raise_signal, signal.SIGTERM)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            threading.Timer(0.05, os.kill,
                            (os.getpid(), signal.SIGTERM)).start()
            time.sleep(10)
    t0 = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        cli.run(main(), sigterm=True)
    assert time.monotonic() - t0 < 5


@posix_only
@pytest.mark.parametrize("sigterm", [False, True], ids=["off", "own handler"])
def test_sigterm_left_alone(sigterm):
    def mine(*_):
        pass
    signal.signal(signal.SIGTERM, mine if sigterm else signal.SIG_DFL)
    prev = signal.getsignal(signal.SIGTERM)

    async def main():
        return (signal.getsignal(signal.SIGTERM),
                signal.getsignal(signal.SIGINT))
    term, sigint = cli.run(main(), sigterm=sigterm)
    assert term is prev
    assert sigint is not signal.default_int_handler
    assert signal.getsignal(signal.SIGTERM) is prev


@posix_only
@pytest.mark.parametrize("run, broken", [(asyncio.run, 1), (cli.run, 0)],
                         ids=["asyncio", "cli"])
def test_sigint_inside_event_set(run, broken):
    """SIGINT between Event.set()'s done() check and its set_result()."""
    errors, sent = [], []

    class Waiter(asyncio.Future):
        def done(self):
            was = super().done()
            if not sent:
                sent.append(True)
                signal.raise_signal(signal.SIGINT)
            return was

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda _, ctx: errors.append(type(ctx.get("exception"))))
        ev = asyncio.Event()
        loop.create_future = lambda: Waiter(loop=loop)
        loop.call_soon(ev.set)
        await ev.wait()
        del loop.create_future
        await asyncio.Event().wait()
    with pytest.raises(KeyboardInterrupt):
        run(main())
    assert sent
    assert errors == [asyncio.InvalidStateError] * broken


# Callbacks keep setting an Event the main task waits on, while a helper
# process sends SIGINT at random moments.
_STRESS = r'''
import asyncio, json, os, signal, subprocess, sys
from aiomoqt.utils import cli
helper = subprocess.Popen([sys.executable, "-c", """
import os, random, signal, sys, time
while os.read(0, 1):
    time.sleep(random.uniform(0, 0.003))
    os.kill(int(sys.argv[1]), signal.SIGINT)
    os.write(1, b"k")
""", str(os.getpid())], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    bufsize=0)
errors = []

async def main():
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _, ctx: errors.append(repr(ctx)))
    ev = asyncio.Event()

    def setter():
        ev.set()
        loop.call_soon(setter)
    loop.call_soon(setter)
    helper.stdin.write(b"x")
    while True:
        ev.clear()
        await ev.wait()

ends = {}
for _ in range(600):
    try:
        cli.run(main())
        end = "returned"
    except KeyboardInterrupt:
        end = "KeyboardInterrupt"
    helper.stdout.read(1)
    ends[end] = ends.get(end, 0) + 1
helper.stdin.close()
helper.wait()
print(json.dumps({"errors": errors, "ends": ends}))
'''


@posix_only
def test_sigint_stress():
    p = subprocess.run([sys.executable, "-c", _STRESS], capture_output=True,
                       text=True, timeout=120, cwd=REPO, env=ENV)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == {
        "errors": [], "ends": {"KeyboardInterrupt": 600}}


def _calls_asyncio_run(path):
    tree = ast.parse(path.read_text())
    return [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "run" and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "asyncio"]


@pytest.mark.parametrize("tool", TOOLS + EXAMPLES)
def test_entry_points_use_cli_run(tool):
    sub = "examples" if tool in EXAMPLES else "tools"
    path = (Path(REPO, *tool.split(".")).with_suffix(".py") if "." in tool
            else Path(REPO, "aiomoqt", sub, f"{tool}.py"))
    lines = _calls_asyncio_run(path)
    if tool in OWN_SIGINT:
        src = path.read_text()
        assert ("add_signal_handler" in src
                or "signal.signal(signal.SIGINT" in src), tool
    else:
        assert not lines, f"{tool}: asyncio.run at line(s) {lines}; use cli.run"
