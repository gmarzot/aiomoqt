"""MoQT URL parsing utility.

Scheme determines transport:
  moqt://host:port           -> raw QUIC (ALPN: moqt-NN)
  https://host:port/path     -> H3/WebTransport

Default ports: moqt:// -> 443, https:// -> 443
"""
from dataclasses import dataclass
from typing import List, Optional
from urllib.parse import urlparse


MOQT_DEFAULT_PORT = 443
HTTPS_DEFAULT_PORT = 443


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


def goaway_urls(uri: Optional[str], url: str,
                used: Optional[str] = None) -> List[str]:
    """Where to go on after a GOAWAY, in the order to try: its New Session
    URI over the transport of `used`, the session's address (default
    `url`); over the other transport; then `url`. The URI's scheme does not
    matter: a server tells the two apart by ALPN. A URI without a host, or
    none, leaves `url` alone."""
    _, sep, rest = (uri or "").strip().partition("://")
    urls = []
    if sep:
        rest = rest.split("#", 1)[0]
        quic = parse_relay_url(used or url).use_quic
        for s in ("moqt", "https") if quic else ("https", "moqt"):
            try:
                parse_relay_url(f"{s}://{rest}")
            except ValueError:
                continue
            urls.append(f"{s}://{rest}")
    if url not in urls:
        urls.append(url)
    return urls
