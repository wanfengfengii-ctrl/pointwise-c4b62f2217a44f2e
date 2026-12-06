"""HTTP relay and raw shared character cells for the subtitle lab."""
import argparse
import json
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import dataclass
from http.client import HTTPException, RemoteDisconnected
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from local_service import JsonHandler, bind, call, integer, running


def initialize_board(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS lab_glyph_pool (
            name TEXT PRIMARY KEY, capacity INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS lab_glyph_cell (
            pool TEXT NOT NULL REFERENCES lab_glyph_pool(name),
            cell INTEGER NOT NULL, character TEXT NOT NULL,
            PRIMARY KEY (pool, cell)
        );
        CREATE TABLE IF NOT EXISTS lab_glyph_latch (
            event INTEGER PRIMARY KEY, pool TEXT NOT NULL REFERENCES lab_glyph_pool(name),
            screen TEXT NOT NULL, cells TEXT NOT NULL,
            second INTEGER NOT NULL, duration INTEGER NOT NULL
        );
    """)


def open_pool(connection, name, capacity):
    if integer(capacity, "capacity") <= 0:
        raise ValueError("capacity must be positive")
    connection.execute("INSERT OR IGNORE INTO lab_glyph_pool VALUES (?, ?)", (name, capacity))
    board = GlyphBoard(connection, name)
    if board.capacity != capacity:
        raise ValueError("pool capacity changed")
    return board


class GlyphBoard:
    def __init__(self, connection, pool):
        self.connection = connection
        self.pool = pool
        row = connection.execute("SELECT capacity FROM lab_glyph_pool WHERE name = ?", (pool,)).fetchone()
        if row is None:
            raise KeyError(pool)
        self.capacity = row[0]

    def _cell(self, cell):
        if not 0 <= integer(cell, "cell") < self.capacity:
            raise IndexError(cell)
        return cell

    def contents(self):
        return dict(self.connection.execute(
            "SELECT cell, character FROM lab_glyph_cell WHERE pool = ?", (self.pool,)
        ))

    def write(self, cell, character):
        self._cell(cell)
        if not isinstance(character, str) or len(character) != 1:
            raise ValueError("a cell holds one Unicode code point")
        character.encode("utf-8")
        self.connection.execute("""
            INSERT INTO lab_glyph_cell VALUES (?, ?, ?)
            ON CONFLICT(pool, cell) DO UPDATE SET character = excluded.character
        """, (self.pool, cell, character))

    def latch(self, screen, cells, second, duration):
        cells = tuple(self._cell(cell) for cell in cells)
        if not cells or not set(cells).issubset(self.contents()):
            raise ValueError("latch references empty cells")
        if integer(second, "second") < 0 or integer(duration, "duration") <= 0:
            raise ValueError("invalid visibility interval")
        return self.connection.execute("""
            INSERT INTO lab_glyph_latch(pool, screen, cells, second, duration)
            VALUES (?, ?, ?, ?, ?)
        """, (self.pool, screen, json.dumps(cells), second, duration)).lastrowid

    @staticmethod
    def _event(row):
        event, screen, cells, second, duration = row
        return {"event": event, "screen": screen, "cells": json.loads(cells),
                "since": second, "until": second + duration}

    def events(self):
        rows = self.connection.execute("""
            SELECT event, screen, cells, second, duration FROM lab_glyph_latch
            WHERE pool = ? ORDER BY event
        """, (self.pool,))
        return [self._event(row) for row in rows]

    def visible(self, second):
        rows = self.connection.execute("""
            SELECT event, screen, cells, second, duration FROM lab_glyph_latch
            WHERE event IN (SELECT MAX(event) FROM lab_glyph_latch WHERE pool = ? GROUP BY screen)
        """, (self.pool,))
        contents = self.contents()
        result = {}
        for row in rows:
            frame = self._event(row)
            if frame["since"] <= second < frame["until"]:
                frame["text"] = "".join(contents[cell] for cell in frame["cells"])
                result[frame["screen"]] = frame
        return result


@dataclass(frozen=True)
class Delivery:
    method: str
    path: str
    payload: object

    def send(self, target, timeout=3):
        return call(target, self.method, self.path, self.payload, timeout=timeout)


class Wire:
    def __init__(self, target, *, hold=None, lose=None):
        self.target = target
        self.hold = hold
        self.lose = lose
        self.lock = Lock()
        self.held = []

    def take(self):
        with self.lock:
            packets, self.held = self.held, []
            return packets


class Relay(JsonHandler):
    def dispatch(self, method, path, data):
        wire = self.server.wire
        packet = Delivery(method, self.path, data if method == "POST" else None)
        with wire.lock:
            if wire.hold and wire.hold(packet):
                wire.held.append(packet)
                return 503, {"error": "apparatus_held_request"}
        try:
            status, body = packet.send(wire.target)
        except (OSError, HTTPException, ValueError):
            return 503, {"error": "apparatus_peer_unavailable"}
        with wire.lock:
            if wire.lose and wire.lose(packet, status, body):
                return None
        return status, body


class Gateway(JsonHandler):
    def dispatch(self, method, path, data):
        if (method, path) == ("GET", "/ready"):
            return 200, {"status": "ready"}
        if path in {"/inbox", "/advance", "/decision", "/glyph-run"}:
            target = self.server.projection
        else:
            target = self.server.editorial
        packet = Delivery(method, self.path, data if method == "POST" else None)
        try:
            return packet.send(target, timeout=12)
        except (OSError, HTTPException, ValueError):
            return 503, {"error": "service_unavailable"}


def serve(port, directory):
    from editorial.http import serve as serve_editorial
    from projection.http import serve as serve_projection

    with ExitStack() as stack:
        if directory is None:
            directory = Path(stack.enter_context(TemporaryDirectory(prefix="subtitle-http-")))
        directory.mkdir(parents=True, exist_ok=True)
        projection = stack.enter_context(running(serve_projection(directory / "projection.sqlite")))
        editorial = stack.enter_context(running(serve_editorial(directory / "desk.sqlite", projection, sample=True)))
        with bind(Gateway, port, projection=projection, editorial=editorial) as front:
            front.serve_forever()


def equal(actual, expected):
    if actual != expected:
        raise RuntimeError(f"expected {expected!r}, got {actual!r}")


def board_probe():
    with closing(sqlite3.connect(":memory:")) as connection:
        initialize_board(connection)
        board = open_pool(connection, "S", 2)
        board.write(0, "老")
        board.latch("left", [0], 9, 2)
        board.write(1, "甲")
        delayed_cells = [1]
        board.write(1, "A")
        board.latch("right", [1, 1], 10, 2)
        at_ten = {name: frame["text"] for name, frame in board.visible(10).items()}
        equal(at_ten, {"left": "老", "right": "AA"})
        equal(set(board.visible(11)), {"right"})
        board.latch("left", delayed_cells, 11, 2)
        after_stale_latch = {name: frame["text"] for name, frame in board.visible(11).items()}
        equal(after_stale_latch, {"left": "A", "right": "AA"})
        board.write(1, "甲")
        equal(board.visible(11)["right"]["text"], "甲甲")
        equal(len(board.events()), 3)
        return {"at_10": at_ten, "after_stale_latch": after_stale_latch}


class WireProbe(JsonHandler):
    def dispatch(self, method, path, data):
        if (method, path) == ("POST", "/touch"):
            with self.server.lock:
                self.server.touches.append(data["value"])
                return 200, {"value": data["value"]}
        with self.server.lock:
            return 200, {"touches": list(self.server.touches)}


def wire_probe():
    with running(bind(WireProbe, 0, touches=[], lock=Lock())) as target:
        wire = Wire(target, hold=lambda delivery: delivery.payload == {"value": "left"},
                    lose=lambda delivery, status, body: status == 200 and body == {"value": "right"})
        with running(bind(Relay, 0, wire=wire)) as relay:
            equal(call(relay, "POST", "/touch", {"value": "left"})[0], 503)
            equal(call(target, "GET", "/touches")[1], {"touches": []})
            try:
                call(relay, "POST", "/touch", {"value": "right"})
            except RemoteDisconnected:
                pass
            else:
                raise RuntimeError("expected loss of a committed response")
            equal(call(target, "GET", "/touches")[1], {"touches": ["right"]})
            delayed = wire.take()
            equal(len(delayed), 1)
            equal(delayed[0].send(target), (200, {"value": "left"}))
            final = call(target, "GET", "/touches")[1]
            equal(final, {"touches": ["right", "left"]})
            return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("verify")
    run = subparsers.add_parser("serve")
    run.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    run.add_argument("--port", type=int, required=True)
    run.add_argument("--db-dir", type=Path)
    args = parser.parse_args()
    if args.action == "serve":
        serve(args.port, args.db_dir)
    else:
        print(json.dumps({"board": board_probe(), "wire": wire_probe()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
