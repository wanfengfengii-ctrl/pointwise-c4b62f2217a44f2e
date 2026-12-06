import argparse
from dataclasses import asdict

from airlog.queries import readback
from airlog.records import AirRecordStore
from local_service import JsonHandler, Problem, bind, canonical_json, label, object_fields, transaction
from program.manifest import decode_manifest
from projection.cues import CueStore
from projection.glyph_run import GlyphRunStore, enable_glyph_run, pilot_advance
from projection.inbox import ProjectionInbox
from projection.output import advance
from projection.timing import LocalClock


class ProjectionHandler(JsonHandler):
    def dispatch(self, method, path, data):
        inbox, cues, records, runs, clock = self.server.services
        route = method, path
        if route == ('POST', '/inbox'):
            object_fields(data, 'manifest_id', 'manifest')
            manifest = decode_manifest(canonical_json(data['manifest']))
            return 200, inbox.accept_manifest(manifest, data['manifest_id'])
        if route == ('GET', '/inbox'):
            object_fields(data, 'show_id')
            show_id = label(data['show_id'], 'show_id')
            with transaction(inbox.database) as connection:
                receipt = inbox.get_receipt(connection, show_id)
            if receipt is None:
                raise Problem(404, 'unknown_show', show_id=show_id)
            return 200, receipt
        if route == ('POST', '/glyph-run'):
            return 200, enable_glyph_run(inbox, cues, records, runs, data)
        if route == ('POST', '/advance'):
            object_fields(data, 'show_id')
            show_id = label(data['show_id'], 'show_id')
            with transaction(runs.database) as connection:
                pilot = runs.get_run(connection, show_id) is not None
            if pilot:
                status, aired, pending = pilot_advance(inbox, cues, runs, clock, show_id)
                return status, {'records': [asdict(item) for item in aired], 'pending': pending}
            return 200, {'records': [asdict(item) for item in
                                     advance(inbox, cues, records, clock, show_id)]}
        if route == ('GET', '/readback'):
            object_fields(data, *('show_id', 'cue_id') if 'cue_id' in data else ('show_id',))
            return 200, readback(inbox, records, runs=runs, glyph_records=runs, **data)
        if route == ('POST', '/decision'):
            return 200, asdict(cues.apply_correction(data))
        if route == ('GET', '/decision'):
            object_fields(data, 'correction_id')
            correction_id = label(data['correction_id'], 'correction_id')
            decision = cues.lookup_correction(correction_id)
            if decision is None:
                raise Problem(404, 'unknown_correction', correction_id=correction_id)
            return 200, asdict(decision)
        raise Problem(404, 'unknown_route')


def initialize(database):
    runs = GlyphRunStore(database)
    cues = CueStore(database, runs)
    inbox = ProjectionInbox(database, cues)
    records = AirRecordStore(database)
    for store in (inbox, cues, records, runs):
        store.initialize()
    return inbox, cues, records, runs


def serve(database, port=0, *, clock=None):
    stores = initialize(database)
    return bind(ProjectionHandler, port,
                services=(*stores, clock if clock is not None else LocalClock()))


def main():
    parser = argparse.ArgumentParser(description='Bilingual subtitle projection service')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    init.add_argument('--db', required=True)
    run = commands.add_parser('serve')
    run.add_argument('--db', required=True)
    run.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    if args.command == 'init':
        initialize(args.db)
    else:
        with serve(args.db, args.port) as server:
            server.serve_forever()


if __name__ == '__main__':
    main()
