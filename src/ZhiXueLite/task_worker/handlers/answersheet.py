from typing import Any

from loguru import logger
from sqlalchemy.orm import Session

from app.models.teacher import login_teacher_session
from app.utils import storage as s3
from app.utils.answersheet_storage import (
    answersheet_key, cached_answersheets, record_answersheet, save_answersheet_image,
)
from task_worker.handlers.exam import get_teacher, sync_teacher_session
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

    total = len(subjects)
    counts = {"success": 0, "cached": 0, "failed": 0}
    items = [{"subject_id": s["subject_id"], "subject_name": s["subject_name"]} for s in subjects]
    pending = []

    def finish(item: dict[str, str], status: str, error: Exception | None = None) -> None:
        if error is not None:
            session.rollback()
            item["message"] = "获取答题卡失败"
            logger.warning("Answer sheet task {} subject {} failed: {}", task_id, item["subject_id"], type(error).__name__)
        item["status"] = status
        counts[status] += 1
        done = sum(counts.values())
        message = f"已处理 {done}/{total} 科"
        if done == total:
            message = f"新生成 {counts['success']} 科，已缓存 {counts['cached']} 科，失败 {counts['failed']} 科"
        update_task_progress(task_id, done * 100 // total, message)

    # 先补录所有旧对象，避免教师登录失败阻断后续科目。结果保留原始顺序。
    for item in items:
        subject_id = item["subject_id"]
        if subject_id in cached:
            finish(item, "cached")
            continue
        if not remote or force_refresh:
            pending.append(item)
            continue
        try:
            size = s3.object_size(answersheet_key(exam_id, subject_id, student_id))
            if not size:
                pending.append(item)
                continue
            record_answersheet(session, exam_id, subject_id, student_id, school_id, size)
        except Exception as exc:
            finish(item, "failed", exc)
        else:
            finish(item, "cached")

    if pending:
        account = get_teacher(session, exam_id, school_id=school_id)
        cookie = account.cookie
        session.commit()
        teacher = login_teacher_session(cookie)
        sync_teacher_session(session, account, teacher)
        session.commit()  # 单科失败回滚时保留已刷新的登录状态

        for item in pending:
            subject_id = item["subject_id"]
            previous_cookie = teacher.get_cookie()
            try:
                with teacher.process_answersheet(subject_id, student_id) as image:
                    size = save_answersheet_image(image, exam_id, subject_id, student_id)
                if remote:
                    record_answersheet(session, exam_id, subject_id, student_id, school_id, size)
            except Exception as exc:
                finish(item, "failed", exc)
            else:
                finish(item, "success")

            # 获取单科答题卡时也可能续期，即便后续绘图或上传失败。
            if teacher.get_cookie() != previous_cookie:
                sync_teacher_session(session, account, teacher)
                session.commit()

    outcome = "success"
    if counts["failed"]:
        outcome = "failed" if counts["failed"] == total else "partial"
    return {"outcome": outcome, "total": total, **counts, "items": items}
