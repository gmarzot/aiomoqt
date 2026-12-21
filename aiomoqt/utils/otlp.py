"""OpenTelemetry log records over OTLP/HTTP JSON, sent from a thread.

LogExporter.put() only appends to a bounded queue: the caller never waits for
the collector, whether it is down, slow or refusing. Records that do not fit,
or that the collector will not take, are dropped and counted in a LOG_DROPPED
record and in the log.

settings() reads the standard OTEL_EXPORTER_OTLP_* environment variables.
"""
import gzip
import http.client
import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from collections import deque
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

from .logger import TRACE

DEFAULT_ENDPOINT = "http://localhost:4318"
LOGS_PATH = "/v1/logs"

# One POST carries up to this many records, sent once the first has waited
# FLUSH_S, and up to BATCH_BYTES of their Record.size(), or one record: a
# quoted body takes up to twice its length.
BATCH_RECORDS = 256
BATCH_BYTES = 1 << 20
FLUSH_S = 1.0
# Records waiting for the collector; past either the oldest are dropped.
QUEUE_RECORDS = 16384
QUEUE_BYTES = 32 << 20
# Longest text of a log record, and of its exception, in UTF-8 bytes; what
# ends a text that is cut.
MAX_TEXT = 2 << 10
CUT = " [cut]"
# Wait before a batch is sent again, doubling, and how long one is retried.
RETRY_MIN_S = 1.0
RETRY_MAX_S = 30.0
RETRY_TOTAL_S = 300.0
# The same while close() waits.
CLOSE_RETRY_S = 0.1
# Shortest time between two warnings about lost records.
WARN_EVERY_S = 60.0
# Records encoded before other threads get a turn at the interpreter.
ENCODE_SLICE = 8

_RETRYABLE = frozenset((429, 502, 503, 504))
_RESPONSE_MAX = 64 << 10

# logging level -> OTLP severity, highest first.
_SEVERITIES = ((logging.CRITICAL, 21, "FATAL"), (logging.ERROR, 17, "ERROR"),
               (logging.WARNING, 13, "WARN"), (logging.INFO, 9, "INFO"),
               (logging.DEBUG, 5, "DEBUG"), (TRACE, 1, "TRACE"))


def severity(level: int) -> Tuple[int, str]:
    """The OTLP severity number and text of a logging level."""
    for floor, number, text in _SEVERITIES:
        if level >= floor:
            return number, text
    return 1, "TRACE"


# -- settings -----------------------------------------------------------

class Settings(NamedTuple):
    url: str
    headers: Dict[str, str]
    timeout: float
    gzip: bool
    ca_file: Optional[str]
    # Files of the certificate presented to an https collector, and its key.
    client_cert: Optional[str] = None
    client_key: Optional[str] = None


def _pairs(text: str, name: str) -> Dict[str, str]:
    """`k=v,k=v` with percent-encoded values."""
    out = {}
    for entry in filter(None, (e.strip() for e in text.split(","))):
        key, found, value = entry.partition("=")
        if not found or not key.strip():
            # The entry can hold a credential: it is not shown.
            raise ValueError(f"{name}: expected key=value entries")
        out[key.strip()] = urllib.parse.unquote(value.strip())
    return out


def _encrypted() -> bytes:
    """Password callback: without one OpenSSL prompts on the terminal."""
    raise ValueError("the key is encrypted")


def _check_client_files(cert: Tuple[str, str], key: Tuple[str, str]) -> None:
    """Raise ValueError unless both (variable, file) are set and load."""
    import ssl
    if not (cert[1] and key[1]):
        given, missing = (cert, key) if cert[1] else (key, cert)
        raise ValueError(f"{given[0]} needs {missing[0]}")
    try:
        for _, path in (cert, key):
            # Names the file that is missing or unreadable.
            open(path, "rb").close()
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(
            cert[1], key[1], password=_encrypted)
    except (OSError, ValueError) as e:
        raise ValueError(f"{cert[0]}, {key[0]}: cannot load: {e}") from None


def settings(endpoint: str = "",
             env: Mapping[str, str] = os.environ) -> Settings:
    """Export settings: `endpoint`, the collector's base URL, else the
    environment's, else localhost; the rest from OTEL_EXPORTER_OTLP_LOGS_*
    and OTEL_EXPORTER_OTLP_*. Raises ValueError on a bad value."""
    def var(name: str) -> Tuple[str, str]:
        for full in (f"OTEL_EXPORTER_OTLP_LOGS_{name}",
                     f"OTEL_EXPORTER_OTLP_{name}"):
            if env.get(full, "").strip():
                return full, env[full].strip()
        return f"OTEL_EXPORTER_OTLP_{name}", ""

    logs_url = env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "").strip()
    if endpoint or not logs_url:
        url = (endpoint or env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
               or DEFAULT_ENDPOINT).rstrip("/")
        if not url.endswith(LOGS_PATH):
            url += LOGS_PATH
    else:
        url = logs_url
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.query):
        raise ValueError("endpoint: expected http(s)://host[:port][/path], "
                         "credentials in OTEL_EXPORTER_OTLP_HEADERS")
    parts.port  # raises ValueError when out of range
    name, protocol = var("PROTOCOL")
    if protocol == "grpc":
        raise ValueError(f"{name}=grpc: only OTLP over HTTP is supported")
    name, text = var("TIMEOUT")
    timeout = 10.0
    if text:
        if not text.isdigit() or not int(text):
            raise ValueError(f"{name}={text}: expected milliseconds")
        timeout = int(text) / 1000
    name, compression = var("COMPRESSION")
    if compression not in ("", "none", "gzip"):
        raise ValueError(f"{name}={compression}: expected gzip or none")
    cert, key = var("CLIENT_CERTIFICATE"), var("CLIENT_KEY")
    files: Tuple[Optional[str], Optional[str]] = (None, None)
    if parts.scheme == "https" and (cert[1] or key[1]):
        _check_client_files(cert, key)
        files = (cert[1], key[1])
    name, text = var("HEADERS")
    return Settings(url, _pairs(text, name), timeout, compression != "none",
                    var("CERTIFICATE")[1] or None, *files)


def resource_attributes(defaults: Mapping[str, Any],
                        env: Mapping[str, str] = os.environ) -> Dict[str, Any]:
    """`defaults` under OTEL_RESOURCE_ATTRIBUTES and OTEL_SERVICE_NAME."""
    out = {**defaults, **_pairs(env.get("OTEL_RESOURCE_ATTRIBUTES", ""),
                                "OTEL_RESOURCE_ATTRIBUTES")}
    if env.get("OTEL_SERVICE_NAME"):
        out["service.name"] = env["OTEL_SERVICE_NAME"]
    return out


# -- text ---------------------------------------------------------------

# These patterns run over text a peer chose: each has to take time linear in
# its length. The quoted value may lack its end quote, as cut text does.
_QUOTED = r"""b?(?:'(?:[^'\\]|\\[\s\S])*(?:'|\Z)|"(?:[^"\\]|\\[\s\S])*(?:"|\Z))"""
_NAMED = r"(?i)((?:token|secret|password|authorization)"


def _jwt(m: "re.Match[str]") -> str:
    head, found, rest = m[0].partition("eyJ")
    return f"{head}[removed]" if found and "." in rest else m[0]


_SECRETS: Tuple[Tuple["re.Pattern[str]", Any], ...] = (
    # The query of a URL or path.
    (re.compile(r"""(?<=[\w/])\?[^\s'"<>)\]]+"""), "?[removed]"),
    # Words joined by dots, which a JWT is.
    (re.compile(r"(?<![\w-])[\w-]++(?:\.[\w-]++)++"), _jwt),
    (re.compile(r"(?i)\b(bearer )[\w.~+/=-]+"), r"\1[removed]"),
    # A scheme and its credentials.
    (re.compile(r"(?i)\b(authorization: )(?!bearer )(?:\w+ )?\S+"),
     r"\1[removed]"),
    (re.compile(rf"""{_NAMED}\w{{0,16}}['"]?(?:=|: ?)){_QUOTED}"""),
     r"\1[removed]"),
    (re.compile(rf"""{_NAMED}(?:=|: ?(?=[\w.~+/=%-]{{16}})))"""
                r"""(?!AuthToken|None|\[removed)[^\s'",;&)\]}]+"""), r"\1[removed]"),
    (re.compile(r"(?<=://)[^\s/@]+@"), "[removed]@"),
)
# Found in any text _SECRETS changes.
_SUSPECT = re.compile(
    r"[?@]|eyJ|(?i:bearer|authorization|token|secret|password)")

_IPV6 = re.compile(
    r"\[(?P<host>[0-9A-Fa-f:.]{2,45})(?:%[\w.-]{1,16})?\](?::\d{1,5}\b)?"
    r"|(?<![0-9A-Fa-f:.])(?=[0-9A-Fa-f.]{0,15}:)(?P<bare>[0-9A-Fa-f:.]{2,45})"
    r"(?:%[\w.-]{1,16}|(?!\w))(?:/\d{1,3}\b)?")
_PORT = re.compile(r":\d{1,5}\Z")
_IPV4 = re.compile(r"(?<![\d.])(?P<host>\d{1,3}(?:\.\d{1,3}){3})(?!\d|\.\d)"
                   r"(?::\d{1,5}\b|/\d{1,2}\b)?")


def _ip(host: str) -> Any:
    """The IP address in `host`, an IPv4-mapped one as IPv4; None for other
    text."""
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def _network(ip: Any) -> str:
    return str(ipaddress.ip_network((ip, 24 if ip.version == 4 else 48),
                                    strict=False))


def truncate_address(host: str) -> Optional[str]:
    """The /24 of an IPv4 address, the /48 of an IPv6 one; None for text
    that is neither."""
    ip = _ip(host)
    return None if ip is None else _network(ip)


def _hider(shown: Callable[[Any], str]) -> Callable[["re.Match[str]"], str]:
    """Replace an address matched with shown(it), unless it is nobody's."""
    def hide(m: "re.Match[str]") -> str:
        host, before, after = m["host"], "", ""
        ips = [] if host is None else [_ip(host)]
        if host is None and m["bare"].count(":") > 1:
            bare = m["bare"]
            # Punctuation around it, or a port after it, can look like a
            # part of it.
            unported = _PORT.sub("", bare)
            for host in dict.fromkeys((bare, bare.rstrip(".:"),
                                       bare.lstrip(".:"), bare.strip(".:"),
                                       unported, unported.lstrip(".:"))):
                ip = _ip(host)
                if ip is not None:
                    ips.append(ip)
                    if len(ips) == 1:
                        before, _, after = bare.partition(host)
        ip = ips[0] if ips else None
        if ip is None or any(i.is_loopback or i.is_unspecified for i in ips):
            return m[0]
        return f"{before}{shown(ip)}{_PORT.sub('', after)}"
    return hide


def scrubber(addresses: str = "full") -> Callable[[str], str]:
    """A function that takes tokens and URL queries out of text and, per
    `addresses`, keeps IP addresses ("full"), cuts them to their network
    ("prefix", see truncate_address()) or takes them out ("none")."""
    hide = {"full": None, "prefix": _hider(_network),
            "none": _hider(lambda ip: "[address]")}[addresses]

    def scrub(text: str) -> str:
        if _SUSPECT.search(text):
            for pattern, to in _SECRETS:
                text = pattern.sub(to, text)
        if hide is not None:
            text = _IPV4.sub(hide, _IPV6.sub(hide, text))
        return text
    return scrub


def _ended(head: str) -> str:
    """`head` up to its last whitespace: half a token or address would pass
    scrub()."""
    return head[:max(map(head.rfind, " \t\n")) + 1] + CUT


def cut(text: str, limit: int) -> str:
    """At most `limit` characters of `text`, then CUT."""
    return text if len(text) <= limit else _ended(text[:limit])


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


def _fits(text: str, limit: int) -> bool:
    return len(text) <= limit and len(_utf8(text)) <= limit


def cut_utf8(text: str, limit: int) -> str:
    """At most `limit` bytes of `text` in UTF-8, CUT included."""
    if _fits(text, limit):
        return text
    head = _utf8(text[:limit])[:max(limit - len(CUT), 0)]
    return _ended(head.decode("utf-8", "ignore"))


def cut_head(text: str, limit: int) -> str:
    """The last whole lines of `text`, at most `limit` bytes in UTF-8 with
    CUT."""
    if _fits(text, limit):
        return text
    tail = _utf8(text[-limit:])
    tail = tail[len(tail) - max(limit - len(CUT) - 1, 0):]
    return f"{CUT}\n{tail.decode('utf-8', 'ignore').partition(chr(10))[2]}"


# -- records ------------------------------------------------------------

class Record(NamedTuple):
    """One log record: a log line with a `body`, or an `event`. With
    `scope`, an event with a body, in that scope: the body and attributes
    are sent as they are, and with `quoted` the body is a JSON string
    already, quotes included."""
    time_ns: int
    severity: Tuple[int, str]
    attributes: Mapping[str, Any]
    body: Optional[str] = None
    event: Optional[str] = None
    # Further attributes, shared between records.
    common: Mapping[str, Any] = {}
    trace_id: Optional[str] = None
    span_id: Optional[str] = None
    scope: Optional[str] = None
    quoted: bool = False

    def size(self) -> int:
        """Roughly the memory it holds, in bytes."""
        a = self.attributes
        return 250 + 100 * len(a) + sum(
            sys.getsizeof(v) for v in (
                self.body, a.get("exception.message"),
                a.get("exception.stacktrace"), a.get("ftn"),
                a.get("namespace"), a.get("track")) if v is not None)


_quote = json.encoder.encode_basestring_ascii
# Attribute name -> the JSON before its typed value.
_keys: Dict[str, str] = {}


def _attributes(*tables: Mapping[str, Any]) -> str:
    """A JSON list of KeyValues; None values are left out. Written out by
    hand: json.dumps() of the nested dicts holds the interpreter three times
    as long."""
    out = []
    for table in tables:
        for k, v in table.items():
            if v is None:
                continue
            key = _keys.get(k)
            if key is None:
                key = _keys[k] = f'{{"key":{_quote(k)},"value":{{'
            if v is True or v is False:
                out.append(f'{key}"boolValue":{"true" if v else "false"}}}}}')
            elif isinstance(v, int):
                # 64-bit integers are strings in protobuf's JSON.
                out.append(f'{key}"intValue":"{v:d}"}}}}')
            elif isinstance(v, float):
                out.append(f'{key}"doubleValue":{json.dumps(v)}}}}}')
            else:
                out.append(f'{key}"stringValue":{_quote(str(v))}}}}}')
    return f"[{','.join(out)}]"


class _Reply(NamedTuple):
    """What a POST came to: no `error` when the collector took the batch,
    `rejected` records of it aside. `again`: it may take it later, after at
    least `wait` seconds."""
    error: Optional[str] = None
    again: bool = False
    wait: int = 0
    rejected: int = 0


class LogExporter:
    """Sends records to an OTLP/HTTP endpoint in batches.

    `scope` names the instrumentation scopes, `scope`.events and
    `scope`.log, with `version`; a record with its own scope goes in that.
    Events are numbered in `seq`. `scrub` runs over the text of log lines.
    `log` takes the exporter's own lines."""

    def __init__(self, to: Settings, resource: Mapping[str, Any], *,
                 scope: str, version: str, log: logging.Logger,
                 scrub: Callable[[str], str] = scrubber(),
                 batch_records: int = BATCH_RECORDS,
                 batch_bytes: int = BATCH_BYTES, flush_s: float = FLUSH_S,
                 queue_records: int = QUEUE_RECORDS,
                 queue_bytes: int = QUEUE_BYTES):
        self.to = to
        self.log = log
        self.sent = 0
        self.dropped = 0
        self._scrub = scrub
        self._batch_records = batch_records
        self._batch_bytes = batch_bytes
        self._flush_s = flush_s
        self._queue_records = queue_records
        self._queue_bytes = queue_bytes
        self._head = ('{"resourceLogs":[{"resource":{"attributes":'
                      f'{_attributes(resource)}}},"scopeLogs":[')
        self._scopes: Dict[Any, str] = {
            kind is None: json.dumps({"name": f"{scope}.{kind or 'log'}",
                                      "version": version})
            for kind in ("events", None)}
        # Guards the queue, its size and the counts of dropped records.
        self._lock = threading.Lock()
        self._queue: deque = deque()
        self._bytes = 0
        # Dropped records no LOG_DROPPED record has reported.
        self._unreported = 0
        self._seq = 0
        self._wake = threading.Event()
        self._closing = threading.Event()
        self._close_at = float("inf")
        self._conn: Optional[http.client.HTTPConnection] = None
        self._failing = False
        self._warned_at = float("-inf")
        self._warned_drops = 0
        self._thread = threading.Thread(target=self._run, name="otlp",
                                        daemon=True)

    def start(self) -> None:
        self._thread.start()

    def put(self, record: Record) -> None:
        """Queue a record; the oldest make room for it."""
        size = record.size()
        with self._lock:
            queue = self._queue
            queue.append((record, size))
            self._bytes += size
            while (len(queue) > self._queue_records
                   or self._bytes > self._queue_bytes):
                self._bytes -= queue.popleft()[1]
                self.dropped += 1
                self._unreported += 1
            due = len(queue) == self._batch_records
        if due:
            self._wake.set()

    def close(self, timeout: float) -> None:
        """Send what is queued for up to `timeout` seconds and stop."""
        if self._closing.is_set() or not self._thread.is_alive():
            return
        self._close_at = time.monotonic() + timeout
        self._closing.set()
        self._wake.set()
        self._thread.join(timeout + CLOSE_RETRY_S)
        with self._lock:
            left = len(self._queue)
        if left or self._thread.is_alive():
            self.log.warning(f"otlp: stopped with {left} records queued")

    # -- the thread

    def _run(self) -> None:
        while True:
            self._wake.wait(self._flush_s)
            self._wake.clear()
            # Read first: what is queued before close() is taken below.
            closing = self._closing.is_set()
            while time.monotonic() < self._close_at:
                batch, more = self._take()
                if batch:
                    try:
                        self._send(batch)
                    except Exception as e:
                        self._lost(len(batch), f"{type(e).__name__}: {e}")
                if not more:
                    break
            if closing:
                self._disconnect()
                return

    def _take(self) -> Tuple[List[Record], bool]:
        """The next batch, and whether records are left."""
        batch: List[Record] = []
        taken = 0
        with self._lock:
            queue = self._queue
            while queue and len(batch) < self._batch_records:
                size = queue[0][1]
                if batch and taken + size > self._batch_bytes:
                    break
                batch.append(queue.popleft()[0])
                taken += size
            self._bytes -= taken
            return batch, bool(queue)

    def _send(self, batch: List[Record]) -> None:
        """POST `batch` until the collector takes or refuses it, or it has
        been retried for long enough."""
        with self._lock:
            reported, self._unreported = self._unreported, 0
        if reported:
            batch = [*batch, Record(
                time.time_ns(), severity(logging.WARNING),
                {"class": "internal", "dropped": reported},
                event="LOG_DROPPED")]
        n = len(batch) - bool(reported)
        body = self._encode(batch)
        delay = RETRY_MIN_S
        give_up = time.monotonic() + RETRY_TOTAL_S
        while True:
            reply = self._post(body)
            if reply.error is None:
                self.sent += n - reply.rejected
                if reply.rejected:
                    self._lost(reply.rejected, "records refused")
                elif self.dropped > self._warned_drops:
                    self._warn("the queue was full")
                elif self._failing:
                    self._failing = False
                    self.log.info(f"otlp: {self.to.url} takes records again, "
                                  f"{self.dropped} dropped so far")
                return
            wait = (CLOSE_RETRY_S if self._closing.is_set()
                    else min(max(delay, reply.wait), RETRY_MAX_S))
            delay = min(delay * 2, RETRY_MAX_S)
            if (not reply.again or time.monotonic() + wait
                    > min(give_up, self._close_at)):
                with self._lock:
                    self._unreported += reported
                self._lost(n, reply.error)
                return
            self._warn(reply.error)
            self._closing.wait(wait)

    def _encode(self, batch: List[Record]) -> bytes:
        # Scope key -> records: True for log lines, False for events, else
        # the scope's name.
        kinds: Dict[Any, List[str]] = {False: [], True: []}
        now = time.time_ns()
        for i, r in enumerate(batch):
            if i % ENCODE_SLICE == ENCODE_SLICE - 1:
                # Lets a waiting event loop in ahead of the switch interval.
                time.sleep(0)
            attributes = r.attributes
            kind: Any = r.event is None
            if r.scope is not None:
                kind = r.scope
                if kind not in self._scopes:
                    self._scopes[kind] = json.dumps({"name": kind})
                body = r.body if r.quoted else _quote(r.body or "")
                what = (f'"eventName":{_quote(r.event or "")},'
                        f'"body":{{"stringValue":{body}}}')
            elif r.event is not None:
                self._seq += 1
                what = f'"eventName":{_quote(r.event)}'
                # The name again, for stores that keep only the attributes.
                attributes = {"event.name": r.event, "seq": self._seq,
                              **attributes}
            else:
                body = _quote(self._scrub(r.body or ""))
                what = f'"body":{{"stringValue":{body}}}'
                attributes = {
                    k: self._scrub(v) if k.startswith("exception.") else v
                    for k, v in attributes.items()}
            if r.trace_id is not None:
                what += f',"traceId":"{r.trace_id}","spanId":"{r.span_id}"'
            number, text = r.severity
            kinds.setdefault(kind, []).append(
                f'{{"timeUnixNano":"{r.time_ns}","observedTimeUnixNano":"'
                f'{now}","severityNumber":{number},"severityText":"{text}",'
                f'{what},"attributes":{_attributes(r.common, attributes)}}}')
        scopes = ",".join(
            f'{{"scope":{self._scopes[kind]},"logRecords":[{",".join(rs)}]}}'
            for kind, rs in kinds.items() if rs)
        data = f"{self._head}{scopes}]}}]}}".encode()
        return gzip.compress(data, 1) if self.to.gzip else data

    def _post(self, body: bytes) -> _Reply:
        reused = self._conn is not None
        try:
            try:
                status, headers, data = self._request(body)
            except (http.client.RemoteDisconnected, ConnectionError):
                if not reused:
                    raise
                # It closed an idle connection.
                status, headers, data = self._request(body)
        except (OSError, http.client.HTTPException) as e:
            self._disconnect()
            return _Reply(f"{type(e).__name__}: {e}", again=True)
        if 200 <= status < 300:
            return _Reply(rejected=_rejected(data))
        after = headers.get("Retry-After", "")
        return _Reply(f"HTTP {status}", status in _RETRYABLE,
                      int(after) if after.isdecimal() else 0)

    def _request(self, body: bytes) -> tuple:
        timeout = min(self.to.timeout,
                      max(self._close_at - time.monotonic(), CLOSE_RETRY_S))
        if self._conn is None:
            self._conn = self._connect(timeout)
        elif self._conn.sock is not None:
            self._conn.sock.settimeout(timeout)
        headers = {"Content-Type": "application/json", **self.to.headers}
        if self.to.gzip:
            headers["Content-Encoding"] = "gzip"
        try:
            self._conn.request("POST", urllib.parse.urlsplit(self.to.url).path,
                               body, headers)
            response = self._conn.getresponse()
            data = response.read(_RESPONSE_MAX)
            if not response.isclosed():
                self._disconnect()
            return response.status, response.headers, data
        except BaseException:
            self._disconnect()
            raise

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        url = urllib.parse.urlsplit(self.to.url)
        host = url.hostname or ""
        if url.scheme == "http":
            return http.client.HTTPConnection(host, url.port, timeout=timeout)
        import ssl
        context = ssl.create_default_context(cafile=self.to.ca_file)
        if self.to.client_cert:
            try:
                context.load_cert_chain(self.to.client_cert,
                                        self.to.client_key,
                                        password=_encrypted)
            except ValueError as e:
                # A failed connection, retried like a missing file.
                raise OSError(f"client key: {e}") from None
        return http.client.HTTPSConnection(host, url.port, timeout=timeout,
                                           context=context)

    def _disconnect(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()

    def _lost(self, n: int, why: str) -> None:
        with self._lock:
            self.dropped += n
            self._unreported += n
        self._warn(why)

    def _warn(self, why: str) -> None:
        now = time.monotonic()
        if now - self._warned_at < WARN_EVERY_S:
            return
        new = self.dropped - self._warned_drops
        self._warned_at, self._warned_drops = now, self.dropped
        self._failing = True
        self.log.warning(f"otlp: {self.to.url}: {why}; {new} records dropped "
                         f"since the last warning, {len(self._queue)} queued")


def _rejected(data: bytes) -> int:
    """rejectedLogRecords of a partialSuccess response, else 0."""
    try:
        partial = json.loads(data).get("partialSuccess") or {}
        return int(partial.get("rejectedLogRecords") or 0)
    except (ValueError, TypeError, AttributeError):
        return 0


# -- logging ------------------------------------------------------------

class LogHandler(logging.Handler):
    """Puts log records from `level` up on an exporter.

    It can stand in for a handler: `then` gets every record first.
    `context()` returns further attributes and the trace and span IDs of
    what the caller is doing, or None."""

    def __init__(self, exporter: LogExporter, level: int = logging.INFO,
                 then: Optional[logging.Handler] = None,
                 context: Callable[[], Optional[tuple]] = lambda: None):
        super().__init__()
        self.exporter = exporter
        self.floor = level
        self.then = then
        self.context = context

    def handle(self, record: logging.LogRecord) -> bool:
        if self.then is not None and record.levelno >= self.then.level:
            self.then.handle(record)
        if record.levelno >= self.floor:
            try:
                self.emit(record)
            except Exception:
                self.handleError(record)
        return True

    def emit(self, record: logging.LogRecord) -> None:
        attributes: Dict[str, Any] = {"logger.name": record.name}
        if record.exc_info and record.exc_info[0] is not None:
            kind, error, _tb = record.exc_info
            attributes["exception.type"] = kind.__qualname__
            attributes["exception.message"] = cut_utf8(str(error), MAX_TEXT)
            # `then` has formatted it already.
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info)
            attributes["exception.stacktrace"] = cut_head(text, MAX_TEXT)
        trace_id = span_id = None
        scope = self.context()
        common: Mapping[str, Any] = {}
        if scope is not None:
            common, trace_id, span_id = scope
        message = record.getMessage()
        body = cut_utf8(message, MAX_TEXT)
        if body is not message:
            attributes["log.body.original_length"] = len(message)
        self.exporter.put(Record(
            int(record.created * 1e9), severity(record.levelno), attributes,
            body=body, common=common,
            trace_id=trace_id, span_id=span_id))
