#!/usr/bin/env python3
"""Run the performance cases for several aiomoqt builds in turn, on this host.

    python tests/perf/run.py --build old=PYTHON --build new=PYTHON --meter PYTHON --out DIR

A build is the interpreter of an environment with one aiomoqt and aiopquic
installed. --meter is the environment of the fixed publisher and viewers. Every
round runs each case once per build, in shuffled order. Results are appended to
DIR/results.jsonl; the same command resumes a stopped run. report.py judges
them. The host must be idle: see docs/dev/ci-and-release.md.
"""
import argparse
import json
import os
import platform
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
LINUX = sys.platform.startswith("linux")
PORT = 24643
NETNS = "moqperf"
JOIN_PER_S = 5
SETTLE_S = 5
PER_PROCESS = 10        # viewers
# The process writes its pid before it becomes the command, so sudo and
# taskset in front of it do not matter.
_PIDFILE = ["sh", "-c", 'echo $$ > "$0"; exec "$@"']


def sh(cmd, check=True):
    return subprocess.run(cmd, shell=isinstance(cmd, str), check=check,
                          capture_output=True, text=True).stdout


def percentile(sorted_values, q):
    if not sorted_values:
        return None
    return sorted_values[min(int(len(sorted_values) * q),
                             len(sorted_values) - 1)]


class Process:
    """A child in its own session, its output in `log`."""

    def __init__(self, argv, log, cpus=None, prefix=(), env=None):
        self.pidfile = log.with_name(log.name + ".pid")
        self.pidfile.unlink(missing_ok=True)
        pin = ["taskset", "-c", cpus] if cpus and LINUX else []
        self.command = str(argv[2] if argv[1] == "-m" else argv[1])
        with open(log, "w") as out:
            self.child = subprocess.Popen(
                [*prefix, *_PIDFILE, str(self.pidfile), *pin, *map(str, argv)],
                stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True, env=env, cwd=log.parent)

    @property
    def pid(self):
        return int(self.pidfile.read_text())

    def check(self):
        """The pid is this command's, and it runs."""
        if self.command not in sh(["ps", "-ww", "-o", "args=", "-p",
                                   str(self.pid)], False):
            raise RuntimeError(f"{self.command} is not running")

    def usage(self):
        """(CPU seconds, peak or current MB) of the process."""
        if LINUX:
            stat = Path(f"/proc/{self.pid}/stat").read_text().rsplit(")", 1)[1]
            user, system = map(int, stat.split()[11:13])
            status = Path(f"/proc/{self.pid}/status").read_text()
            peak = int(re.search(r"VmHWM:\s+(\d+)", status)[1])
            return (user + system) / os.sysconf("SC_CLK_TCK"), peak / 1000
        cpu, rss = sh(["ps", "-o", "time=,rss=", "-p", str(self.pid)]).split()
        minutes, seconds = cpu.rsplit(":", 1)
        hours, _, minutes = minutes.rpartition(":")
        return (int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds),
                int(rss) / 1000)

    def stop(self):
        for sig, wait in ((signal.SIGTERM, 4), (signal.SIGKILL, 2)):
            if self.child.poll() is not None:
                return
            try:
                os.kill(self.pid, sig)
                self.child.wait(wait)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        if self.child.poll() is None:
            raise RuntimeError(f"pid {self.pid} did not stop")


class Links:
    """A network namespace for the relay: path 0 for the host's own viewers
    and publisher, one shaped path per entry of `links`. Linux with sudo."""

    def __init__(self, links):
        self.links = list(links.items())
        self.stop = threading.Event()
        self.threads = []

    def sudo(self, cmd, check=True):
        return sh(f"sudo -n {cmd}", check)

    def address(self, i):
        return f"10.86.{i}.1"

    def prefix(self):
        keep = [f"{k}={os.environ[k]}" for k in ("HOME", "USER")
                if k in os.environ]
        return ["sudo", "-n", "ip", "netns", "exec", NETNS,
                "sudo", "-n", "-u", f"#{os.getuid()}", "env", *keep]

    def shape(self, i, rate):
        self.sudo(f"tc -n {NETNS} qdisc replace dev mp{i}r root tbf "
                  f"rate {rate} burst 128kb latency 100ms")

    def __enter__(self):
        self.down()
        self.sudo(f"ip netns add {NETNS}")
        for i in range(len(self.links) + 1):
            self.sudo(f"ip link add mp{i}h type veth peer name mp{i}r netns {NETNS}")
            self.sudo(f"ip addr add 10.86.{i}.2/24 dev mp{i}h")
            self.sudo(f"ip link set mp{i}h mtu 1500 up")
            self.sudo(f"ip -n {NETNS} addr add {self.address(i)}/24 dev mp{i}r")
            self.sudo(f"ip -n {NETNS} link set mp{i}r mtu 1500 up")
            self.sudo(f"tc qdisc add dev mp{i}h root netem delay 49ms limit 100000")
            if i:
                self.shape(i, self.links[i - 1][1]["rate"])
        return self

    def dip_from(self, start):
        for i, (_, link) in enumerate(self.links, 1):
            if "dip" in link:
                t = threading.Thread(target=self._dips, args=(i, link, start))
                t.start()
                self.threads.append(t)

    def _dips(self, i, link, start):
        wait = max(start + 2 - time.time(), 0)
        while not self.stop.wait(wait):
            self.shape(i, link["dip"])
            self.stop.wait(3.5)
            self.shape(i, link["rate"])
            wait = 21.5

    def down(self):
        for i in range(len(self.links) + 1):
            self.sudo(f"ip link del mp{i}h", False)
        self.sudo(f"ip netns del {NETNS}", False)

    def __exit__(self, *_exc):
        self.stop.set()
        for t in self.threads:
            t.join()
        self.down()


def run_bench(case, cc, python, args, log):
    """loopback_bench of the build: its own summary."""
    cmd = [python, "-m", "aiomoqt.tools.loopback_bench",
           *shlex.split(case["args"]), "--draft", "18", "--cc-algo", cc,
           "-p", PORT, "-t", case["seconds"], "-i", "5"]
    bench = Process(cmd, log, args.cpus and ",".join(args.cpus.split()))
    try:
        bench.child.wait(case["seconds"] + 40)
    finally:
        bench.stop()
    text = log.read_text(errors="replace")
    found = {}
    for key, pattern in (("mbps", r"Throughput:\s+([\d.]+) Mbps"),
                         ("p50_ms", r"p50=([\d.]+)"),
                         ("p99_ms", r"p99=([\d.]+)"),
                         ("jitter_ms", r"Jitter:\s+([\d.]+) ms"),
                         ("lost_pct", r"Lost:\s+[\d,]+ \(([\d.]+)%\)")):
        m = re.findall(pattern, text)
        if not m:
            raise RuntimeError(f"no {key} in {log.name}")
        found[key] = float(m[-1])
    return {"": found}


def run_relay(case, cc, python, args, log):
    """The build's relay between --meter's publisher and viewers."""
    links = Links(case["links"]) if case.get("links") else None
    if links is None:
        return _run_relay(case, cc, python, args, log, None)
    with links:
        return _run_relay(case, cc, python, args, log, links)


def _run_relay(case, cc, python, args, log, links):
    cpus = args.cpus.split() if args.cpus else [None] * 3
    host = links.address if links else (lambda _i: "127.0.0.1")
    group, seconds = case["group"], case["seconds"]
    tracks = case.get("tracks", "v")
    # (name, path, count); the shaped viewers join first.
    sets = [(name, i, 1) for i, (name, _) in
            enumerate(links.links if links else (), 1)]
    sets.append(("", 0, case["viewers"]))
    total = sum(count for *_, count in sets)
    processes, peak = [], 0
    try:
        relay = Process(
            [python, "-m", "aiomoqt.tools.moq_interop_relay", "--port", PORT,
             "--cert", args.cert, "--key", args.key, "--dual",
             "--cc-algo", cc], log, cpus[1], links.prefix() if links else ())
        processes.append(relay)
        time.sleep(3)
        relay.check()
        join = time.time() + 5
        start = join + total / JOIN_PER_S + SETTLE_S
        end = start + seconds
        processes.append(Process(
            [args.meter, "-m", "aiomoqt.tools.pub_bench",
             f"moqt://{host(0)}:{PORT}/", "-k", "-N", "perf", "-T", "v",
             "--draft", "18", "--cc-algo", cc, "-t", int(end - time.time() + 4),
             *shlex.split(case["publisher"])],
            log.with_suffix(".publisher"), cpus[0]))
        viewers, first = [], 0
        for name, path, count in sets:
            url = f"{case.get('scheme', 'moqt')}://{host(path)}:{PORT}/"
            for n in range(first, first + count, PER_PROCESS):
                out = log.with_suffix(f".viewers{n}")
                viewers.append((name, out, Process(
                    [args.meter, HERE / "viewer.py", url, n,
                     min(PER_PROCESS, first + count - n), join, JOIN_PER_S,
                     start, end, tracks, group,
                     case.get("viewer_timeout_ms", 5000),
                     int(case.get("resubscribe", False))], out, cpus[2])))
            first += count
        processes += [p for *_, p in viewers]
        if links:
            links.dip_from(start)
        time.sleep(max(start - time.time(), 0))
        processes[1].check()
        cpu0, t0 = relay.usage()[0], time.time()
        while time.time() < end:
            peak = max(peak, relay.usage()[1])
            time.sleep(min(1, max(end - time.time(), 0.01)))
        cpu1, t1 = relay.usage()[0], time.time()
        for *_, p in viewers:
            p.child.wait(30)
    finally:
        for p in reversed(processes):
            p.stop()
    results = {}
    for name, out, _ in viewers:
        for line in out.read_text().splitlines():
            if line.startswith("{"):
                results.setdefault(name, []).append(json.loads(line))
    got = sum(len(v) for v in results.values())
    errors = [v["error"] for vs in results.values() for v in vs if v["error"]]
    if got != total or errors:
        raise RuntimeError(f"{got} of {total} viewers, errors {errors[:3]}")
    found = {name: _summary(vs, seconds) for name, vs in results.items()}
    objects = sum(v["objects"] for vs in results.values() for v in vs)
    if not objects:
        raise RuntimeError("no objects delivered")
    found[""]["cpu_us"] = (cpu1 - cpu0) * 1e6 / (objects * seconds / (t1 - t0))
    found[""]["peak_mb"] = peak
    return found


def _summary(viewers, seconds):
    """One viewer set's figures. Lost is judged against the span the whole
    set saw, so a viewer cut off early counts what it missed."""
    lat = sorted(x for v in viewers for x in v["lat"])
    spans = [v for v in viewers if v["first"] is not None]
    if not spans:
        raise RuntimeError("a viewer set got no objects")
    due = (max(v["last"] for v in spans) - min(v["first"] for v in spans) + 1)
    ttfb = sorted(v["ttfb_ms"] for v in spans)
    jitter = [v["jitter_ms"] for v in spans if "jitter_ms" in v]
    return dict(
        p50_ms=percentile(lat, 0.5), p99_ms=percentile(lat, 0.99),
        jitter_ms=sum(jitter) / len(jitter) if jitter else None,
        ttfb_ms=percentile(ttfb, 0.5),
        lost_pct=100 * (1 - sum(v["objects"] for v in viewers)
                        / (due * len(viewers))),
        mbps=sum(v["bytes"] for v in viewers) * 8e-6 / seconds / len(viewers),
        on_time_mbps=sum(v["on_time"] for v in viewers) * 8e-6 / seconds
        / len(viewers))


def interpreter(path):
    """Absolute, but not through the symlink that makes it an environment."""
    return os.path.abspath(path) if os.sep in path else shutil.which(path)


def versions(python):
    code = ("import importlib.metadata as m, platform; "
            "print(m.version('aiomoqt'), m.version('aiopquic'), "
            "platform.python_version())")
    # -I: the checkout run.py sits in must not shadow the build's install.
    return sh([python, "-I", "-c", code]).split()


def wait_for_host(gate, seconds):
    """Block until `gate SECONDS` exits 0."""
    while gate and subprocess.run([*shlex.split(gate), str(seconds)],
                                  stdout=subprocess.DEVNULL).returncode:
        time.sleep(20)


def parse_args():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", action="append", required=True, metavar="NAME=PYTHON")
    ap.add_argument("--meter", required=True, metavar="PYTHON",
                    help="environment of the fixed publisher and viewers")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--rounds", type=int, default=8)
    ap.add_argument("--cases", type=Path, default=HERE / "cases.toml")
    ap.add_argument("--only", action="append", default=[], metavar="CASE",
                    help="run only cases whose name starts with this")
    ap.add_argument("--seconds", type=int, default=20,
                    help="measured time of a case that sets none")
    ap.add_argument("--cpus", metavar="'PUB RELAY VIEWERS'",
                    help="taskset CPU lists, e.g. '1,6 2,3 4,5' (Linux)")
    ap.add_argument("--gate", metavar="COMMAND",
                    help="run with the seconds a case needs before each one; "
                         "the case waits until it exits 0")
    ap.add_argument("--cert", default="certs/cert.pem", type=os.path.abspath)
    ap.add_argument("--key", default="certs/key.pem", type=os.path.abspath)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    args.builds = {name: interpreter(path) for name, path in
                   (b.split("=", 1) for b in args.build)}
    args.meter = interpreter(args.meter)
    if len(args.builds) < 2:
        ap.error("--build: at least two")
    return args


def plan(args, cases):
    """(round, case, cc, build) in shuffled order: cases within a round, and
    the builds of a case next to each other."""
    rng = random.Random(args.seed)
    for r in range(1, args.rounds + 1):
        blocks = [(name, cc) for name, case in cases.items() for cc in case["cc"]]
        rng.shuffle(blocks)
        for name, cc in blocks:
            builds = list(args.builds)
            rng.shuffle(builds)
            for build in builds:
                yield r, name, cc, build


def main():
    args = parse_args()
    # Stopped from outside: the running case's finally stops its processes.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
    args.out = args.out.resolve()
    logs = args.out / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    cases = {name: {"seconds": args.seconds, **case} for name, case
             in tomllib.loads(args.cases.read_text())["case"].items()
             if (LINUX or not case.get("linux"))
             and (not args.only or name.startswith(tuple(args.only)))}
    info = dict(builds={n: versions(p) for n, p in args.builds.items()},
                meter=versions(args.meter), machine=platform.machine(),
                system=platform.system(), cases=sorted(cases))
    (args.out / "run.json").write_text(json.dumps(info, indent=1))
    path = args.out / "results.jsonl"
    done = {(r["round"], r["case"], r["cc"], r["build"])
            for r in map(json.loads, path.read_text().splitlines())
            if "error" not in r} if path.exists() else set()
    failed = 0
    for r, name, cc, build in plan(args, cases):
        if (r, name, cc, build) in done:
            continue
        case = cases[name]
        wait_for_host(args.gate, case["seconds"]
                      + case.get("viewers", 0) // JOIN_PER_S + 45)
        row = dict(round=r, case=name, cc=cc, build=build,
                   at=round(time.time()), load=os.getloadavg()[0])
        log = logs / f"{r}-{name}-{cc}-{build}.log"
        try:
            run = run_bench if case["kind"] == "bench" else run_relay
            row["figures"] = run(case, cc, args.builds[build], args, log)
        except Exception as e:
            failed += 1
            row["error"] = f"{type(e).__name__}: {e}"
        with open(path, "a") as f:
            f.write(json.dumps(row) + "\n")
        print(r, name, cc, build, row.get("error") or row["figures"], flush=True)
        time.sleep(1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
