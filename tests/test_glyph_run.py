import unittest
from http.client import RemoteDisconnected

from glyph_lab import Relay, Wire
from local_service import bind, call, running
from tests.support import House, cue


PILOT_KEYS = {'show_id', 'manifest_id', 'cue_id', 'language',
              'screen', 'version', 'text', 'aired_at'}


def pilot_cues():
    # Both languages of P render 「老」 so the two screens share one cell.
    return [cue('P', 8, ('老', '老')), cue('C', 10, ('甲', 'A'))]


def pilot_lanes():
    return {'zh': {'offset': 0, 'screen': 'left', 'duration': 2},
            'en': {'offset': 0, 'screen': 'right', 'duration': 2}}


def prepare_pilot(house, *, cues=None, setup=None, show='S'):
    revision = house.prepare(pilot_cues() if cues is None else cues)
    house.rehearse(revision, show=show, setup=pilot_lanes() if setup is None else setup)
    return house.preload(show)


class GlyphRunTests(unittest.TestCase):
    def test_enable_returns_manifest_identity_and_is_idempotent(self):
        house = House(self)
        receipt = prepare_pilot(house)
        run = house.glyph_run(2)
        self.assertEqual({'show_id': 'S', 'manifest_id': receipt['manifest_id'], 'slots': 2}, run)
        self.assertEqual(run, house.glyph_run(2))
        house.advance(8)
        # Same parameters keep replaying the original pilot settings after airing.
        self.assertEqual(run, house.glyph_run(2))

    def test_enable_validation_and_lifecycle_guards(self):
        house = House(self)
        prepare_pilot(house)
        self.assertEqual('invalid_fields',
                         house.project(400, 'POST', '/glyph-run', {'show_id': 'S'})['error'])
        self.assertEqual('invalid_integer', house.glyph_run('2', expected=400)['error'])
        self.assertEqual('invalid_slots', house.glyph_run(0, expected=400)['error'])
        self.assertEqual('invalid_slots', house.glyph_run(-1, expected=400)['error'])
        self.assertEqual('unknown_show', house.glyph_run(2, show='MISSING', expected=404)['error'])
        # Enable first; a later parameter change is rejected without altering the pool.
        self.assertEqual(2, house.glyph_run(2)['slots'])
        self.assertEqual('glyph_run_parameter_mismatch', house.glyph_run(3, expected=409)['error'])
        self.assertEqual(2, house.glyph_run(2)['slots'])

    def test_pilot_rejects_new_corrections_and_keeps_original_text(self):
        house = House(self)
        prepare_pilot(house)
        house.glyph_run(2)
        self.assertEqual('glyph_run_correction_rejected', house.correction(expected=409)['error'])
        result = house.advance(10, expected=202)
        self.assertEqual(['V1'] * len(result['records']), [row['version'] for row in result['records']])
        self.assertEqual([('P', 'zh'), ('P', 'en')],
                         [(row['cue_id'], row['language']) for row in result['records']])
        self.assertEqual([('C', 'zh'), ('C', 'en')],
                         [(row['cue_id'], row['language']) for row in result['pending']])
        # Replaying the same correction id after the rejection is still refused.
        self.assertEqual('glyph_run_correction_rejected', house.correction(expected=409)['error'])
        # The editorial receipt stays pending because the screen never accepts a pilot edit;
        # a desk restart and verdict query preserve that state without changing the board.
        house.restart_desk()
        self.assertEqual('glyph_run_correction_rejected', house.correction(expected=409)['error'])
        self.assertEqual('pending', house.verdict(expected=202)['status'])
        # The fixed original text, not any replacement, reaches the screen once the
        # previous frames finish; the pending C frames remain listed until then.
        blocked = house.advance(11, expected=202)
        self.assertEqual([], blocked['records'])
        later = house.advance(12)
        self.assertIn(('C', 'zh', '甲'),
                      [(row['cue_id'], row['language'], row['text']) for row in later['records']])
        self.assertEqual({'V1'}, {row['version'] for row in later['records']})

    def test_single_screen_show_is_rejected_but_keeps_ordinary_playout(self):
        house = House(self)
        # One cue, both lanes on the same fixed screen, adjacent non-overlapping windows.
        house.prepare([cue('C', 10, ('甲', 'A'))])
        setup = {'zh': {'offset': 0, 'screen': 'left', 'duration': 2},
                 'en': {'offset': 2, 'screen': 'left', 'duration': 2}}
        revision = house.approve()
        house.rehearse(revision, setup=setup)
        house.preload()
        self.assertEqual('not_dual_screen', house.glyph_run(2, expected=409)['error'])
        ordinary = house.advance(10)
        self.assertEqual([('zh', 10, revision, '甲')],
                         [(row['language'], row['aired_at'], row['version'], row['text'])
                          for row in ordinary['records']])

    def test_frame_over_capacity_is_rejected_and_show_unchanged(self):
        house = House(self)
        prepare_pilot(house, cues=[cue('P', 8, ('老', 'AB'))])
        self.assertEqual('frame_exceeds_capacity', house.glyph_run(1, expected=409)['error'])
        self.assertEqual(2, house.glyph_run(2)['slots'])
        # A failed retry never alters the fixed pool size.
        self.assertEqual('glyph_run_parameter_mismatch', house.glyph_run(1, expected=409)['error'])
        result = house.advance(10, expected=202)
        self.assertEqual([('P', 'zh')], [(row['cue_id'], row['language']) for row in result['records']])
        self.assertEqual([('P', 'en')], [(row['cue_id'], row['language']) for row in result['pending']])
        # The held-back frame airs once its cue is still due and the second cell is free.
        later = house.advance(12)
        self.assertEqual([('P', 'en', 'AB', 12)],
                         [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                          for row in later['records']])
        self.assertTrue(house.read()['complete'])

    def test_accepted_correction_and_first_airing_block_enablement(self):
        house = House(self)
        prepare_pilot(house)
        house.correction()
        self.assertEqual('correction_exists', house.glyph_run(2, expected=409)['error'])

        other = House(self)
        prepare_pilot(other)
        other.advance(10)
        self.assertEqual('show_already_aired', other.glyph_run(2, expected=409)['error'])

    def test_same_character_shares_one_cell_across_screens(self):
        house = House(self)
        prepare_pilot(house)
        self.assertEqual(1, house.glyph_run(1)['slots'])
        result = house.advance(8)
        self.assertEqual([('P', 'zh', 'left', '老'), ('P', 'en', 'right', '老')],
                         [(row['cue_id'], row['language'], row['screen'], row['text'])
                          for row in result['records']])
        self.assertEqual([], result['pending'])
        for row in result['records']:
            self.assertEqual(PILOT_KEYS, set(row))

    def test_readback_lists_unverified_language_as_missing_and_is_read_only(self):
        house = House(self)
        # The Chinese frame needs both cells at second 8, so the same-second English
        # frame cannot be served until the Chinese one finishes.
        prepare_pilot(house, cues=[cue('P', 8, ('甲乙', 'A')), cue('C', 12, ('丙', 'B'))])
        house.glyph_run(2)
        result = house.advance(8, expected=202)
        self.assertEqual([('P', 'zh')], [(row['cue_id'], row['language']) for row in result['records']])
        self.assertEqual([('P', 'en')], [(row['cue_id'], row['language']) for row in result['pending']])
        readback = house.read()
        self.assertFalse(readback['complete'])
        cue_p = next(item for item in readback['cues'] if item['cue_id'] == 'P')
        self.assertEqual(['en'], cue_p['missing'])
        # Readback never advances the board or verifies the pending output.
        again = house.advance(9, expected=202)
        self.assertEqual([('P', 'en')],
                         [(row['cue_id'], row['language']) for row in again['pending']])
        self.assertEqual([], again['records'])
        # At the exact ending second the cells are released; the overdue frame airs.
        tenth = house.advance(10)
        self.assertEqual([('P', 'en', 'A', 10)],
                         [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                          for row in tenth['records']])
        self.assertEqual([], tenth['pending'])
        self.assertEqual([], house.read(cue_id='P')['cues'][0]['missing'])

    def test_repeated_advance_never_replays_a_frame(self):
        house = House(self)
        prepare_pilot(house)
        house.glyph_run(2)
        house.advance(8)
        self.assertEqual([], house.advance(9)['records'])
        self.assertEqual([], house.advance(9)['pending'])
        shown = house.advance(10)['records']
        self.assertEqual([('C', 'zh'), ('C', 'en')],
                         [(row['cue_id'], row['language']) for row in shown])
        self.assertEqual([], house.advance(11)['records'])
        self.assertEqual(4, len(house.read()['records']))
        # Readback is read-only and never advances the board.
        self.assertEqual(4, len(house.read()['records']))

    def test_restart_preserves_board_and_verifies_the_single_event(self):
        house = House(self)
        prepare_pilot(house, cues=[cue('P', 8, ('甲乙', 'A')), cue('C', 12, ('丙', 'B'))])
        house.glyph_run(2)
        first = house.advance(8, expected=202)['records']
        house.restart_screen()
        self.assertEqual(first, house.read(cue_id='P')['records'])
        house.advance(9, expected=202)
        house.restart_screen()
        cue_p = next(item for item in house.read()['cues'] if item['cue_id'] == 'P')
        self.assertEqual(['en'], cue_p['missing'])
        recovered = house.advance(10)['records']
        self.assertEqual([('P', 'en', 'A', 10)],
                         [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                          for row in recovered])
        self.assertEqual([], house.advance(11)['records'])
        self.assertEqual([('C', 'zh'), ('C', 'en')],
                         [(row['cue_id'], row['language']) for row in house.advance(12)['records']])
        self.assertTrue(house.read()['complete'])

    def test_capacity_contention_waits_until_cells_are_free(self):
        house = House(self)
        setup = {'zh': {'offset': 0, 'screen': 'left', 'duration': 2},
                 'en': {'offset': 1, 'screen': 'right', 'duration': 2}}
        prepare_pilot(house, cues=[cue('P', 9, ('甲乙', 'A'))], setup=setup)
        house.glyph_run(2)
        ninth = house.advance(9)
        self.assertEqual([('P', 'zh', '甲乙', 9)],
                         [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                          for row in ninth['records']])
        # The right frame cannot be served while both cells hold the visible left text.
        tenth = house.advance(10, expected=202)
        self.assertEqual([], tenth['records'])
        self.assertEqual([('P', 'en')], [(row['cue_id'], row['language']) for row in tenth['pending']])
        # At the exact ending second the left cells are released and the frame airs once.
        eleventh = house.advance(11)
        self.assertEqual([('P', 'en', 'A', 11)],
                         [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                          for row in eleventh['records']])
        self.assertEqual([], eleventh['pending'])
        self.assertEqual([], house.advance(12)['records'])
        self.assertTrue(house.read()['complete'])
    def test_held_request_redelivers_original_output_once_and_recovers_after_loss(self):
        house = House(self)
        # The Chinese P frame occupies both cells; the held first walk lands at second 9.
        prepare_pilot(house, cues=[cue('P', 8, ('甲乙', 'A')), cue('C', 10, ('丙', 'B'))])
        house.glyph_run(2)
        held_calls = []

        def hold(delivery):
            if delivery.method == 'POST' and delivery.path == '/advance' and len(held_calls) < 1:
                held_calls.append(delivery)
                return True
            return False

        wire = Wire(house.target, hold=hold)
        with running(bind(Relay, 0, wire=wire)) as relay:
            house.second = 8
            status, _ = call(relay, 'POST', '/advance', {'show_id': 'S'})
            self.assertEqual(503, status)
            delayed = wire.take()
            self.assertEqual(1, len(delayed))
            # The held walk reaches the screen at the actual second 9: only the Chinese
            # frame fits; the English one is already due but cannot be supplied yet.
            house.second = 9
            status, body = delayed[0].send(house.target)
            self.assertEqual(202, status)
            self.assertEqual([('P', 'zh')], [(row['cue_id'], row['language']) for row in body['records']])
            self.assertEqual([('P', 'en')], [(row['cue_id'], row['language']) for row in body['pending']])
            # Re-delivering the stranded original request must not display anything again.
            status, replay = delayed[0].send(house.target)
            self.assertEqual(202, status)
            self.assertEqual([], replay['records'])
            self.assertEqual([('P', 'en')], [(row['cue_id'], row['language']) for row in replay['pending']])

            house.second = 10
            status, body = call(relay, 'POST', '/advance', {'show_id': 'S'})
            self.assertEqual(202, status)
            self.assertEqual([], body['records'])
            self.assertEqual([('P', 'en'), ('C', 'zh'), ('C', 'en')],
                             [(row['cue_id'], row['language']) for row in body['pending']])

            house.second = 11
            status, body = call(relay, 'POST', '/advance', {'show_id': 'S'})
            self.assertEqual(202, status)
            self.assertEqual([('P', 'en', 'A', 11), ('C', 'zh', '丙', 11)],
                             [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                              for row in body['records']])
            self.assertEqual([('C', 'en')],
                             [(row['cue_id'], row['language']) for row in body['pending']])
            cue_p = next(item for item in house.read()['cues'] if item['cue_id'] == 'P')
            self.assertEqual([], cue_p['missing'])

            # Lose the response of the committed second-13 display.
            wire.lose = lambda delivery, status, body: delivery.path == '/advance'
            house.second = 13
            with self.assertRaises(RemoteDisconnected):
                call(relay, 'POST', '/advance', {'show_id': 'S'})
            wire.lose = None
        # The projection committed before the lost answer; reconciliation finds the records.
        self.assertTrue(house.read()['complete'])
        c_records = next(item for item in house.read()['cues'] if item['cue_id'] == 'C')['records']
        self.assertEqual([('C', 'zh', '丙', 11), ('C', 'en', 'B', 13)],
                         [(row['cue_id'], row['language'], row['text'], row['aired_at'])
                          for row in c_records])
        self.assertEqual([], house.advance(13)['records'])
        house.restart_screen()
        self.assertTrue(house.read()['complete'])
        self.assertEqual(4, len(house.read()['records']))

    def test_unknown_show_on_pilot_routes(self):
        house = House(self)
        self.assertEqual('unknown_show', house.advance(8, show='GONE', expected=404)['error'])
        self.assertEqual('unknown_show', house.read('GONE', expected=404)['error'])

    def test_pilot_and_ordinary_shows_coexist_in_one_database(self):
        house = House(self)
        setup = {'zh': {'offset': 0, 'screen': 'left', 'duration': 2},
                 'en': {'offset': 2, 'screen': 'right', 'duration': 2}}
        revision = house.prepare([cue('C', 10, ('甲', 'A'))])
        house.rehearse(revision, show='S', setup=setup)
        house.preload('S')
        house.glyph_run(2, show='S')
        house.rehearse(revision, show='T', setup=setup)
        house.preload('T')
        # The ordinary show still accepts and plays an approved correction.
        ordinary = house.correction(correction_id='QT', show='T', texts=('乙', 'B'))
        self.assertEqual(('accepted', 'V2'), (ordinary['status'], ordinary['version']))
        # The pilot show rejects new corrections and keeps the fixed original.
        self.assertEqual('glyph_run_correction_rejected',
                         house.correction(correction_id='QS', show='S', texts=('乙', 'B'),
                                          expected=409)['error'])
        t_records = house.advance(10, 'T')['records']
        self.assertEqual([('zh', 'V2', '乙')],
                         [(row['language'], row['version'], row['text']) for row in t_records])
        s_records = house.advance(10, 'S')['records']
        self.assertEqual([('zh', 'V1', '甲')],
                         [(row['language'], row['version'], row['text']) for row in s_records])
        # The ordinary verdict is still queryable and replayable.
        self.assertEqual('accepted', house.verdict('QT')['status'])
        # Ordinary records keep the original shape; pilot records carry screen + manifest.
        ordinary_keys = set(house.read('T')['records'][0])
        self.assertEqual({'show_id', 'cue_id', 'language', 'aired_at', 'version', 'text'},
                         ordinary_keys)
        pilot_keys = set(house.read('S')['records'][0])
        self.assertEqual(PILOT_KEYS, pilot_keys)


if __name__ == '__main__':
    unittest.main()
