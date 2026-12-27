"""Migrate Open WebUI model references without rewriting chat text."""
import argparse
import json
import os
import sqlite3
from pathlib import Path


OLD = 'huihui_ai/Qwen3.8-abliterated:latest'
NEW = 'DavidAU/Qwen3.8-27B-Turbo-Fable-Cold-Fusion:iq4_xs'
DISPLAY = 'DavidAU Qwen3.8 27B Turbo Fable Cold Fusion (IQ4_XS)'


def migrate(db, old, new, display):
    if db.execute('SELECT COUNT(*) FROM model WHERE id = ?', (old,)).fetchone()[0] != 1:
        raise RuntimeError('Expected one existing Open WebUI model record')
    if db.execute('SELECT 1 FROM model WHERE id = ?', (new,)).fetchone():
        raise RuntimeError('The new Open WebUI model ID already exists')
    counts = {
        'model': db.execute('UPDATE model SET id = ?, name = ? WHERE id = ?', (new, display, old)).rowcount,
        'base_models': db.execute('UPDATE model SET base_model_id = ? WHERE base_model_id = ?', (new, old)).rowcount,
        'grants': db.execute("UPDATE access_grant SET resource_id = ? WHERE resource_type = 'model' AND resource_id = ?",
                             (new, old)).rowcount,
        'message_models': db.execute('UPDATE chat_message SET model_id = ? WHERE model_id = ?', (new, old)).rowcount,
    }
    for table, column in (('chat', 'chat'), ('chat_message', 'data')):
        rows = db.execute(f'SELECT id, {column} FROM {table} WHERE instr({column}, ?) > 0', (old,)).fetchall()
        updated = 0
        for row_id, raw in rows:
            document = json.loads(raw)
            if not isinstance(document, dict):
                continue
            changed = False
            if isinstance(document.get('models'), list) and old in document['models']:
                document['models'] = [new if model == old else model for model in document['models']]
                changed = True
            if table == 'chat_message' and document.get('modelName') == old:
                document['modelName'] = display
                changed = True
            if changed:
                db.execute(f'UPDATE {table} SET {column} = ? WHERE id = ?', (json.dumps(document), row_id))
                updated += 1
        counts[table] = updated
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--database', type=Path, default=Path('/app/backend/data/webui.db'))
    args = parser.parse_args()
    database = args.database
    with sqlite3.connect(f'file:{database}?mode=rw', uri=True, timeout=20) as db:
        if args.apply:
            backup = database.with_name('webui.before-davidau-model-id.db')
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            with sqlite3.connect(backup) as snapshot:
                db.backup(snapshot)
        db.execute('BEGIN IMMEDIATE')
        counts = migrate(db, OLD, NEW, DISPLAY)
        if not args.apply:
            db.rollback()
        print(json.dumps(counts))
