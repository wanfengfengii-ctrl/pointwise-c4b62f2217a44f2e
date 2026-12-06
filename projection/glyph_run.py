"""Shared glyph cell pool for dual-screen pilot shows.

A pilot show keeps one fixed pool of glyph cells inside the screen-side
SQLite database.  Every formal output is rendered with the GlyphBoard
primitives: one Unicode code point per cell, identical characters sharing a
cell, and a latch recording the single raw display event per screen frame.
"""
from contextlib import closing
from dataclasses import dataclass

from glyph_lab import GlyphBoard, initialize_board, open_pool
from local_service import Problem, connect, create_tables, integer, label, object_fields, transaction
from projection.timing import due_outputs
from scripts.validation import LANGUAGES


@dataclass(frozen=True)
class GlyphRun:
    show_id: str
    manifest_id: str
    slots: int


@dataclass(frozen=True)
class GlyphAirRecord:
    show_id: str
    manifest_id: str
    cue_id: str
    language: str
    screen: str
    version: str
    text: str
    aired_at: int


class GlyphRunStore:
    def __init__(self, database):
        self.database = database

    def initialize(self):
        create_tables(self.database, '''
            CREATE TABLE IF NOT EXISTS glyph_run (
                show_id TEXT PRIMARY KEY, manifest_id TEXT NOT NULL, slots INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS glyph_air_record (
                id INTEGER PRIMARY KEY, show_id TEXT NOT NULL, manifest_id TEXT NOT NULL,
                cue_id TEXT NOT NULL, language TEXT NOT NULL, screen TEXT NOT NULL,
                version TEXT NOT NULL, text TEXT NOT NULL, aired_at INTEGER NOT NULL,
                UNIQUE (show_id, cue_id, language)
            );
        ''')
        # Shared device primitives (pool, cells, latches) live in the same screen DB.
        with closing(connect(self.database)) as connection:
            initialize_board(connection)

    def get_run(self, connection, show_id):
        row = connection.execute(
            'SELECT show_id, manifest_id, slots FROM glyph_run WHERE show_id = ?', (show_id,),
        ).fetchone()
        return GlyphRun(**dict(row)) if row else None

    def save_run(self, connection, run):
        connection.execute('INSERT INTO glyph_run VALUES (?, ?, ?)',
                           (run.show_id, run.manifest_id, run.slots))

    def append_record(self, connection, record):
        connection.execute('''
            INSERT INTO glyph_air_record(
                show_id, manifest_id, cue_id, language, screen, version, text, aired_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (record.show_id, record.manifest_id, record.cue_id, record.language,
              record.screen, record.version, record.text, record.aired_at))

    def list_records(self, connection, show_id, cue_id=None):
        statement = '''
            SELECT show_id, manifest_id, cue_id, language, screen, version, text, aired_at
            FROM glyph_air_record WHERE show_id = ?
        '''
        parameters = [show_id]
        if cue_id is not None:
            statement += ' AND cue_id = ?'
            parameters.append(cue_id)
        rows = connection.execute(statement, parameters)
        return tuple(GlyphAirRecord(**dict(row)) for row in rows)


def _dual_screen_outputs(manifest):
    screens = {}
    for output in manifest.outputs:
        used = screens.setdefault(output.language, set())
        used.add(output.screen)
    if set(screens) != set(LANGUAGES) or any(len(used) != 1 for used in screens.values()):
        return None
    if len({next(iter(used)) for used in screens.values()}) != len(LANGUAGES):
        return None
    return {language: next(iter(used)) for language, used in screens.items()}


def enable_glyph_run(inbox, cues, records, runs, data):
    object_fields(data, 'show_id', 'slots')
    show_id = label(data['show_id'], 'show_id')
    slots = integer(data['slots'], 'slots')
    if slots <= 0:
        raise Problem(400, 'invalid_slots', field='slots')
    with transaction(runs.database, write=True) as connection:
        manifest = inbox.get_manifest(connection, show_id)
        if manifest is None:
            raise Problem(404, 'unknown_show', show_id=show_id)
        existing = runs.get_run(connection, show_id)
        if existing is not None:
            if existing.slots != slots:
                raise Problem(409, 'glyph_run_parameter_mismatch',
                              show_id=show_id, slots=existing.slots)
            return {'show_id': existing.show_id, 'manifest_id': existing.manifest_id,
                    'slots': existing.slots}
        receipt = inbox.get_receipt(connection, show_id)
        if records.has_records(connection, show_id):
            raise Problem(409, 'show_already_aired', show_id=show_id)
        if cues.accepted_correction_exists(connection, show_id):
            raise Problem(409, 'correction_exists', show_id=show_id)
        if _dual_screen_outputs(manifest) is None:
            raise Problem(409, 'not_dual_screen', show_id=show_id)
        for output in manifest.outputs:
            if len(set(output.text)) > slots:
                raise Problem(409, 'frame_exceeds_capacity',
                              show_id=show_id, cue_id=output.cue_id, language=output.language,
                              cells=len(set(output.text)), slots=slots)
        run = GlyphRun(show_id, receipt['manifest_id'], slots)
        runs.save_run(connection, run)
        open_pool(connection, show_id, slots)
        return {'show_id': run.show_id, 'manifest_id': run.manifest_id, 'slots': run.slots}


def _cell_plan(capacity, occupied, contents, text):
    """Return latch cells for text, or None when the pool cannot serve it safely."""
    free_cells = [cell for cell in range(capacity) if cell not in occupied]
    assignments = {}
    for character in text:
        if character in assignments:
            continue
        shared = next((cell for cell, held in contents.items()
                       if held == character), None)
        if shared is None:
            if not free_cells:
                return None
            shared = free_cells.pop(0)
        assignments[character] = shared
    return [assignments[character] for character in text]


def pilot_advance(inbox, cues, runs, clock, show_id):
    with transaction(runs.database, write=True) as connection:
        now = clock.now()
        due = due_outputs(inbox, cues, connection, show_id, now)
        run = runs.get_run(connection, show_id)
        manifest = inbox.get_manifest(connection, show_id)
        scheduled = {(output.cue_id, output.language): output for output in manifest.outputs}
        board = GlyphBoard(connection, show_id)
        visible = board.visible(now)
        contents = board.contents()
        occupied = {cell for frame in visible.values() for cell in frame['cells']}
        aired = []
        pending = []
        for work in due:
            output = scheduled[(work.cue_id, work.language)]
            current = visible.get(output.screen)
            if current is not None and current['until'] > now:
                # The previous frame on this fixed screen must stay readable.
                pending.append({'cue_id': work.cue_id, 'language': work.language})
                continue
            version, text = cues.select_output(connection, show_id, work)
            cells = _cell_plan(board.capacity, occupied, contents, text)
            if cells is None:
                pending.append({'cue_id': work.cue_id, 'language': work.language})
                continue
            for cell, character in zip(cells, text):
                if contents.get(cell) != character:
                    board.write(cell, character)
                    contents[cell] = character
            board.latch(output.screen, cells, now, output.duration)
            frame = {'screen': output.screen, 'cells': cells,
                     'since': now, 'until': now + output.duration, 'text': text}
            visible[output.screen] = frame
            occupied = {cell for frame in visible.values() for cell in frame['cells']}
            record = GlyphAirRecord(run.show_id, run.manifest_id, work.cue_id, work.language,
                                    output.screen, version, text, now)
            runs.append_record(connection, record)
            cues.mark_output(connection, show_id, work)
            aired.append(record)
        status = 202 if pending else 200
        return status, aired, pending
