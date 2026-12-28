#!/usr/bin/env python3
"""aiomoqt.agent over one loopback connection.

One process: the client end of the connection publishes a track through
an AgentSession, the server end reads it back with a bounded read. Both
specs are JSON, as a model emits them in a tool call. Through a relay,
publisher and subscriber are each a client session; the AgentSession
calls are the same.

    python -m aiomoqt.examples.agent_example        # WebTransport
    python -m aiomoqt.examples.agent_example -Q     # raw QUIC
"""
import asyncio
import json
import sys

from aiomoqt.agent import AgentSession, PublishSpec, SubscribeSpec
from aiomoqt.client import MOQTClient
from aiomoqt.server import MOQTServer
from aiomoqt.utils import cli
from aiomoqt.utils.certs import ensure_self_signed, find_cert, find_key

PUBLISH = '{"track": {"namespace": "agent/demo", "name": "notes"}, "group_size": 2}'
SUBSCRIBE = ('{"track": {"namespace": "agent/demo", "name": "notes"},'
             ' "decode": "json", "timeout_s": 10}')


def parse_args(argv=None):
    p = cli.make_parser("Publish a track with aiomoqt.agent and read it "
                        "back over a loopback connection.")
    cli.add_listener(p)
    cli.add_tls(p)
    p.add_argument('--count', type=int, default=5,
                   help='Objects to write and read back (default: 5)')
    p.add_argument('-d', '--debug', action='store_true',
                   help='Verbose logging')
    cli.add_logging(p)
    cli.add_help(p)
    args = p.parse_args(argv)
    if args.count < 1:
        p.error("--count must be at least 1")
    quic, wt = cli.resolve_listener(args)
    if quic and wt:
        p.error("pick -Q or -W: the example dials the transport it serves")
    args.use_quic = quic
    return args


async def main(args):
    cli.apply_logging(args)
    cert = args.cert or find_cert()
    key = args.key or find_key(cert)
    if not (cert and key):
        cert, key = ensure_self_signed()
    server = MOQTServer(host=args.bind, port=args.port, path=args.path,
                        certificate=cert, private_key=key,
                        use_quic=args.use_quic,
                        **cli.client_auth_kwargs(args))
    accepted = asyncio.get_running_loop().create_future()

    def on_session(session) -> None:
        if not accepted.done():
            accepted.set_result(session)

    server.register_session_handler(on_session)
    listener = await server.serve()
    client = MOQTClient(args.bind or "localhost", args.port, path=args.path,
                        use_quic=args.use_quic, verify_tls=False)
    try:
        async with client.connect() as session:
            await session.client_session_init()
            peer = await asyncio.wait_for(accepted, 10)
            async with AgentSession(session) as pub, AgentSession(peer) as sub:
                writer = pub.writer(PublishSpec.from_dict(json.loads(PUBLISH)))
                await writer.start()
                reader = await sub.reader(
                    SubscribeSpec.from_dict(json.loads(SUBSCRIBE)))
                for step in range(args.count):
                    await writer.write({"step": step})
                got = await reader.read(args.count)
                for obj in got:
                    print(json.dumps({"group": obj.group,
                                      "object": obj.object_id,
                                      "value": obj.value}))
                return len(got)
    finally:
        listener.close()


if __name__ == "__main__":
    args = parse_args()
    try:
        received = cli.run(main(args))
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(0 if received == args.count else 1)
