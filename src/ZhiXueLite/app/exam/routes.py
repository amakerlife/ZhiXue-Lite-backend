from io import BytesIO
from pathlib import Path
import re
from dataclasses import dataclass
from flask import Blueprint, request, jsonify, send_file
from flask_login import login_required, current_user
from functools import wraps
import os
import time
from openpyxl import Workbook
from sqlalchemy import func, select
from app.database import db
from app.exam import scoresheet
from app.database.models import (
    Exam,
    ExamSchool,
    PermissionLevel,
    PermissionType,
    School,
    Score,
    Student,
    User,
    UserExam,
    ZhiXueTeacherAccount,
)
from app.models.exceptions import FailedToGetTeacherAccountError
from app.models.teacher import login_teacher_session
from app.task.repository import create_task
from app.utils import storage as s3
from app.utils.answersheet_storage import ANSWERSHEET_EXTENSION, ANSWERSHEET_MIME, cached_answersheets
from app.utils.paginate import paginate_query
from app import limiter
from flask_limiter.util import get_remote_address

exam_bp = Blueprint("exam", __name__)


@dataclass
class ResolvedStudentContext:
    student_id: str
    school_id: str | None


def get_ip_limit():
    """基于 IP 的限制"""
    return get_remote_address()


def get_user_limit():
    """基于用户的限制"""
    if current_user.is_authenticated:
        return f"user_{current_user.id}"
    return get_remote_address()


def zhixue_account_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.zhixue:
            return jsonify({"success": False, "message": "请先绑定智学网账号"}), 401
        return f(*args, **kwargs)
    return decorated_function


def permission_required(permission_type: PermissionType, scope: str):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not has_permission(permission_type, scope):
                return jsonify({"success": False, "message": "Access Denied"}), 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def get_teacher(exam_id: str, school_id: str | None = None, user: User | None = None) -> ZhiXueTeacherAccount:
    if not school_id:
        exam = db.session.scalar(select(Exam).where(Exam.id == exam_id))
        if exam is None or len(exam.schools) > 1:
            raise FailedToGetTeacherAccountError(
                f"exam {exam_id} is multi-school exam or can not be found, school_id required")
        else:
            school_id = exam.schools[0].school_id
    if user and not school_id and user.zhixue:
        school_id = user.zhixue.school_id
    if not school_id:
        raise FailedToGetTeacherAccountError(f"teacher not found for exam_id: {exam_id}")

    teacher = db.session.scalar(select(ZhiXueTeacherAccount).where(ZhiXueTeacherAccount.school_id == school_id))
    if teacher is None:
        raise FailedToGetTeacherAccountError(f"teacher not found for school_id: {school_id}")
    return teacher


def has_permission(type: PermissionType, scope: str) -> bool:
    if scope == "self":
        return current_user.has_permission(type, PermissionLevel.SELF)
    elif scope == "school":
        return current_user.has_permission(type, PermissionLevel.SCHOOL)
    elif scope == "all":
        return current_user.has_permission(type, PermissionLevel.GLOBAL)
    else:
        return False


def _normalize_optional_arg(value: str | None) -> str | None:
    """规范化参数值"""
    return value if value else None


def _public_exam_ids_for_student(student_id: str, school_id: str):
    """
    返回「指定学校已公开且该生在该校有成绩」的考试 ID 查询语句，用于 IN 子查询

    by Claude
    """
    return (
        select(ExamSchool.exam_id)
        .join(Score, (Score.exam_id == ExamSchool.exam_id) & (Score.school_id == ExamSchool.school_id))
        .where(
            ExamSchool.is_public.is_(True) &
            (ExamSchool.school_id == school_id) &
            (Score.student_id == student_id)
        )
    )


def _student_can_access_exam(exam_id: str) -> bool:
    """SELF 级用户是否可访问该考试：有 UserExam 记录，或所属学校已公开该考试且该生在该校有成绩"""
    stmt = select(UserExam.id).where(
        (UserExam.exam_id == exam_id) &
        (UserExam.zhixue_id == current_user.zhixue_account_id)
    )
    if db.session.scalar(stmt) is not None:
        return True

    student_id = current_user.student_id
    school_id = current_user.school_id
    if student_id is None or school_id is None:
        return False
    stmt = _public_exam_ids_for_student(student_id, school_id).where(ExamSchool.exam_id == exam_id)
    return db.session.scalar(stmt) is not None


def _get_student_score_school_id(
    exam_id: str,
    student_id: str,
    school_ids: list[str] | None = None
) -> str | None:
    """返回学生在指定考试和学校范围内的成绩所属学校 ID"""
    if school_ids is not None and len(school_ids) == 0:
        return None

    stmt = (
        select(Score.school_id)
        .where((Score.exam_id == exam_id) & (Score.student_id == student_id))
        .distinct()
        .order_by(Score.school_id)
    )
    if school_ids is not None:
        stmt = stmt.where(Score.school_id.in_(school_ids))

    return db.session.scalars(stmt).first()


def _find_students_by_name(exam_id: str, student_name: str, school_ids: list[str]):
    """在指定学校范围内按姓名查找考试学生及消歧义信息"""
    if len(school_ids) == 0:
        return []

    stmt = (
        select(
            Student.id,
            Score.school_id,
            func.min(School.name).label("school_name"),
            func.min(Score.class_name).label("class_name")
        )
        .join(Score, Student.id == Score.student_id)
        .join(School, Score.school_id == School.id)
        .where(
            (Score.exam_id == exam_id) &
            (Score.school_id.in_(school_ids)) &
            (Student.name == student_name)
        )
        .group_by(Student.id, Score.school_id)
        .order_by(Score.school_id, Student.id)
    )
    return db.session.execute(stmt).all()


def _resolve_exam_student_context(
    exam: Exam,
    requested_student_id: str | None,
    requested_student_name: str | None,
    requested_school_id: str | None,
    require_school_id: bool = False
):
    """解析当前请求实际可访问的学生 ID 和学校 ID"""
    requested_student_id = _normalize_optional_arg(requested_student_id)
    requested_student_name = _normalize_optional_arg(requested_student_name)
    requested_school_id = _normalize_optional_arg(requested_school_id)
    exam_school_ids = exam.get_school_ids()

    if requested_student_id is not None and requested_student_name is not None:
        return None, (jsonify({"success": False, "message": "不可同时指定学生 ID 和姓名"}), 400)

    if current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.GLOBAL):
        search_school_ids = exam_school_ids
        if requested_school_id:
            if requested_school_id not in exam_school_ids:  # 全局权限但请求中指定的学校没有参与考试
                return None, (jsonify({"success": False, "message": "该学校未参与此次考试"}), 400)
            search_school_ids = [requested_school_id]  # 将范围缩小到指定学校
    elif current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.SCHOOL):
        # 学校权限但用户所在学校没有参与考试
        if current_user.school_id is None or current_user.school_id not in exam_school_ids:
            return None, (jsonify({"success": False, "message": "当前学校未参与此次考试"}), 403)
        search_school_ids = [str(current_user.school_id)]
    elif current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.SELF):
        if current_user.zhixue is None:
            return None, (jsonify({"success": False, "message": "请先绑定智学网账号"}), 401)
        if not _student_can_access_exam(exam.id):
            return None, (jsonify({"success": False, "message": "无权访问该考试或用户暂无该考试记录"}), 403)

        if current_user.school_id is None:
            return None, (jsonify({"success": False, "message": "请先绑定智学网账号或联系管理员分配学校"}), 400)
        return ResolvedStudentContext(student_id=current_user.student_id,
                                      school_id=current_user.school_id), None
    else:
        return None, (jsonify({"success": False, "message": "Access Denied"}), 403)

    if requested_student_name is not None:
        matches = _find_students_by_name(exam.id, requested_student_name, search_school_ids)
        if len(matches) == 0:
            return None, (jsonify({"success": False, "message": "未找到该学生"}), 404)
        if len(matches) > 1:
            details = [
                f"{student_id}（{school_name or '未知学校'}{class_name or '未知班级'}）"
                for student_id, _school_id, school_name, class_name in matches
            ]
            return None, (jsonify({"success": False, "message": f"匹配到多个学生：{', '.join(details)}"}), 400)

        student_id, school_id, _school_name, _class_name = matches[0]
        return ResolvedStudentContext(student_id=student_id, school_id=school_id), None

    # 学校或全局权限的根据 student_id 查询
    student_id = requested_student_id
    if student_id is None:
        student_id = current_user.student_id
    if student_id is None:
        return None, (jsonify({"success": False, "message": "请先绑定智学网账号或指定学生 ID 或姓名"}), 400)

    school_id = _get_student_score_school_id(exam.id, student_id, search_school_ids)
    if require_school_id and school_id is None:
        return None, (jsonify({"success": False, "message": "未找到该学生成绩数据"}), 404)

    return ResolvedStudentContext(student_id=student_id, school_id=school_id), None


@exam_bp.route("/list", methods=["GET"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_LIST, "self")
def get_exam_list():
    """
    从数据库获取考试列表
    可选参数
    - page: 页码，默认为 1
    - per_page: 每页数量，默认为 10
    - query: 搜索关键字
    - scope: 范围，school（校内）/self（个人）/all（全部），默认为 self
    - school_id: 范围为 all 时的学校 id，默认不限制
    - start_time: 开始日期，时间戳，默认 0（不限制）
    - end_time: 结束日期，时间戳，默认 0（不限制）
    """
    page = max(1, request.args.get("page", 1, type=int))
    per_page = max(1, min(20, request.args.get("per_page", 10, type=int)))
    query = request.args.get("query", "", type=str)
    scope = request.args.get("scope", "self", type=str)
    school_id = request.args.get("school_id", "", type=str)
    start_time = request.args.get("start_time", 0, type=float)
    end_time = request.args.get("end_time", 0, type=float)

    if not has_permission(PermissionType.VIEW_EXAM_LIST, scope):
        return jsonify({"success": False, "message": "无权访问该考试数据"}), 403

    # 检查用户是否满足查询范围的要求
    if scope == "self" and current_user.zhixue is None:
        return jsonify({"success": False, "message": "请先绑定智学网账号"}), 401
    if scope == "school" and current_user.school_id is None:
        return jsonify({"success": False, "message": "请先绑定智学网账号或联系管理员分配学校"}), 401

    if scope == "self":
        user_exam_ids = select(UserExam.exam_id).where(UserExam.zhixue_id == current_user.zhixue_account_id)
        visible = Exam.id.in_(user_exam_ids)
        # 管理员公开给本校有成绩学生的考试
        if current_user.student_id is not None and current_user.school_id is not None:
            visible = visible | Exam.id.in_(
                _public_exam_ids_for_student(current_user.student_id, current_user.school_id)
            )
        stmt = select(Exam).where(visible)
    elif scope == "school":
        # 支持联考：通过 ExamSchool 关联表查询该学校的所有考试
        stmt = select(Exam).join(ExamSchool).where(ExamSchool.school_id == current_user.school_id)
    elif scope == "all":
        stmt = select(Exam)
        if school_id:
            # 支持联考：通过 ExamSchool 关联表过滤学校
            stmt = stmt.join(ExamSchool).where(ExamSchool.school_id == school_id)
    else:
        return jsonify({"success": False, "message": "参数不合法"}), 400

    if query:
        stmt = stmt.where(Exam.name.contains(query))

    if start_time > 0 and end_time > 0 and end_time >= start_time:
        stmt = stmt.where((Exam.created_at >= start_time) & (Exam.created_at <= end_time))
    elif not (start_time == 0 and end_time == 0):
        return jsonify({"success": False, "message": "参数不合法"}), 400

    stmt = stmt.order_by(Exam.created_at.desc(), Exam.id.desc())
    paginated_exams = paginate_query(stmt, page, per_page)
    exam_list = []

    has_global_permission = current_user.has_permission(
        PermissionType.VIEW_EXAM_LIST, PermissionLevel.GLOBAL
    )
    user_school_id = current_user.school_id

    for item in paginated_exams["items"]:
        if has_global_permission:
            schools = item.get_schools_saved_status()
        elif user_school_id:
            schools = [es.to_dict() for es in item.schools if es.school_id == user_school_id]
        else:
            schools = []

        exam_list.append({
            "id": item.id,
            "name": item.name,
            "created_at": item.created_at,
            "schools": schools
        })

    return jsonify({
        "success": True,
        "exams": exam_list,
        "pagination": paginated_exams["pagination"]
    }), 200


@exam_bp.route("/fetch-list-params", methods=["GET"])
@login_required
@permission_required(PermissionType.FETCH_DATA, "school")
def get_fetch_params():
    """
    获取拉取教师考试列表所需的参数
    """
    school_id = request.args.get("school_id", "", type=str)
    if school_id == "":
        school_id = current_user.school_id if current_user.school_id else ""
        if school_id == "":
            return jsonify({"success": False, "message": "参数不合法"}), 400
    else:
        if current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.GLOBAL):
            pass
        elif current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.SCHOOL):
            if current_user.school_id is None or current_user.school_id != school_id:
                return jsonify({"success": False, "message": "无权访问该考试数据"}), 403
        else:
            return jsonify({"success": False, "message": "Access Denied"}), 403

    try:
        teacher_account = get_teacher("", school_id=school_id)
    except FailedToGetTeacherAccountError:
        return jsonify({"success": False, "message": "该学校暂无可用教师账号"}), 404
    teacher_account = login_teacher_session(teacher_account.cookie)
    params = teacher_account.get_exam_list_selections()
    return jsonify({
        "success": True,
        "params": params
    }), 200


@exam_bp.route("/list/fetch", methods=["POST"])
@login_required
@permission_required(PermissionType.FETCH_DATA, "self")
@limiter.limit("3 per 20 minutes", key_func=get_user_limit)
@limiter.limit("10/day", key_func=get_user_limit)
def fetch_exam_list():
    """
    从源服务器拉取考试列表
    可选参数
    - query_type: 查询类型，self/school_id，默认为 self
    - school_id: 学校 ID，默认为空（当前用户自身考试列表）
    可选请求体参数
    - params: 拉取参数，格式见 /exam/fetch-list-params 接口返回值
    """
    query_type = request.args.get("query_type", "self", type=str)
    school_id = request.args.get("school_id", "", type=str)
    params = request.get_json().get("params", {})
    if query_type == "self":
        if current_user.zhixue is None:
            return jsonify({"success": False, "message": "请先绑定智学网账号"}), 401
        task = create_task(
            task_type="fetch_student_exam_list",
            user_id=current_user.id,
            parameters={"school_id": current_user.school_id, "zhixue_id": current_user.zhixue.id},
            timeout=180
        )
        return jsonify({
            "success": True,
            "task_id": task.uuid,
            "message": "考试列表拉取任务已创建，请通过任务 ID 查询进度"
        }), 202

    else:
        if not school_id:
            school_id = current_user.school_id if current_user.school_id else ""
        if school_id == "":
            return jsonify({"success": False, "message": "参数不合法"}), 400
        if current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.GLOBAL):
            pass
        elif current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.SCHOOL):
            if current_user.school_id is None or current_user.school_id != school_id:
                return jsonify({"success": False, "message": "无权访问该考试数据"}), 403
        else:
            return jsonify({"success": False, "message": "Access Denied"}), 403

        task = create_task(
            task_type="fetch_school_exam_list",
            user_id=current_user.id,
            parameters={"school_id": school_id, "query_parameters": params},
            timeout=300
        )
        return jsonify({
            "success": True,
            "task_id": task.uuid,
            "message": "考试列表拉取任务已创建，请通过任务 ID 查询进度"
        }), 202


@exam_bp.route("/<string:exam_id>", methods=["GET"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_DATA, "self")
def get_exam_info(exam_id):
    """
    获取指定考试的基本信息
    """
    stmt = select(Exam).where(Exam.id == exam_id)
    exam = db.session.scalar(stmt)
    if not exam:
        return jsonify({"success": False, "message": "考试不存在或未被保存"}), 404

    if current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.GLOBAL):
        pass
    elif current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.SCHOOL):
        if current_user.school_id is None or current_user.school_id not in exam.get_school_ids():
            return jsonify({"success": False, "message": "无权访问该考试"}), 403
    elif current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.SELF):
        if current_user.zhixue is None:
            return jsonify({"success": False, "message": "请先绑定智学网账号"}), 401
        if not _student_can_access_exam(exam_id):
            return jsonify({"success": False, "message": "无权访问该考试或用户暂无该考试记录"}), 403

    # 根据权限返回不同的学校列表
    is_multi_school = len(exam.schools) > 1
    if current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.GLOBAL):
        # GLOBAL 权限：返回所有学校信息
        schools = exam.get_schools_saved_status()
    elif current_user.school_id:
        # 有默认学校：只返回该学校信息
        schools = [es.to_dict() for es in exam.schools if es.school_id == current_user.school_id]
    else:
        # 无学校信息：返回空列表
        schools = []

    return jsonify({
        "success": True,
        "exam": {
            "id": exam.id,
            "name": exam.name,
            "is_multi_school": is_multi_school,
            "created_at": exam.created_at,
            "schools": schools
        }
    }), 200


@exam_bp.route("/<string:exam_id>/fetch", methods=["POST"])
@login_required
@permission_required(PermissionType.FETCH_DATA, "self")
@limiter.limit("5 per 20 minutes", key_func=get_user_limit)
@limiter.limit("30/day", key_func=get_user_limit)
def fetch_exam(exam_id):
    """
    拉取指定考试的详细信息
    可选参数
    - force_refresh: 是否强制刷新，默认为 false
    - force_calculate: 是否强制计算总分，默认为 false，仅在原始总分无效时才计算
    - school_id: 考试所属学校 ID，默认为空（若考试已保存则自动获取，否则为当前用户所在学校）
    """
    force_refresh = request.args.get("force_refresh", "false").lower() == "true"
    force_calculate = request.args.get("force_calculate", "false").lower() == "true"
    school_id = request.args.get("school_id", "", type=str)

    if not current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.SCHOOL):
        if current_user.zhixue is None:
            return jsonify({"success": False, "message": "请先绑定智学网账号"}), 401
        if not _student_can_access_exam(exam_id):
            return jsonify({"success": False, "message": "无权拉取该考试数据"}), 403
        school_id = current_user.school_id

    if school_id and not current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.GLOBAL):
        if current_user.school_id is None or (school_id and current_user.school_id != school_id):
            return jsonify({"success": False, "message": "无权访问该考试数据"}), 403

    if force_refresh or force_calculate:
        if current_user.has_permission(PermissionType.REFETCH_EXAM_DATA, PermissionLevel.GLOBAL):
            pass
        elif current_user.has_permission(PermissionType.REFETCH_EXAM_DATA, PermissionLevel.SCHOOL):
            if current_user.school_id is None or (school_id and current_user.school_id != school_id):
                return jsonify({"success": False, "message": "无权使用强制刷新功能"}), 403
        elif current_user.has_permission(PermissionType.REFETCH_EXAM_DATA, PermissionLevel.SELF):
            if current_user.zhixue is None:
                return jsonify({"success": False, "message": "请先绑定智学网账号"}), 401
            if not _student_can_access_exam(exam_id):
                return jsonify({"success": False, "message": "无权使用强制刷新功能"}), 403
        else:
            return jsonify({"success": False, "message": "Access Denied"}), 403

    if school_id == "" and current_user.has_permission(PermissionType.FETCH_DATA, PermissionLevel.SELF):
        school_id = current_user.school_id

    task = create_task(
        task_type="fetch_exam_details",
        user_id=current_user.id,
        parameters={"exam_id": exam_id, "force_refresh": force_refresh,
                    "school_id": school_id, "force_calculate": force_calculate},
        timeout=300
    )
    return jsonify({
        "success": True,
        "task_id": task.uuid,
        "message": "考试详情拉取任务已创建，请通过任务 ID 查询进度"
    }), 202


@exam_bp.route("/<string:exam_id>/score", methods=["GET"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_DATA, "self")
def get_user_exam_score(exam_id):
    """
    获取指定考试中的分数和详细信息。

    Args:
        exam_id (str): 路径参数，考试 ID
        student_id (str, optional): 查询参数，学生 ID，默认为当前用户绑定的智学网账号，对个人权限用户无效
        student_name (str, optional): 查询参数，学生姓名，不可与 student_id 同时指定，对个人权限用户无效
        school_id (str, optional): 查询参数，全局权限用户可用于缩小查询学校范围，对个人和学校权限用户无效
    """
    student_id = request.args.get("student_id", None)
    student_name = request.args.get("student_name", None)
    school_id = request.args.get("school_id", None)

    stmt = select(Exam).where(Exam.id == exam_id)
    exam = db.session.scalar(stmt)
    if not exam:
        return jsonify({"success": False, "message": "考试不存在或未被保存"}), 404

    resolved_context, error_response = _resolve_exam_student_context(
        exam,
        student_id,
        student_name,
        school_id
    )
    if error_response is not None:
        return error_response
    if resolved_context is None:
        return jsonify({"success": False, "message": "Access Denied"}), 403

    student_id = resolved_context.student_id
    school_id = resolved_context.school_id

    # 构建成绩数据
    raw_scores = []
    if school_id is not None:
        stmt = select(Score).where(
            (Score.exam_id == exam_id) &
            (Score.student_id == student_id) &
            (Score.school_id == school_id)
        ).order_by(Score.sort)
        raw_scores = db.session.scalars(stmt).all()
    cached = cached_answersheets(
        db.session, exam_id, student_id, school_id,
        (score.subject_id for score in raw_scores if _is_visible_answersheet_score(score)),
    ) if school_id else {}
    scores = []
    for raw_score in raw_scores:
        scores.append({
            "subject_id": raw_score.subject_id,
            "subject_name": raw_score.subject_name,
            "answersheet_generated": raw_score.subject_id in cached,
            "score": raw_score.score,
            "standard_score": raw_score.standard_score,
            "class_rank": raw_score.class_rank,
            "school_rank": raw_score.school_rank,
            "is_assign": raw_score.is_assign,
            "sort": raw_score.sort,
            "is_calculated": raw_score.is_calculated,  # 总分是否为计算得到
            "origin_score": raw_score.origin_score  # 原始分
        })

    # 每科班校内总参考人数，仅支持 PostgreSQL，本地测试环境暂时无法使用
    school_results = class_results = []
    if db.engine.name == "postgresql" and len(raw_scores) > 0:
        stmt = (select(Score.subject_id, func.count(Score.id).label("participant_count"))).where(
            (Score.exam_id == exam_id) &
            (Score.school_id == school_id) &
            (Score.score.op("~")("^-?\\d+(\\.\\d+)?$"))  # 数字，包括负数整数和小数，不统计剔除
        ).group_by(Score.subject_id)
        school_results = db.session.execute(stmt).all()
        stmt = (select(Score.subject_id, func.count(Score.id).label("participant_count"))).where(
            (Score.exam_id == exam_id) &
            (Score.school_id == school_id) &
            (Score.class_name == raw_scores[0].class_name) &
            (Score.score.op("~")("^-?\\d+(\\.\\d+)?$"))
        ).group_by(Score.subject_id)
        class_results = db.session.execute(stmt).all()
    school_participant_counts = {row.subject_id: row.participant_count for row in school_results}
    class_participant_counts = {row.subject_id: row.participant_count for row in class_results}
    for score in scores:
        score["school_participant_count"] = school_participant_counts.get(score["subject_id"], -1)  # -1 for unknown
        score["class_participant_count"] = class_participant_counts.get(score["subject_id"], -1)

    is_multi_school = len(exam.schools) > 1
    # DEPRECATED: 暂时保留 schools 字段用于兼容前端。
    has_global_permission = current_user.has_permission(
        PermissionType.VIEW_EXAM_DATA, PermissionLevel.GLOBAL
    )
    visible_school_id = school_id if has_global_permission else current_user.school_id
    schools = [
        es.to_dict()
        for es in exam.schools
        if has_global_permission or es.school_id == visible_school_id
    ]

    return jsonify({
        "success": True,
        "id": exam.id,
        "name": exam.name,
        "created_at": exam.created_at,
        "student_id": student_id,
        "school_id": school_id,
        "scores": scores,
        "is_multi_school": is_multi_school,
        "schools": schools
    }), 200


def _is_visible_answersheet_score(score: Score) -> bool:
    """判断科目是否符合答题卡批量生成的自动隐藏规则。"""
    subject_name = score.subject_name or ""
    score_value = str(score.score or "")
    return bool(
        score.subject_id
        and score.subject_id.strip()
        and "总" not in subject_name
        and "合计" not in subject_name
        and score_value
        and re.search(r"[0-9]", score_value)
    )


def _get_visible_answersheet_subjects(
    exam_id: str,
    student_id: str,
    school_id: str,
) -> list[dict[str, str]]:
    scores = db.session.scalars(
        select(Score)
        .where(
            (Score.exam_id == exam_id)
            & (Score.student_id == student_id)
            & (Score.school_id == school_id)
        )
        .order_by(Score.sort, Score.id)
    ).all()

    subjects: list[dict[str, str]] = []
    seen_subject_ids: set[str] = set()
    for score in scores:
        if not _is_visible_answersheet_score(score):
            continue
        if score.subject_id in seen_subject_ids:
            continue
        seen_subject_ids.add(score.subject_id)
        subjects.append({
            "subject_id": score.subject_id,
            "subject_name": score.subject_name,
        })
    return subjects


def _is_answersheet_refresh() -> bool:
    data = request.get_json(silent=True)
    return isinstance(data, dict) and data.get("force_refresh") is True


@exam_bp.route("/<string:exam_id>/answersheets/batch", methods=["POST"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_DATA, "self")
@limiter.limit("5 per 20 minutes", key_func=get_user_limit)
@limiter.limit("30/day", key_func=get_user_limit)
@limiter.limit("1 per 5 minutes", key_func=get_user_limit, exempt_when=lambda: not _is_answersheet_refresh())
def generate_answersheets_batch(exam_id):
    """创建批量生成指定学生本场考试答题卡的后台任务。"""
    data = request.get_json(silent=True) if request.get_data() else {}
    if not isinstance(data, dict) or not isinstance(data.get("force_refresh", False), bool):
        return jsonify({"success": False, "message": "参数不合法"}), 400
    if any(data.get(k) is not None and not isinstance(data[k], str)
           for k in ("student_id", "student_name", "school_id")):
        return jsonify({"success": False, "message": "学生或学校参数不合法"}), 400
    force_refresh = _is_answersheet_refresh()

    exam = db.session.scalar(select(Exam).where(Exam.id == exam_id))
    if not exam:
        return jsonify({"success": False, "message": "考试不存在或未被保存"}), 404

    resolved_context, error_response = _resolve_exam_student_context(
        exam,
        data.get("student_id"),
        data.get("student_name"),
        data.get("school_id"),
        require_school_id=True,
    )
    if error_response is not None:
        return error_response
    if resolved_context is None or resolved_context.school_id is None:
        return jsonify({"success": False, "message": "未找到该学生成绩数据"}), 404

    subjects = _get_visible_answersheet_subjects(
        exam_id,
        resolved_context.student_id,
        resolved_context.school_id,
    )
    if not subjects:
        return jsonify({"success": False, "message": "当前考试没有可生成的答题卡科目"}), 400

    if not force_refresh:
        cached = cached_answersheets(
            db.session, exam_id, resolved_context.student_id, resolved_context.school_id,
            (subject["subject_id"] for subject in subjects),
        )
        subjects = [subject for subject in subjects if subject["subject_id"] not in cached]
        if not subjects:
            return jsonify({"success": True, "total": 0, "subjects": [], "message": "答题卡已全部生成"}), 200

    task = create_task(
        task_type="generate_answersheets",
        user_id=current_user.id,
        parameters={
            "exam_id": exam_id,
            "student_id": resolved_context.student_id,
            "school_id": resolved_context.school_id,
            "subjects": subjects,
            "force_refresh": force_refresh,
        },
        timeout=max(300, len(subjects) * 120),
    )
    return jsonify({
        "success": True,
        "task_id": task.uuid,
        "total": len(subjects),
        "subjects": subjects,
        "message": "批量答题卡生成任务已创建，请通过任务 ID 查询进度",
    }), 202


@exam_bp.route("/<string:exam_id>/all-scores", methods=["GET"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_DATA, "school")
def get_all_scores(exam_id):
    """
    获取指定考试的所有成绩。
    """
    scope = request.args.get("scope", "school", type=str)  # school or all
    school_id = request.args.get("school_id", "", type=str)
    page = max(request.args.get("page", 1, type=int), 1)
    per_page = min(max(request.args.get("per_page", 50, type=int), 1), 100)
    class_name = _normalize_optional_arg(request.args.get("class_name", type=str))
    query = _normalize_optional_arg(request.args.get("query", type=str))
    sort_by = _normalize_optional_arg(request.args.get("sort_by", type=str))
    order = request.args.get("order", "asc", type=str)

    if scope not in ["school", "all"] or order not in ["asc", "desc"]:
        return jsonify({"success": False, "message": "参数不合法"}), 400

    exam = db.session.scalar(select(Exam).where(Exam.id == exam_id))
    if not exam:
        return jsonify({"success": False, "message": "考试不存在或未被保存"}), 404

    if current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.GLOBAL):
        if scope == "school" and school_id == "":
            if current_user.school_id is None:
                return jsonify({"success": False, "message": "请指定学校"}), 400
            school_id = str(current_user.school_id)
    else:
        if scope == "all":
            return jsonify({"success": False, "message": "无权访问该考试"}), 403
        school_id = str(current_user.school_id)

    if scope == "school":
        if school_id not in exam.get_school_ids() or not exam.is_saved_for_school(school_id):
            return jsonify({"success": False, "message": "该学校未参与此次考试或考试数据尚未保存"}), 400
    else:
        school_id = None

    try:
        subjects, classes, students, pagination = scoresheet.build_page(
            exam_id, scope, school_id,
            per_page=per_page, page=page,
            class_name=class_name, query=query, sort_by=sort_by, order=order,
        )
    except scoresheet.InvalidSortError:
        return jsonify({"success": False, "message": "参数不合法"}), 400

    return jsonify({
        "success": True,
        "exam": {"id": exam.id, "name": exam.name, "is_multi_school": len(exam.schools) > 1},
        "scope": scope,
        "school_id": school_id,
        "subjects": [subject.to_dict() for subject in subjects],
        "classes": classes,
        "students": [student.to_dict() for student in students],
        "pagination": pagination,
    }), 200


@exam_bp.route("/<string:exam_id>/scoresheet", methods=["GET"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_DATA, "school")
def generate_scoresheet(exam_id):
    """
    生成指定考试的成绩单 Excel 文件
    """
    scope = request.args.get("scope", "school", type=str)  # school or all
    school_id = request.args.get("school_id", "", type=str)

    if scope not in ["school", "all"]:
        return jsonify({"success": False, "message": "参数不合法"}), 400

    exam = db.session.scalar(select(Exam).where(Exam.id == exam_id))
    if not exam:
        return jsonify({"success": False, "message": "考试不存在或未被保存"}), 404

    if current_user.has_permission(PermissionType.VIEW_EXAM_DATA, PermissionLevel.GLOBAL):
        if scope == "school" and school_id == "":
            if current_user.school_id is None:
                return jsonify({"success": False, "message": "请指定学校"}), 400
            school_id = str(current_user.school_id)
    else:
        if scope == "all":
            return jsonify({"success": False, "message": "无权访问该考试"}), 403
        school_id = str(current_user.school_id)

    if scope == "school":
        if school_id not in exam.get_school_ids() or not exam.is_saved_for_school(school_id):
            return jsonify({"success": False, "message": "该学校未参与此次考试或考试数据尚未保存"}), 400
    else:
        school_id = None

    subjects, _classes, students, _pagination = scoresheet.build_page(
        exam_id, scope, school_id, per_page=0
    )
    if not students:
        return jsonify({"success": False, "message": "该考试暂无成绩数据"}), 404

    wb = Workbook()
    ws = wb.active
    if ws is None:
        raise RuntimeError("Failed to create worksheet")
    ws.title = "成绩单"

    # 将纯数字字符串转换为数字类型
    def try_numeric(value):
        if value is None:
            return None
        if isinstance(value, str) and re.fullmatch(r"-?\d+\.?\d*", value.strip()):
            f = float(value)
            return int(f) if f == int(f) else f
        return value

    titles = ["姓名", "学校", "标签", "班级"]
    for subject in subjects:
        if subject.is_assign:
            titles.extend([f"{subject.name}原始分", f"{subject.name}赋分"])
        else:
            titles.append(f"{subject.name}成绩")
        titles.extend([f"{subject.name}班次", f"{subject.name}校次"])
    ws.append(titles)

    for student in students:
        row = [student.name, student.school, student.label, student.class_name]
        for subject in subjects:
            cell = student.subjects.get(subject.name, {})
            if subject.is_assign:
                row.append(try_numeric(cell.get("origin_score")))
            row.extend([
                try_numeric(cell.get("score")),
                try_numeric(cell.get("class_rank")),
                try_numeric(cell.get("school_rank")),
            ])
        ws.append(row)

    download_name = f"{exam.name}_成绩单.xlsx"
    xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    if s3.is_enabled():
        buffer = BytesIO()
        wb.save(buffer)
        key = f"scoresheet/{exam_id}/{scope}_{school_id or 'all'}_{int(time.time())}.xlsx"
        s3.upload_bytes(key, buffer.getvalue(), content_type=xlsx_mime)
        url = s3.presign_get(key, download_filename=download_name, content_type=xlsx_mime)
        return jsonify({"success": True, "url": url}), 200

    # 本地缓存
    cache_dir = Path(__file__).parents[4] / "cache"
    os.makedirs(cache_dir, exist_ok=True)

    filename = f"scoresheet_{exam_id}_{int(time.time())}.xlsx"
    file_path = os.path.join(cache_dir, filename)

    wb.save(file_path)

    return send_file(
        file_path,
        as_attachment=True,
        download_name=download_name,
        mimetype=xlsx_mime
    )


@exam_bp.route("/<string:exam_id>/subject/<string:subject_id>/answersheet", methods=["GET"])
@login_required
@permission_required(PermissionType.VIEW_EXAM_DATA, "self")
def generate_answersheet(exam_id, subject_id):
    """只读取已生成的答题卡。"""
    student_id = request.args.get("student_id", None)
    student_name = request.args.get("student_name", None)
    school_id = request.args.get("school_id", None)

    stmt = select(Exam).where(Exam.id == exam_id)
    exam = db.session.scalar(stmt)
    if not exam:
        return jsonify({"success": False, "message": "考试不存在或未被保存"}), 404

    resolved_context, error_response = _resolve_exam_student_context(
        exam,
        student_id,
        student_name,
        school_id,
        require_school_id=True
    )
    if error_response is not None:
        return error_response
    if resolved_context is None:
        return jsonify({"success": False, "message": "Access Denied"}), 403

    student_id = resolved_context.student_id
    school_id = resolved_context.school_id

    cached = cached_answersheets(db.session, exam_id, student_id, school_id, [subject_id]) if school_id else {}
    key = cached.get(subject_id)
    if not key:
        return jsonify({"success": False, "message": "答题卡尚未生成，请先生成答题卡"}), 404

    if s3.is_enabled():
        want_download = request.args.get("download", "").lower() in ("1", "true")
        friendly_name = request.args.get("name") or "答题卡"
        url = s3.presign_get(
            key,
            download_filename=f"{friendly_name}.{ANSWERSHEET_EXTENSION}" if want_download else None,
            content_type=ANSWERSHEET_MIME,
        )
        return jsonify({"success": True, "url": url}), 200

    try:
        return send_file(key, mimetype=ANSWERSHEET_MIME)
    except FileNotFoundError:
        return jsonify({"success": False, "message": "答题卡缓存已清除，请重新生成"}), 404
