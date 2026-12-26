from collections.abc import Iterable
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.database.models import AnswerSheet
from app.utils import storage as s3


ANSWERSHEET_EXTENSION = "webp"
ANSWERSHEET_MIME = "image/webp"


def answersheet_key(exam_id: str, subject_id: str, student_id: str) -> str:
    return f"answersheet/{exam_id}/{subject_id}/{student_id}.{ANSWERSHEET_EXTENSION}"


def answersheet_cache_path(exam_id: str, subject_id: str, student_id: str) -> Path:
    cache_dir = Path(__file__).parents[4] / "cache"
    return cache_dir / f"answersheet_{exam_id}_{subject_id}_{student_id}.{ANSWERSHEET_EXTENSION}"


def cached_answersheets(
    session: Session, exam_id: str, student_id: str, school_id: str, subject_ids: Iterable[str],
) -> dict[str, str]:
    """按科目返回已登记的对象键或本地文件路径。读取时不请求 S3。"""
    ids = set(subject_ids)
    if not ids:
        return {}
    if not s3.is_enabled():
        paths = {sid: answersheet_cache_path(exam_id, sid, student_id) for sid in ids}
        return {sid: str(path) for sid, path in paths.items() if path.is_file()}

    stmt = select(AnswerSheet.subject_id, AnswerSheet.storage_key).where(
        AnswerSheet.exam_id == exam_id,
        AnswerSheet.student_id == student_id,
        AnswerSheet.school_id == school_id,
        AnswerSheet.subject_id.in_(ids),
    )
    return dict(session.execute(stmt).all())


def record_answersheet(
    session: Session, exam_id: str, subject_id: str, student_id: str, school_id: str, size: int,
) -> None:
    """同一科目可能被重复生成，刷新和补录共用同一条记录。"""
    values = {
        "storage_key": answersheet_key(exam_id, subject_id, student_id),
        "file_size": size,
        "created_at": datetime.utcnow(),
    }
    stmt = insert(AnswerSheet).values(
        exam_id=exam_id, subject_id=subject_id, student_id=student_id, school_id=school_id, **values,
    ).on_conflict_do_update(
        index_elements=["exam_id", "student_id", "school_id", "subject_id"],
        set_=values,
    )
    session.execute(stmt)
    session.commit()


def save_answersheet_image(
    image: Image.Image,
    exam_id: str,
    subject_id: str,
    student_id: str,
) -> int:
    if s3.is_enabled():
        buffer = BytesIO()
        image.save(buffer, format="WEBP", quality=85, method=4)
        data = buffer.getvalue()
        s3.upload_bytes(
            answersheet_key(exam_id, subject_id, student_id),
            data,
            content_type=ANSWERSHEET_MIME,
        )
        return len(data)

    file_path = answersheet_cache_path(exam_id, subject_id, student_id)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    # 同目录写完再替换，编码失败时保留原有缓存。
    temp = NamedTemporaryFile(dir=file_path.parent, delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            image.save(temp, format="WEBP", quality=85, method=4)
            size = temp.tell()
        temp_path.replace(file_path)
        return size
    finally:
        temp_path.unlink(missing_ok=True)
