from typing import Any

from loguru import logger
from sqlalchemy.orm import Session

from app.models.teacher import login_teacher_session
from app.utils import storage as s3
from app.utils.answersheet_storage import (
    answersheet_key, cached_answersheets, record_answersheet, save_answersheet_image,
)
from task_worker.handlers.exam import get_teacher
from task_worker.repository import update_task_progress


def generate_answersheets_handler(
    session: Session,
    task_id: int,
    user_id: int,
    parameters: dict[str, Any],
):
    """同一任务逐科处理，已保存的图片和记录不随下一科的异常回滚。"""
    exam_id = parameters["exam_id"]
    student_id = parameters["student_id"]
    school_id = parameters["school_id"]
    subjects = parameters["subjects"]
    force_refresh = parameters.get("force_refresh", False)
    if not exam_id or not student_id or not school_id or not subjects:
        raise ValueError("批量答题卡任务参数不完整")

    remote = s3.is_enabled()
    cached = {}
    if not force_refresh:
        cached = cached_answersheets(
            session, exam_id, student_id, school_id, (s["subject_id"] for s in subjects),
        )
        session.commit()  # 在外部请求前释放查询事务

    teacher = None
    total = len(subjects)
    counts = {"success": 0, "cached": 0, "failed": 0}
    items = []

    for index, subject in enumerate(subjects, start=1):
        subject_id = subject["subject_id"]
        item = {"subject_id": subject_id, "subject_name": subject["subject_name"]}
        preparing_teacher = False
        try:
            status = "cached"
            if subject_id not in cached:
                # 兼容部署前已存在的 WebP 和上传后登记失败的对象。
                size = None
                if remote and not force_refresh:
                    size = s3.object_size(answersheet_key(exam_id, subject_id, student_id))
                if not size:
                    if teacher is None:
                        # 所有科目共用一次登录。缓存全部命中时无需登录。
                        preparing_teacher = True
                        cookie = get_teacher(session, exam_id, school_id=school_id).cookie
                        session.commit()
                        teacher = login_teacher_session(cookie)
                        preparing_teacher = False
                    with teacher.process_answersheet(subject_id, student_id) as image:
                        size = save_answersheet_image(image, exam_id, subject_id, student_id)
                    status = "success"
                if remote:
                    record_answersheet(session, exam_id, subject_id, student_id, school_id, size)
        except Exception as exc:
            session.rollback()
            if preparing_teacher:
                raise
            status = "failed"
            item["message"] = "获取答题卡失败"
            logger.warning("Answer sheet task {} subject {} failed: {}", task_id, subject_id, type(exc).__name__)

        counts[status] += 1
        items.append({**item, "status": status})
        message = f"已处理 {index}/{total} 科"
        if index == total:
            message = f"新生成 {counts['success']} 科，已缓存 {counts['cached']} 科，失败 {counts['failed']} 科"
        update_task_progress(task_id, index * 100 // total, message)

    outcome = "success"
    if counts["failed"]:
        outcome = "failed" if counts["failed"] == total else "partial"
    return {"outcome": outcome, "total": total, **counts, "items": items}
