"""A credential-free TCP relay; Postgres still authenticates each end user."""

from __future__ import annotations

import argparse
import contextlib
import re
import socket
import socketserver
import threading
import time
from pathlib import Path

from swingset.log import log


def _copy(
    source: socket.socket,
    destination: socket.socket,
    direction: str,
    started: float,
    client_port: int,
    upstream_port: int,
) -> None:
    transferred = 0
    last_transfer = started
    reason = "eof"
    action = "receive"
    number = None
    try:
        while data := source.recv(64 * 1024):
            action = "send"
            destination.sendall(data)
            transferred += len(data)
            last_transfer = time.monotonic()
            action = "receive"
    except OSError as error:
        reason = "timeout" if isinstance(error, TimeoutError) else "socket_error"
        number = error.errno
    finally:
        ended = time.monotonic()
        with contextlib.suppress(OSError):
            destination.shutdown(socket.SHUT_WR)
        if reason != "eof" or ended - started >= 60:
            with contextlib.suppress(OSError, ValueError):
                log(
                    "relay_stream_closed",
                    direction=direction,
                    action=action,
                    reason=reason,
                    errno=number,
                    client_port=client_port,
                    upstream_port=upstream_port,
                    elapsed_s=round(ended - started, 3),
                    idle_s=round(ended - last_transfer, 3),
                    bytes_forwarded=transferred,
                )


def serve(listen: str, port: int, target: str, target_port: int, *, stage2: bool = False) -> None:
    connect_timeout = None if stage2 else 10
    idle_timeout = None if stage2 else 4200

    class Relay(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            client_port = self.client_address[1]
            try:
                remote = socket.create_connection((target, target_port), timeout=connect_timeout)
            except OSError as error:
                with contextlib.suppress(OSError, ValueError):
                    log(
                        "relay_connect_failed",
                        client_port=client_port,
                        errno=error.errno,
                        reason="timeout" if isinstance(error, TimeoutError) else "socket_error",
                    )
                return
            with remote:
                self.request.settimeout(idle_timeout)
                remote.settimeout(idle_timeout)
                started = time.monotonic()
                upstream_port = remote.getsockname()[1]
                outbound = threading.Thread(
                    target=_copy,
                    args=(self.request, remote, "to_postgres", started, client_port, upstream_port),
                    daemon=True,
                )
                outbound.start()
                _copy(remote, self.request, "from_postgres", started, client_port, upstream_port)
                outbound.join(timeout=None if stage2 else 10)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    with Server((listen, port), Relay) as server:
        with contextlib.suppress(OSError, ValueError):
            log(
                "relay_ready",
                stage2=stage2,
                connect_timeout_s=connect_timeout,
                idle_timeout_s=idle_timeout,
            )
        server.serve_forever(poll_interval=0.2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--target", required=True)
    parser.add_argument("--target-port", type=int, default=5432)
    parser.add_argument("--stage2-network-policy", type=Path)
    args = parser.parse_args()
    if args.stage2_network_policy is not None:
        from .security import load

        policy = load(args.stage2_network_policy)
        deployment = policy["deployment"]
        if (
            not re.fullmatch(r"swingset-stage2-app-[0-9a-f]{12}", deployment)
            or policy["network"] != deployment + "-private"
            or args.port != args.target_port
            or args.port != 5432
        ):
            raise ValueError("elapsed relay waiver requires the exact private Stage 2 policy")
    serve(
        args.listen,
        args.port,
        args.target,
        args.target_port,
        stage2=args.stage2_network_policy is not None,
    )


if __name__ == "__main__":
    main()
