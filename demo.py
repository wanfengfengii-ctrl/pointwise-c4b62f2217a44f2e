import json
from pathlib import Path
from tempfile import TemporaryDirectory

from editorial.http import serve as serve_editorial
from local_service import call, running
from projection.http import serve as serve_projection
from projection.timing import LocalClock


def expect(expected_status, base, method, path, data=None):
    status, result = call(base, method, path, data)
    if status != expected_status:
        raise RuntimeError(f'{method} {path} returned {status}: {result}')
    return result


def pilot_demo(desk, screen, second_ref):
    """Exercise the shared glyph-cell pilot over real HTTP, including a held
    request redelivered with its original content and a lost committed answer."""
    from glyph_lab import Relay, Wire
    from local_service import bind, running
    from threading import Event

    cues = [
        {'cue_id': 'P', 'second': 8, 'zh': '老', 'en': '老'},
        {'cue_id': 'C', 'second': 10, 'zh': '甲', 'en': 'A'},
    ]
    expect(200, desk, 'POST', '/draft', {'script_id': 'pilot', 'cues': cues})
    revision = expect(200, desk, 'POST', '/approve', {'script_id': 'pilot'})['revision']
    lanes = {'zh': {'offset': 0, 'screen': 'left', 'duration': 2},
             'en': {'offset': 0, 'screen': 'right', 'duration': 2}}
    expect(200, desk, 'POST', '/rehearse',
           {'show_id': 'G', 'revision': revision, 'start': 0, 'lanes': lanes})
    receipt = expect(200, desk, 'POST', '/preload', {'show_id': 'G'})
    run = expect(200, screen, 'POST', '/glyph-run', {'show_id': 'G', 'slots': 2})
    if run['manifest_id'] != receipt['manifest_id'] or run['slots'] != 2:
        raise RuntimeError(f'Unexpected glyph run: {run}')
    # A pilot rejects any new correction while keeping the fixed original text.
    rejected = expect(409, desk, 'POST', '/correct',
                      {'show_id': 'G', 'cue_id': 'C', 'correction_id': 'R',
                       'zh': '替换', 'en': 'SWAP'})
    if rejected['error'] != 'glyph_run_correction_rejected':
        raise RuntimeError(f'Pilot correction not rejected: {rejected}')

    held = Event()

    def hold(delivery):
        if delivery.method == 'POST' and delivery.path == '/advance' and not held.is_set():
            held.set()
            return True
        return False

    wire = Wire(screen, hold=hold)
    second_ref[0] = 8
    with running(bind(Relay, 0, wire=wire)) as relay:
        status, _ = call(relay, 'POST', '/advance', {'show_id': 'G'})
        if status != 503:
            raise RuntimeError(f'expected the first walk to be held, got {status}')
        packet = wire.take()[0]
        # Redeliver the stranded original request at the actual second 9.
        second_ref[0] = 9
        status, body = packet.send(screen)
        if status != 200 or [(r['cue_id'], r['language']) for r in body['records']] != \
                [('P', 'zh'), ('P', 'en')] or body['pending']:
            raise RuntimeError(f'unexpected held redelivery: {status} {body}')
        # Re-sending the same original output must not display anything again.
        replay = packet.send(screen)[1]
        if replay['records']:
            raise RuntimeError('stranded request displayed a second time')

        second_ref[0] = 10
        status, body = call(relay, 'POST', '/advance', {'show_id': 'G'})
        if status != 202 or body['records'] or \
                body['pending'] != [{'cue_id': 'C', 'language': 'zh'}, {'cue_id': 'C', 'language': 'en'}]:
            raise RuntimeError(f'unexpected second-10 walk: {status} {body}')

        # At second 11 the previous frames finish exactly; both C frames now fit.
        # Lose the answer of the committed second-11 reconciliation display.
        wire.lose = lambda delivery, status, body: delivery.path == '/advance'
        second_ref[0] = 11
        try:
            call(relay, 'POST', '/advance', {'show_id': 'G'})
        except OSError:
            pass
        wire.lose = None

    closing = expect(200, screen, 'GET', '/readback?show_id=G')
    aired = [(row['cue_id'], row['language'], row['screen'], row['text'], row['aired_at'])
             for row in closing['records']]
    expected_rows = [
        ('P', 'zh', 'left', '老', 9), ('P', 'en', 'right', '老', 9),
        ('C', 'zh', 'left', '甲', 11), ('C', 'en', 'right', 'A', 11),
    ]
    if aired != expected_rows or not closing['complete']:
        raise RuntimeError(f'pilot reconciliation mismatch: {aired} {closing}')
    # A replay after the lost answer adds no further raw display event.
    if expect(200, screen, 'POST', '/advance', {'show_id': 'G'})['records']:
        raise RuntimeError('replayed walk created duplicate display')
    print(json.dumps({'glyph_run': run, 'pilot_readback': closing}, ensure_ascii=False))
    print('POINTWISE_SCENARIO ' + json.dumps({
        'case_id': 'v7', 'input': {'show_id': 'G', 'slots': 2},
        'expected': expected_rows, 'actual': aired,
        'code_paths': ['projection/glyph_run.py', 'glyph_lab.py', 'projection/http.py',
                       'airlog/queries.py'],
        'oracle': '两格双屏同字共格；滞留请求原样重投只显一次，丢答后按原执复核且不补显。',
    }, ensure_ascii=False))


def main():
    with TemporaryDirectory(prefix='subtitle-demo-') as directory:
        root = Path(directory)
        clock_second = [0]
        with running(serve_projection(root / 'screen.sqlite',
                                      clock=LocalClock(lambda: clock_second[0]))) as screen:
            with running(serve_editorial(root / 'desk.sqlite', screen, sample=True)) as desk:
                revision = expect(200, desk, 'POST', '/approve', {'script_id': 'weekend'})['revision']
                manifest = expect(200, desk, 'POST', '/rehearse', {
                    'show_id': 'S', 'revision': revision, 'start': 0,
                    'lanes': {'zh': {'offset': 0, 'screen': 'left', 'duration': 2},
                              'en': {'offset': 2, 'screen': 'right', 'duration': 2}},
                })
                expect(200, desk, 'POST', '/preload', {'show_id': 'S'})
                clock_second[0] = 9
                correction = {'show_id': 'S', 'cue_id': 'C', 'correction_id': 'Q',
                              'zh': '请就座', 'en': 'Please take your seat'}
                receipt = expect(200, desk, 'POST', '/correct', correction)
                for clock_second[0] in (10, 12, 20, 22):
                    expect(200, screen, 'POST', '/advance', {'show_id': 'S'})
                readback = expect(200, screen, 'GET', '/readback?show_id=S&cue_id=C')
                closing = expect(200, screen, 'GET', '/readback?show_id=S')
                actual = [[row[key] for key in ('language', 'aired_at', 'version', 'text')]
                          for row in readback['records']]
                expected = [['zh', 10, 'V2', '请就座'], ['en', 12, 'V2', 'Please take your seat']]
                scheduled = [(row['cue_id'], row['language'], row['at']) for row in manifest['outputs']]
                if scheduled != [('C', 'zh', 10), ('C', 'en', 12), ('D', 'zh', 20), ('D', 'en', 22)]:
                    raise RuntimeError(f'Unexpected rehearsal: {scheduled}')
                if receipt['status'] != 'accepted' or actual != expected or not closing['complete']:
                    raise RuntimeError(f'Unexpected playout: {receipt}, {closing}')
                print(json.dumps({'rehearsal': manifest, 'correction': receipt, 'readback': closing}, ensure_ascii=False))
                scenario = {
                    'case_id': 'v6', 'input': {'correction': correction, 'second': 9, 'scheduled': scheduled},
                    'expected': 'accepted', 'actual': receipt['status'],
                    'downstream_expected': expected, 'downstream_actual': actual,
                    'code_paths': ['editorial/reconcile.py', 'projection/cues.py', 'projection/output.py', 'airlog/queries.py'],
                    'oracle': '样例 C 在第 10 秒，英文偏移 2 秒。第 9 秒获准后原时点不变，两路手工核对替换正文。',
                }
                print('POINTWISE_SCENARIO ' + json.dumps(scenario, ensure_ascii=False))
                pilot_demo(desk, screen, clock_second)


if __name__ == '__main__':
    main()
