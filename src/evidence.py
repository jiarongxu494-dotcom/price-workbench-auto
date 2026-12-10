"""Read only capture images belonging to a stored snapshot; never accept paths."""
from io import BytesIO
from pathlib import Path
import json
import re


def snapshot_image_path(engine, snapshot_id):
    if not isinstance(snapshot_id, str) or not re.fullmatch(r'[a-f0-9]{64}', snapshot_id):
        raise ValueError('抓取快照编号无效。')
    with engine.db.connect() as connection:
        found = connection.execute('SELECT payload FROM auto_snapshots WHERE id=?', (snapshot_id,)).fetchone()
        if not found:
            raise ValueError('没有找到这条抓取快照。')
        row = json.loads(found[0])
        job_id = row.get('snapshotJobId')
        if not job_id:
            job = connection.execute("SELECT id FROM auto_jobs WHERE json_extract(payload,'$.observation.asin')=? AND json_extract(payload,'$.observation.sourceTime')=? AND json_extract(payload,'$.observation.source')=? LIMIT 1",
                                     (row['asin'], row['sourceTime'], row.get('source', ''))).fetchone()
            job_id = job[0] if job else None
    if not isinstance(job_id, str) or not re.fullmatch(r'[a-f0-9]{32}', job_id):
        return None
    folder = Path(engine.jobs_dir).resolve()
    image = (folder / job_id / ('failed.png' if row.get('captureStatus') == 'failed' else 'amazon.png')).resolve()
    if not image.is_relative_to(folder) or not image.is_file() or image.stat().st_size > 10 * 1024 * 1024:
        return None
    return image


def snapshot_image(engine, snapshot_id, thumbnail=True):
    image = snapshot_image_path(engine, snapshot_id)
    if not image:
        raise ValueError('这条历史记录没有保存截图。')
    if not thumbnail:
        return image.read_bytes(), 'image/png'
    from PIL import Image
    with Image.open(image) as picture:
        picture.thumbnail((176, 118))
        output = BytesIO()
        picture.convert('RGB').save(output, format='JPEG', quality=77)
    return output.getvalue(), 'image/jpeg'
