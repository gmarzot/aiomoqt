"""An OTLP/HTTP collector on loopback for tests: keeps what it is sent and
answers from a script."""
import gzip
import json
import ssl
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPORT_SCOPE = "moq.analytics"


def plain(attributes):
    """OTLP attributes as a dict; intValue strings as ints."""
    out = {}
    for a in attributes:
        (kind, value), = a["value"].items()
        out[a["key"]] = int(value) if kind == "intValue" else value
    return out


# Text that makes a careless pattern take quadratic time, by length.
HOSTILE = {
    "colons": lambda n: ":" * n + " ",
    "groups": lambda n: "a:" * (n // 2) + "!",
    "bracket": lambda n: "[" + ":" * n,
    "brackets": lambda n: "[::" * (n // 3),
    "digits": lambda n: "1." * (n // 2),
    "addresses": lambda n: ":: " * (n // 3),
    "jwt-starts": lambda n: "eyJ-" * (n // 4),
    "jwt-parts": lambda n: "a.eyJ" * (n // 5),
    "names": lambda n: "token" * (n // 5),
    "open-quote": lambda n: "token='" + "\\a" * (n // 2),
    "quotes": lambda n: "token=\"x'" * (n // 9),
    "schemes": lambda n: "authorization: bearer " * (n // 22),
    "users": lambda n: "://a" * (n // 4),
}


def best_of_three(fn, *args):
    """The shortest of three runs of fn(*args), in seconds."""
    took = []
    for _ in range(3):
        t0 = time.perf_counter()
        fn(*args)
        took.append(time.perf_counter() - t0)
    return min(took)


class Collector:
    """`script` holds replies for the next requests, each (status, headers,
    body), "hang", or "leave": 200, then it closes the connection unasked.
    After that every request gets 200. `tls` is (certificate, key) for
    https; `client_ca` makes it require a client certificate it signed."""

    def __init__(self, port=0, tls=None, client_ca=None):
        self.script = deque()
        self.requests = []
        self.connections = 0
        self.stopping = threading.Event()
        collector = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                collector.connections += 1

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                collector.requests.append(
                    (self.path, dict(self.headers), json.loads(data)))
                reply = (collector.script.popleft() if collector.script
                         else (200, {}, b"{}"))
                if reply == "hang":
                    collector.stopping.wait()
                    self.close_connection = True
                    return
                self.close_connection = reply == "leave"
                status, headers, body = (
                    (200, {}, b"{}") if reply == "leave" else reply)
                self.send_response(status)
                for k, v in {"Content-Length": len(body), **headers}.items():
                    self.send_header(k, str(v))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            if client_ca:
                context.verify_mode = ssl.CERT_REQUIRED
                context.load_verify_locations(client_ca)
            self.server.socket = context.wrap_socket(self.server.socket,
                                                     server_side=True)
            self.url = f"https://localhost:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,),
                         daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()

    def resource(self):
        return plain(self.requests[0][2]["resourceLogs"][0]["resource"][
            "attributes"])

    def records(self):
        """Every record sent, in order, its attributes as a dict."""
        out = []
        for _path, _headers, body in list(self.requests):
            for scope in body["resourceLogs"][0]["scopeLogs"]:
                for r in scope["logRecords"]:
                    out.append({**r, "scope": scope["scope"]["name"],
                                "attributes": plain(r["attributes"])})
        return out

    def events(self, name=None):
        """(event name, attributes) of the events, or those of `name`;
        Metric Reports aside."""
        return [(r["eventName"], r["attributes"]) for r in self.records()
                if "eventName" in r and r["scope"] != REPORT_SCOPE
                and name in (None, r["eventName"])]

    def lines(self):
        return [r for r in self.records() if "eventName" not in r]

    def reports(self):
        """(attributes, report) of each Metric Report record, in order."""
        return [(r["attributes"], json.loads(r["body"]["stringValue"]))
                for r in self.records() if r["scope"] == REPORT_SCOPE]

    def wait(self, ready, timeout=10.0):
        """Wait until ready(self)."""
        deadline = time.monotonic() + timeout
        while not ready(self):
            assert time.monotonic() < deadline, (
                f"not sent in {timeout} s: {self.records()}")
            time.sleep(0.02)
