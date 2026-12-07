"""Send [COPY](https://www.postgresql.org/docs/17/sql-copy.html) data to Postgres without letting it pile up in memory."""

from __future__ import annotations

import select
from typing import Any

from psycopg.copy import LibpqWriter

#: Bytes handed to the driver between two waits for the server.
STEP = 1 << 16


class SteadyWriter(LibpqWriter):
    """A COPY writer that waits for the server before it takes more data.

    The driver's own writer hands each block to
    [libpq](https://www.postgresql.org/docs/17/libpq.html), the Postgres
    client library, and returns at once. If the server reads more slowly
    than we write, libpq keeps the unsent bytes in memory, and that buffer
    has no limit. It is like pouring into a funnel faster than it drains: the
    funnel overflows. A restore of the full database grew past 1 GiB in ten
    seconds this way and was killed.

    On macOS the driver already sends each block before it returns, so a
    test on a Mac never shows the problem. This writer does the same on every
    system: after each `STEP` bytes it calls
    [`PQflush`](https://www.postgresql.org/docs/17/libpq-async.html#LIBPQ-PQFLUSH)
    until libpq holds nothing. Memory then stays near one step.
    """

    def __init__(self, cursor: Any) -> None:
        super().__init__(cursor)
        self._unsent = 0

    def write(self, data: Any) -> None:
        super().write(data)
        self._unsent += len(data)
        if self._unsent >= STEP:
            self.drain()

    def drain(self) -> None:
        """Wait until libpq has sent every byte it holds."""
        self._unsent = 0
        pgconn = self.connection.pgconn
        # `flush` returns 1 while bytes remain, and raises if the link fails.
        while pgconn.flush():
            select.select([], [pgconn.socket], [], 1.0)


def steady_copy(cursor: Any, statement: Any) -> Any:
    """Open `COPY ... FROM STDIN` on `cursor` with a `SteadyWriter`."""
    return cursor.copy(statement, writer=SteadyWriter(cursor))
