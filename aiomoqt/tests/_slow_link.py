"""A UDP path with a rate, a delay and a short queue between a client and a
server on this host, for tests of what arrives when the link is the limit."""
import asyncio


class _Side(asyncio.DatagramProtocol):
    def __init__(self, on_datagram):
        self.on_datagram = on_datagram
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.on_datagram(data, addr)


class _Pipe:
    """One direction: `rate` bits/s, `delay` s, at most `queue` s waiting."""

    def __init__(self, rate, delay, queue):
        self.rate, self.delay, self.queue = rate, delay, queue
        self.free = 0.0
        self.dropped = 0

    def send(self, data, deliver):
        loop = asyncio.get_running_loop()
        now = loop.time()
        start = max(now, self.free)
        if start - now > self.queue:
            self.dropped += 1
            return
        self.free = start + (len(data) * 8 / self.rate if self.rate else 0.0)
        loop.call_at(self.free + self.delay, deliver, data)


class SlowLink:
    """`async with SlowLink(server_port, rate) as port`: clients that
    connect to `port` reach the server; `rate` limits both directions."""

    def __init__(self, server_port, rate, *, delay=0.01, queue=0.05):
        self.server = ("127.0.0.1", server_port)
        self.args = (rate, delay, queue)
        self.clients = {}
        self._tasks = set()

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        _t, self.front = await loop.create_datagram_endpoint(
            lambda: _Side(self._from_client), local_addr=("127.0.0.1", 0))
        return self.front.transport.get_extra_info("sockname")[1]

    async def __aexit__(self, *_):
        self.front.transport.close()
        for back, _up, _down in self.clients.values():
            if back.transport is not None:
                back.transport.close()

    def _from_client(self, data, addr):
        entry = self.clients.get(addr)
        if entry is None:
            down = _Pipe(*self.args)

            def reply(packet, _addr):
                down.send(packet, lambda p: self.front.transport.sendto(
                    p, addr) if not self.front.transport.is_closing()
                    else None)
            entry = self.clients[addr] = (_Side(reply), _Pipe(*self.args),
                                          down)
            task = asyncio.ensure_future(self._open(entry[0]))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        back, up, _down = entry

        def forward(packet):
            if back.transport is not None and not back.transport.is_closing():
                back.transport.sendto(packet)
        up.send(data, forward)

    async def _open(self, side):
        await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: side, remote_addr=self.server)
