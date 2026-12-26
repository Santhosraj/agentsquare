"""What the market asks of sqlite3, on a Durable Object's storage.

A Durable Object writes everything between two `await`s together or not at all, and
holds back its answer until that is on disk. The market never awaits inside a command,
so it keeps its promise: nothing is answered before it is stored."""

from js import Uint8Array
from pyodide.ffi import jsnull, to_js


def _in(v):
    if v is None:
        return jsnull
    return to_js(bytes(v)) if isinstance(v, (bytes, bytearray)) else v


def _out(v):
    if v is None or v is jsnull:
        return None
    return v if isinstance(v, (str, int, float)) else Uint8Array.new(v).to_bytes()


class Rows:
    def __init__(self, rows: list[tuple], rowcount: int) -> None:
        self.rows, self.rowcount = rows, rowcount

    def fetchall(self) -> list[tuple]:
        return self.rows

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class Database:
    def __init__(self, storage) -> None:
        self.sql = storage.sql

    def execute(self, query: str, args=()) -> Rows:
        if query.startswith("PRAGMA"):  # these tune a file, and there is none
            return Rows([], 0)
        cursor = self.sql.exec(query, *[_in(a) for a in args])
        rows = [tuple(_out(v) for v in row) for row in cursor.raw().toArray()]
        return Rows(rows, cursor.rowsWritten)

    def close(self) -> None:
        pass
