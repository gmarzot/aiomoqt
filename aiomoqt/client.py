import asyncio
import contextlib
import dataclasses
import ssl
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, List, Optional, Union

from aiopquic.asyncio.client import connect as aiopquic_connect
from aiopquic._binding._transport import TransportContext
from aiopquic.quic.configuration import QuicConfiguration

from .cat import CatAuth, TokenFileAuth
from .protocol import (
    MOQTPeer, MOQTSessionQuic, MOQTSessionWTClient,
    DEFAULT_TX_MAX_INFLIGHT_BYTES, USER_AGENT,
)
from .messages.base import without_query
from .messages.data import DEFAULT_MAX_OBJECT_BYTES
from .types import moqt_alpn_for_version, normalize_supported_drafts
from .utils.logger import *

logger = get_logger(__name__)

# Where an aiopquic may name its compiled packet-size limit.
_MAX_PACKET_SIZE_SOURCES = ("aiopquic._binding._transport", "aiopquic.versions")
_MAX_PACKET_SIZE_NAMES = ("MAX_PACKET_SIZE", "max_packet_size")


def _mtu_max_supported() -> bool:
    return any(f.name == "mtu_max"
               for f in dataclasses.fields(QuicConfiguration))


def _max_packet_size() -> Optional[int]:
    """The largest packet the installed aiopquic was built for, if it says."""
    import importlib
    for module in _MAX_PACKET_SIZE_SOURCES:
        try:
            mod = importlib.import_module(module)
        except ImportError:
            continue
        for name in _MAX_PACKET_SIZE_NAMES:
            value = getattr(mod, name, None)
            if type(value) is int:
                return value
    return None


def check_mtu_max(mtu_max: Optional[int]) -> None:
    """Refuse an mtu_max the installed aiopquic cannot take: RuntimeError
    when it has no mtu_max, ValueError for a size outside its range."""
    if mtu_max is None:
        return
    if not _mtu_max_supported():
        import aiopquic
        raise RuntimeError(
            "mtu_max needs aiopquic with mtu_max support (installed: "
            f"{getattr(aiopquic, '__version__', 'unknown')})")
    top = _max_packet_size()
    if top is not None and mtu_max > top:
        raise ValueError(
            f"mtu_max {mtu_max} is above {top}, the largest packet this "
            "aiopquic takes; larger packets need an aiopquic built for "
            "jumbo packets")
    # aiopquic's own range check.
    QuicConfiguration(mtu_max=mtu_max)


class SharedTransport:
    """One picoquic worker and RX ring for many MOQTClient connections.

    Pass it as MOQTClient(shared_transport=), from one event loop. The first
    connection's settings apply to all, so give every client the same ones;
    a client certificate other than the first connection's raises ValueError.
    close() after the last connection ends. With `sockets` above 1, on Linux,
    connections take that many source ports in turn; otherwise they share one.
    """

    def __init__(self, ring_capacity: Optional[int] = None, sockets: int = 0) -> None:
        self.ring_capacity = ring_capacity
        self.sockets = sockets
        self._engine: Any = None
        self._wt_transport: Optional[TransportContext] = None
        # (client_cert, client_key) of the first connection.
        self._identity: Optional[tuple] = None

    def _claim_identity(self, cert: Optional[str], key: Optional[str]) -> None:
        """Bind the transport to the first connection's client certificate."""
        if self._identity is None:
            self._identity = (cert, key)
        elif self._identity != (cert, key):
            raise ValueError(
                f"SharedTransport: client certificate {cert!r} differs from "
                f"the first connection's {self._identity[0]!r}")

    @property
    def engine(self) -> Any:
        """The raw QUIC side, created on first use."""
        if self._engine is None:
            from aiopquic.asyncio.client import QuicClientEngine
            self._engine = QuicClientEngine(ring_capacity=self.ring_capacity,
                                            sockets=self.sockets)
        return self._engine

    def close(self) -> None:
        if self._engine is not None:
            self._engine.close()
            self._engine = None
        if self._wt_transport is not None:
            self._wt_transport.stop()
            self._wt_transport = None


class MOQTClient(MOQTPeer):
    def __init__(
        self,
        host: str,
        port: int,
        path: Optional[str] = None,
        use_quic: Optional[bool] = False,
        verify_tls: Optional[bool] = True,
        ca_file: Optional[str] = None,
        configuration: Optional[QuicConfiguration] = None,
        debug: Optional[bool] = False,
        keylog_filename: Optional[str] = None,
        quic_debug_log: Optional[str] = None,
        supported_drafts: Optional[Union[int, List[int]]] = None,
        libquicr_compat: Optional[bool] = False,
        congestion_control_algorithm: Optional[str] = None,
        congestion_control_options: Optional[str] = None,
        batching: bool = False,
        flow_control_window: Optional[int] = None,
        tx_max_inflight_bytes: Optional[int] = DEFAULT_TX_MAX_INFLIGHT_BYTES,
        tx_max_queued_bytes: Optional[int] = None,
        keep_alive_interval: Optional[float] = None,
        idle_timeout: Optional[float] = None,
        socket_buffer_size: Optional[int] = None,
        qlog_dir: Optional[str] = None,
        implementation: Optional[str] = USER_AGENT,
        max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES,
        shared_transport: Optional[SharedTransport] = None,
        auth: Optional[Union[CatAuth, TokenFileAuth]] = None,
        session_metrics: Optional[bool] = False,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        mtu_max: Optional[int] = None,
    ):
        if (client_cert is None) != (client_key is None):
            raise ValueError("client_cert and client_key: give both or neither")
        check_mtu_max(mtu_max)
        super().__init__(libquicr_compat=libquicr_compat,
                         tx_max_inflight_bytes=tx_max_inflight_bytes,
                         implementation=implementation,
                         max_object_bytes=max_object_bytes)
        from .utils.url import normalize_wt_path
        # Serve the `.session` metrics track to each peer (d18+,
        # experimental).
        self.session_metrics = bool(session_metrics)
        self.host = host
        self.port = port
        self.path = normalize_wt_path(path)
        self.use_quic = use_quic
        self.verify_tls = verify_tls
        self.ca_file = ca_file
        # Certificate chain and key this end presents (mutual TLS).
        self.client_cert = client_cert
        self.client_key = client_key
        self.debug = debug
        # Path to picoquic text log file. When set, aiopquic enables
        # picoquic_set_log_level(1) + picoquic_set_textlog on the
        # transport so QUIC-layer events (packets, ACKs, RTT, CC) go
        # to that file. Spiritual replacement of qh3-era
        # QuicDebugLogger; only meaningful for the raw QUIC path (and
        # for the WT path's underlying QUIC transport).
        self.quic_debug_log = quic_debug_log
        # Public API contract: supported_drafts is the set of IETF draft
        # numbers (e.g. 16, or [18, 16]) this client offers; None means
        # "offer every supported version" (the auto path). Internal state
        # stores a non-empty list of full IETF version codes (e.g.
        # 0xff000010), newest first — what ALPN encodes and CLIENT_SETUP
        # carries. The normalization is done here at the API boundary so
        # internal code only ever sees wire-version codes. Version
        # negotiation (QUIC ALPN / H3-WT) selects one of these as the
        # session's negotiated_version.
        self.supported_drafts = normalize_supported_drafts(supported_drafts)
        self.keylog_filename = keylog_filename
        self.configuration = configuration
        self.qlog_dir = qlog_dir
        # The config a connection actually ran with — the caller's, or
        # the one built here — assigned at connect() on either path.
        self.effective_configuration: Optional[QuicConfiguration] = None
        # None: the passed configuration's algorithm, else bbr.
        if congestion_control_algorithm is None and configuration is None:
            congestion_control_algorithm = "bbr"
        self.congestion_control_algorithm = congestion_control_algorithm
        # Algorithm option string, e.g. "Q0.02" for bbr; None keeps the
        # configuration's.
        self.congestion_control_options = congestion_control_options
        # Paced sends release up to 10 packets at once (picoquic train mode).
        self.batching = batching
        # QUIC flow-control window, per stream and per connection; None keeps
        # the configuration's (16 MiB built here).
        self.flow_control_window = flow_control_window
        # Largest IP packet (aiopquic mtu_max); None keeps the configuration's.
        self.mtu_max = mtu_max
        # Aggregate TX gate budget (QuicConfiguration.tx_max_queued_bytes):
        # bounds publisher run-ahead across ALL streams; steady-state
        # added latency ≈ value / drain rate. None = honor the aiopquic
        # default (4 MiB); 0 = disable.
        self.tx_max_queued_bytes = tx_max_queued_bytes
        # QUIC keep-alive interval (seconds). None = disabled. Sends
        # PING frames so a flow-controlled connection whose consumer
        # stalls isn't dropped by the idle timeout.
        self.keep_alive_interval = keep_alive_interval
        # QUIC idle timeout (seconds); None keeps the configuration's.
        self.idle_timeout = idle_timeout
        # UDP SO_RCVBUF/SO_SNDBUF request (bytes). None = aiopquic
        # default (64 MiB, kernel-clamped to rmem_max/wmem_max).
        self.socket_buffer_size = socket_buffer_size
        self.shared_transport = shared_transport
        # Presents a token in SETUP.
        self.auth = auth

        logger.debug(
            f"MOQT session: client {self} use_quic={use_quic} "
            f"path={without_query(path or '')}")

    def connect(self) -> AbstractAsyncContextManager[
            Union[MOQTSessionQuic, MOQTSessionWTClient]]:
        """Return an async context manager that yields a MOQT session.

        Raw QUIC mode (use_quic=True) uses aiopquic.connect.
        WebTransport mode (use_quic=False) uses aiopquic
        connect_webtransport with MOQTSessionWTClient as the session.
        """
        logger.debug(f"MOQT session: connecting {self}")

        if self.use_quic:
            if self.configuration is not None:
                cfg = self.configuration
                # A client config, so verification follows verify_mode.
                if not cfg.is_client:
                    cfg = dataclasses.replace(cfg, is_client=True)
                if cfg.server_name is None:
                    cfg.server_name = self.host
                # Merge, don't trust blindly: a caller config that only
                # sets logging fields previously lost the ALPN/draft
                # wiring and the handshake died with an opaque code 0.
                if cfg.alpn_protocols is None:
                    cfg.alpn_protocols = [
                        moqt_alpn_for_version(v)
                        for v in self.supported_drafts]
                if cfg.secrets_log_file is None and self.keylog_filename:
                    cfg.secrets_log_file = self.keylog_filename
            else:
                # Offer one ALPN per supported draft, newest first. The
                # session sets its version from whichever ALPN the peer
                # selects (version-from-ALPN). A single offered draft
                # yields a single ALPN; the auto offer
                # (supported_drafts=None) yields every version.
                alpn = [moqt_alpn_for_version(v)
                        for v in self.supported_drafts]
                cfg = QuicConfiguration(
                    alpn_protocols=alpn, is_client=True,
                    max_data=2**24, max_stream_data=2**24,
                    max_datagram_frame_size=64 * 1024,
                    server_name=self.host,
                    secrets_log_file=self.keylog_filename,
                )
            if not self.verify_tls:
                cfg.verify_mode = ssl.CERT_NONE
            if self.ca_file is not None and cfg.cafile is None:
                cfg.cafile = self.ca_file
            if self.client_cert is not None and cfg.certificate_file is None:
                cfg.load_cert_chain(self.client_cert, self.client_key)
            if self.shared_transport is not None:
                self.shared_transport._claim_identity(
                    cfg.certificate_file, cfg.private_key_file)
            if self.qlog_dir is not None and cfg.qlog_dir is None:
                cfg.qlog_dir = self.qlog_dir
            # None keeps the passed configuration's algorithm.
            if self.congestion_control_algorithm is not None:
                cfg.congestion_control_algorithm = (
                    self.congestion_control_algorithm)
            if self.congestion_control_options is not None:
                cfg.congestion_control_options = self.congestion_control_options
            if self.batching:
                cfg.batching = True
            if self.flow_control_window is not None:
                cfg.max_data = cfg.max_stream_data = self.flow_control_window
            if self.mtu_max is not None:
                cfg.mtu_max = self.mtu_max
            if self.tx_max_queued_bytes is not None:
                cfg.tx_max_queued_bytes = self.tx_max_queued_bytes
            if self.keep_alive_interval is not None:
                cfg.keep_alive_interval = self.keep_alive_interval
            if self.idle_timeout is not None:
                cfg.idle_timeout = self.idle_timeout
            if self.socket_buffer_size is not None:
                cfg.socket_buffer_size = self.socket_buffer_size
            def protocol(*a, **kw):
                return MOQTSessionQuic(*a, **kw, session=self)
            # quic_debug_log not wired on raw-QUIC path yet: aiopquic
            # 0.3.1's `connect()` helper doesn't forward debug_log to
            # TransportContext.start. Tracked for aiopquic 0.3.2.
            self.effective_configuration = cfg
            if self.quic_debug_log is not None:
                logger.warning(
                    "MOQT: quic_debug_log requested for raw-QUIC client; "
                    "not yet plumbed in aiopquic.connect (use WT or wait "
                    "for aiopquic 0.3.2)")
            return self._connect_quic(cfg, protocol)

        return self._connect_wt()

    @asynccontextmanager
    async def _connect_quic(self, cfg, protocol):
        shared = self.shared_transport
        # Passed only when set: older aiopquic has no such argument.
        engine = {"engine": shared.engine} if shared is not None else {}
        async with aiopquic_connect(self.host, self.port, configuration=cfg,
                                    create_protocol=protocol, **engine) as session:
            try:
                yield session
            finally:
                # aiopquic stops the transport as this block exits; give the
                # CONNECTION_CLOSE time to leave first.
                if not session._moqt_session_closed.done():
                    session.close()
                await asyncio.sleep(0)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(session.wait_closed(), 0.3)

    @asynccontextmanager
    async def _connect_wt(self):
        # Config source-of-truth: self.configuration when set, else
        # the matching defaults the QUIC branch uses. Everything the
        # connection's behavior depends on must be forwarded here —
        # FC sizing, stream caps, idle timeout, and the CC algorithm
        # all reach picoquic only through transport.start().
        wt_cfg = self.configuration if self.configuration is not None \
            else QuicConfiguration(
                is_client=True,
                max_data=2**24, max_stream_data=2**24,
                max_datagram_frame_size=64 * 1024,
            )
        if self.qlog_dir is not None and wt_cfg.qlog_dir is None:
            wt_cfg.qlog_dir = self.qlog_dir
        self.effective_configuration = wt_cfg
        # None keeps the passed configuration's algorithm.
        if self.congestion_control_algorithm is not None:
            wt_cfg.congestion_control_algorithm = (
                self.congestion_control_algorithm)
        if self.congestion_control_options is not None:
            wt_cfg.congestion_control_options = self.congestion_control_options
        if self.flow_control_window is not None:
            wt_cfg.max_data = wt_cfg.max_stream_data = self.flow_control_window
        if self.mtu_max is not None:
            wt_cfg.mtu_max = self.mtu_max
        if self.idle_timeout is not None:
            wt_cfg.idle_timeout = self.idle_timeout
        # Passed only when set: older aiopquic has no such start() argument.
        cc_options = getattr(wt_cfg, "congestion_control_options", None)
        mtu_max = getattr(wt_cfg, "mtu_max", None)
        if self.tx_max_queued_bytes is not None:
            wt_cfg.tx_max_queued_bytes = self.tx_max_queued_bytes
        # A passed configuration's certificate wins, as for raw QUIC.
        cert_file, key_file = wt_cfg.certificate_file, wt_cfg.private_key_file
        if cert_file is None:
            cert_file, key_file = self.client_cert, self.client_key
        shared = self.shared_transport
        if shared is not None:
            shared._claim_identity(cert_file, key_file)
        transport = shared._wt_transport if shared is not None else None
        if transport is None:
            ring = (shared.ring_capacity if shared is not None else None) \
                or wt_cfg.event_ring_capacity
            if ring is not None:
                transport = TransportContext(ring_capacity=ring)
            else:
                transport = TransportContext()
            transport.start(
                is_client=True, alpn="h3",
                verify_peer=(bool(self.verify_tls)
                             and wt_cfg.verify_mode != ssl.CERT_NONE),
                ca_file=self.ca_file or wt_cfg.cafile,
                **({"cert_file": cert_file, "key_file": key_file}
                   if cert_file else {}),
                max_datagram_frame_size=64 * 1024,
                debug_log=self.quic_debug_log,
                rx_data_ring_cap=wt_cfg.max_stream_data,
                initial_max_data=wt_cfg.max_data,
                initial_max_streams_uni=wt_cfg.max_streams_uni,
                initial_max_streams_bidi=wt_cfg.max_streams_bidi,
                idle_timeout_ms=int(wt_cfg.idle_timeout * 1000),
                congestion_control_algorithm=(
                    wt_cfg.congestion_control_algorithm),
                **({"congestion_control_options": cc_options}
                   if cc_options is not None else {}),
                **({"batching": True} if self.batching else {}),
                **({"mtu_max": mtu_max} if mtu_max is not None else {}),
                keep_alive_interval_ms=int(
                    (self.keep_alive_interval or 0) * 1000),
                socket_buffer_size=(self.socket_buffer_size or 0),
                qlog_dir=wt_cfg.qlog_dir,
                **({"client_sockets": shared.sockets}
                   if shared is not None and shared.sockets else {}),
            )
            if shared is not None:
                shared._wt_transport = transport
        # MoQT draft over WebTransport: the ALPN is "h3", so unlike raw
        # QUIC it carries no MoQT version — it is negotiated in-band via
        # WT-Available-Protocols -> WT-Protocol. Offer every applicable
        # draft as a subprotocol in the caller's preference order; the
        # server selects one and the session locks its draft from that
        # selection (in client_session_init). Drafts advertise via
        # "moqt-NN" (per moq-transport-16 §3.1). wt_draft (the first
        # offered) is the pre-negotiation guess stamped below; for a
        # multi-draft offer the WT-Protocol selection overrides it.
        wt_draft = self.supported_drafts[0]
        wt_protocols = [f"moqt-{d}" for d in self.supported_drafts]
        session = MOQTSessionWTClient(
            transport,
            self.host, self.port, self.path or "",
            sni=self.host,
            wt_available_protocols=wt_protocols,
            session=self,
        )
        # Stamp the resolved MoQT draft: over WT the ALPN is "h3" so the
        # session never learns it from ProtocolNegotiated (as raw QUIC
        # does).
        session.negotiated_draft = wt_draft
        # Stamp the aggregate TX gate budget and per-stream ring cap
        # on the WT session (the client constructs the session
        # directly rather than via connect_webtransport, so the
        # configuration hand-off there doesn't apply).
        session.tx_max_queued_bytes = wt_cfg.tx_max_queued_bytes
        session.stream_ring_cap = wt_cfg.stream_ring_cap
        try:
            await session.open(timeout=10.0)
            yield session
        finally:
            # Detach and stop run even when the close wait is cancelled.
            try:
                try:
                    if not session.session_closed:
                        session.close(0, b"")
                        # A graceful close() queues the WT close next tick.
                        await asyncio.sleep(0)
                    # Wait for the connection to go, also after an error
                    # close: stop() drops a close picoquic has not sent.
                    await session.aclose(0, b"")
                except Exception:
                    pass
            finally:
                try:
                    # Releases the transport's event dispatcher, which
                    # otherwise holds the transport, its rings and wake fd.
                    try:
                        await session.detach()
                    except Exception:
                        pass
                finally:
                    if shared is None:
                        try:
                            transport.stop()
                        except Exception:
                            pass
