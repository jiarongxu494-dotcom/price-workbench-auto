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


def query_image(engine, job_id, index, thumbnail=True):
    if not isinstance(job_id, str) or not re.fullmatch(r'[a-f0-9]{32}', job_id):
        raise ValueError('中台查询编号无效。')
    if type(index) is not int or not 0 <= index < 90:
        raise ValueError('中台截图序号无效。')
    job = engine.get_job(job_id)
    images = job.get('queryEvidence', [])
    if job.get('kind') != 'import' or index >= len(images):
        raise ValueError('此查询没有保存截图。')
    name = images[index].get('file', '')
    if not isinstance(name, str) or not re.fullmatch(r'erp-range-\d{3}\.png', name):
        raise ValueError('中台截图文件无效。')
    folder = Path(engine.jobs_dir).resolve()
    image = (folder / job_id / name).resolve()
    job_folder = folder / job_id
    if not image.is_relative_to(job_folder) or not job_folder.is_relative_to(folder) or not image.is_file() or image.stat().st_size > 10 * 1024 * 1024:
        raise ValueError('中台截图不存在或无法读取。')
    if not thumbnail:
        return image.read_bytes(), 'image/png'
    from PIL import Image
    with Image.open(image) as picture:
        picture.thumbnail((176, 118))
        output = BytesIO()
        picture.convert('RGB').save(output, format='JPEG', quality=77)
    return output.getvalue(), 'image/jpeg'
