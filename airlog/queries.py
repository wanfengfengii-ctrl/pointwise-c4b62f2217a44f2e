from dataclasses import asdict

from airlog.summary import summarize_readback
from local_service import Problem, label, transaction


def _manifest_order(manifest):
    return {(output.cue_id, output.language): index for index, output in enumerate(manifest.outputs)}


def readback(inbox, records, show_id, cue_id=None, *, runs=None, glyph_records=None):
    label(show_id, 'show_id')
    if cue_id is not None:
        label(cue_id, 'cue_id')
    with transaction(inbox.database) as connection:
        manifest = inbox.get_manifest(connection, show_id)
        if manifest is None:
            raise Problem(404, 'unknown_show', show_id=show_id)
        if cue_id is not None and not any(output.cue_id == cue_id for output in manifest.outputs):
            raise Problem(404, 'unknown_cue', show_id=show_id, cue_id=cue_id)
        pilot = runs is not None and runs.get_run(connection, show_id) is not None
        if pilot:
            aired = glyph_records.list_records(connection, show_id, cue_id)
            order = _manifest_order(manifest)
            aired = tuple(sorted(aired, key=lambda record: order[(record.cue_id, record.language)]))
        else:
            aired = records.list_records(connection, show_id, cue_id)
        cues = summarize_readback(manifest, aired, cue_id)
        return {'show_id': show_id, 'records': [asdict(record) for record in aired],
                'cues': [asdict(cue) for cue in cues], 'complete': all(cue.complete for cue in cues)}
