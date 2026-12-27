"""MoQT URL parsing utility.

Scheme determines transport:
  moqt://host:port           -> raw QUIC (ALPN: moqt-NN)
  https://host:port/path     -> H3/WebTransport

Default ports: moqt:// -> 443, https:// -> 443
"""
import ipaddress
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import urlparse, urlsplit

from aiomoqt.utils.logger import get_category_logger

_logger = get_category_logger("control")

MOQT_DEFAULT_PORT = 443
HTTPS_DEFAULT_PORT = 443
# New Session URI (§10.4).
GOAWAY_URI_MAX = 8192
# Of a moqt URI (§6.1.1): not sent to the server.
_FRAGMENT = re.compile(r"[a-z0-9-]+:.*")


def normalize_wt_path(path: Optional[str]) -> Optional[str]:
    """Normalize a WT :path: strip trailing '/', ensure leading '/'."""
    if not path:
        return path
    path = path.rstrip("/")
    return path if path.startswith("/") else "/" + path


def moqt_setup_path(path: Optional[str]) -> str:
    """SETUP PATH for native QUIC (§10.3.1.2): the URI's path-abempty,
    plus "?query" if any. A bare segment gains its leading '/'."""
    path = path or ""
    if path and path[0] not in "/?":
        path = "/" + path
    return path


@dataclass
class MOQTRelay:
    """Parsed MoQT relay connection parameters."""
    host: str
    port: int
    use_quic: bool  # True = raw QUIC, False = H3/WebTransport
    # URL path: SETUP PATH on raw QUIC (path and query), :path on WT.
    path: Optional[str]

    def __str__(self):
        if self.use_quic:
            port_s = "" if self.port == MOQT_DEFAULT_PORT else f":{self.port}"
            return f"moqt://{self.host}{port_s}{self.path or ''}"
        # self.path already starts with "/" when present; don't double-add
        ep = self.path if self.path else ""
        port_s = "" if self.port == HTTPS_DEFAULT_PORT else f":{self.port}"
        return f"https://{self.host}{port_s}{ep}"

    @property
    def transport_name(self) -> str:
        return "QUIC" if self.use_quic else "WebTransport"


def parse_relay_url(url: str, force_quic: bool = False,
                    default_path: str = "") -> MOQTRelay:
    """Parse a relay URL into connection parameters.

    Args:
        url: Relay URL or bare hostname. Supported forms:
            - "moqt://host:port"         -> raw QUIC
            - "https://host:port/path"   -> H3/WebTransport
            - "host:port"               -> H3/WebTransport (default)
            - "host"                    -> H3/WebTransport, default port
        force_quic: Override to use raw QUIC even for https:// URLs.
        default_path: MoQT path when not in URL.
            Defaults to "" (= root path "/"). Callers that need a
            specific path (e.g. "moq-relay") must pass it explicitly.

    Returns:
        MOQTRelay with parsed connection parameters.
    """
    # Bare hostname or host:port (no scheme)
    if "://" not in url:
        if ":" in url:
            host, port_str = url.rsplit(":", 1)
            try:
                port = int(port_str)
            except ValueError:
                pass
            else:
                if not host:
                    raise ValueError(f"{url}: empty host")
                return MOQTRelay(
                    host=host,
                    port=port,
                    use_quic=force_quic,
                    path=None if force_quic else default_path,
                )
        if not url:
            raise ValueError("empty host")
        return MOQTRelay(
            host=url,
            port=MOQT_DEFAULT_PORT if force_quic else HTTPS_DEFAULT_PORT,
            use_quic=force_quic,
            path=None if force_quic else default_path,
        )

    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme in ("moqt", "https") and not parsed.hostname:
        # MoQT §3.1.1 and RFC 9110 §4.2.2: the host MUST NOT be empty.
        raise ValueError(f"{url}: empty host")

    if scheme == "moqt":
        # An empty query ("/moq?") is still present (§9.1.2).
        query = (f"?{parsed.query}"
                 if parsed.query or "?" in url.split("#", 1)[0] else "")
        return MOQTRelay(
            host=parsed.hostname,
            port=parsed.port or MOQT_DEFAULT_PORT,
            use_quic=True,
            path=parsed.path + query,
        )
    elif scheme == "https":
        path = normalize_wt_path(parsed.path or default_path)
        return MOQTRelay(
            host=parsed.hostname,
            port=parsed.port or HTTPS_DEFAULT_PORT,
            use_quic=force_quic,
            path=None if force_quic else path,
        )
    else:
        raise ValueError(f"unsupported scheme: {scheme}:// (use moqt:// or https://)")


def goaway_uri_fault(uri) -> Optional[str]:
    """What a New Session URI must be and `uri` is not; None when it is fine,
    or empty."""
    if not isinstance(uri, str):
        return "a string"
    if not uri:
        return None
    if len(uri) > GOAWAY_URI_MAX or not uri.isascii() or not uri.isprintable() \
            or " " in uri:
        return f"at most {GOAWAY_URI_MAX} printable ASCII characters"
    try:
        u = urlsplit(uri)
        host, _port = u.hostname, u.port
    except ValueError as e:
        return f"a valid URI ({e})"
    if u.scheme not in ("moqt", "https") or not host:
        return "a moqt:// or https:// URI with a host"
    if "@" in u.netloc:
        return "a URI without credentials"
    if "#" in uri and not (u.scheme == "moqt"
                           and _FRAGMENT.fullmatch(u.fragment)):
        return "a URI without a fragment, or moqt:// with #type:value"
    return None


def goaway_urls(uri: Optional[str], url: str,
                used: Optional[str] = None) -> List[str]:
    """Where to go on after a GOAWAY, in the order to try: its New Session
    URI, then `url`. A moqt:// URI is tried over the transport of `used`, the
    session's address (default `url`), then over the other; an https:// one
    over WebTransport. A fragment is dropped, any other URI logged and left
    out."""
    urls = []
    fault = goaway_uri_fault(uri or "")
    if fault:
        _logger.warning(f"MOQT: GOAWAY: New Session URI {uri!r} not used: "
                       f"it must be {fault}")
    elif uri:
        scheme, _, rest = uri.partition("#")[0].partition("://")
        schemes = ["https"]
        if scheme.lower() == "moqt":
            schemes.insert(0 if parse_relay_url(used or url).use_quic else 1,
                           "moqt")
        urls = [f"{s}://{rest}" for s in schemes]
    if url not in urls:
        urls.append(url)
    return urls


def goaway_targets(uri: Optional[str], used: str) -> List[str]:
    """The addresses a GOAWAY's New Session URI names, in goaway_urls()
    order for a session at `used`; none when it names no host."""
    return [u for u in goaway_urls(uri, "", used) if u]


def _host(host: str) -> str:
    return host.strip("[]").rstrip(".").lower()


def _ip(host: str):
    try:
        return ipaddress.ip_address(_host(host).split("%", 1)[0])
    except ValueError:
        return None


def parse_goaway_follow(value: str) -> Optional[Tuple[str, ...]]:
    """--goaway-follow: None for `any` host, () for `none`, else the hosts
    a GOAWAY may name, each exact or `*.domain` for any name under it."""
    word = value.strip().lower()
    if word == "any":
        return None
    if word == "none":
        return ()
    hosts = []
    for item in value.split(","):
        host = _host(item.strip())
        wild = host.startswith("*.")
        rest = host[2:] if wild else host
        if (not rest or "*" in rest or any(c.isspace() for c in rest)
                or "/" in rest or rest in ("any", "none")
                or (wild and _ip(rest) is not None)):
            raise ValueError(f"not a host or *.domain: {item.strip()!r}")
        hosts.append(host)
    return tuple(hosts)


def goaway_host_allowed(host: str,
                        follow: Optional[Tuple[str, ...]]) -> bool:
    """True when --goaway-follow `follow` lets a GOAWAY send us to `host`:
    any host for None; case and a final dot aside, an exact match, or a
    name under a `*.domain` entry. An IP address matches only itself."""
    if follow is None:
        return True
    name, ip = _host(host), _ip(host)
    for entry in follow:
        if ip is not None:
            if _ip(entry) == ip:
                return True
        elif entry.startswith("*."):
            if name.endswith(entry[1:]):
                return True
        elif name == entry:
            return True
    return False


def local_address(host: str) -> Optional[bool]:
    """For an IP address, True when it is loopback, private, link-local or
    unspecified; None for a name."""
    ip = _ip(host)
    if ip is None:
        return None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return (ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_unspecified)


def url_origin(url: str) -> str:
    """scheme://host:port of a relay URL, without path or query."""
    relay = parse_relay_url(url)
    host = f"[{relay.host}]" if ":" in relay.host else relay.host
    scheme = "moqt" if relay.use_quic else "https"
    return f"{scheme}://{host}:{relay.port}"
