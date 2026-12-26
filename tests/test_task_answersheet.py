from unittest.mock import Mock, patch

from PIL import Image
import pytest

from app.database.models import AnswerSheet
from app.utils.answersheet_storage import save_answersheet_image
from task_worker.handlers import answersheet as handler


@pytest.fixture
def parameters():
    return {
        "exam_id": "exam-001",
        "student_id": "student-001",
        "school_id": "school-001",
        "subjects": [
            {"subject_id": "subject-001", "subject_name": "语文"},
            {"subject_id": "subject-002", "subject_name": "数学"},
        ],
    }


@pytest.fixture
def worker(monkeypatch):
    teacher = Mock()
    teacher.process_answersheet.side_effect = lambda *_: Image.new("RGB", (1, 1), "white")
    monkeypatch.setattr(handler, "get_teacher", Mock())
    monkeypatch.setattr(handler, "login_teacher_session", Mock(return_value=teacher))
    monkeypatch.setattr(handler, "update_task_progress", Mock())
    monkeypatch.setattr(handler.s3, "is_enabled", lambda: True)
    monkeypatch.setattr(handler.s3, "get_client", Mock(side_effect=AssertionError("Unexpected S3 access")))
    monkeypatch.setattr(handler.s3, "object_size", Mock(return_value=None))
    monkeypatch.setattr(handler, "save_answersheet_image", Mock(return_value=80))
    return teacher


def test_generate_answersheets_continues_after_subject_failure(db, worker, parameters):
    worker.process_answersheet.side_effect = [RuntimeError("subject failed"), Image.new("RGB", (1, 1))]
    result = handler.generate_answersheets_handler(db.session, 1, 2, parameters)
    assert result["outcome"] == "partial"
    assert [item["status"] for item in result["items"]] == ["failed", "success"]
    assert result["success"] == result["failed"] == 1
    assert db.session.query(AnswerSheet).one().subject_id == "subject-002"
    assert [call.args[1] for call in handler.update_task_progress.call_args_list] == [50, 100]


def test_answersheet_backfill_and_refresh(db, worker, parameters):
    handler.s3.object_size.return_value = 40
    result = handler.generate_answersheets_handler(db.session, 1, 2, parameters)
    assert result["cached"] == 2
    handler.get_teacher.assert_not_called()
    handler.s3.object_size.reset_mock()
    assert handler.generate_answersheets_handler(db.session, 2, 2, parameters)["cached"] == 2
    handler.s3.object_size.assert_not_called()

    parameters["force_refresh"] = True
    handler.save_answersheet_image.side_effect = [120, OSError("write failed")]
    result = handler.generate_answersheets_handler(db.session, 3, 2, parameters)
    assert result["outcome"] == "partial"
    handler.s3.object_size.assert_not_called()
    db.session.rollback()
    rows = db.session.query(AnswerSheet).order_by(AnswerSheet.subject_id).all()
    assert [row.file_size for row in rows] == [120, 40]
    assert rows[0].storage_key == "answersheet/exam-001/subject-001/student-001.webp"


def test_lookup_timeout_does_not_overwrite_missing_records(db, worker, parameters):
    handler.s3.object_size.side_effect = TimeoutError()
    result = handler.generate_answersheets_handler(db.session, 1, 2, parameters)
    assert result["outcome"] == "failed"
    assert result["failed"] == 2
    handler.save_answersheet_image.assert_not_called()
    assert db.session.query(AnswerSheet).count() == 0


def test_answersheet_rechecks_cache_without_logging_in(db, worker, parameters):
    handler.s3.object_size.return_value = 40
    handler.generate_answersheets_handler(db.session, 1, 2, parameters)
    handler.s3.object_size.reset_mock()
    handler.login_teacher_session.side_effect = RuntimeError("login failed")
    assert handler.generate_answersheets_handler(db.session, 2, 2, parameters)["cached"] == 2
    handler.s3.object_size.assert_not_called()
    handler.login_teacher_session.assert_not_called()
    with pytest.raises(RuntimeError, match="login failed"):
        handler.generate_answersheets_handler(db.session, 3, 2, {**parameters, "force_refresh": True})
    assert db.session.query(AnswerSheet).count() == 2


def test_local_refresh_preserves_old_image_on_write_failure(tmp_path):
    path = tmp_path / "sheet.webp"
    with (
        patch("app.utils.answersheet_storage.s3.is_enabled", return_value=False),
        patch("app.utils.answersheet_storage.answersheet_cache_path", return_value=path),
    ):
        path.write_bytes(b"old")
        broken = Mock()
        broken.save.side_effect = OSError("write failed")
        with pytest.raises(OSError):
            save_answersheet_image(broken, "exam", "subject", "student")
        assert path.read_bytes() == b"old"
        assert list(tmp_path.iterdir()) == [path]
        with Image.new("RGB", (1, 1)) as image:
            save_answersheet_image(image, "exam", "subject", "student")
        with Image.open(path) as image:
            assert image.format == "WEBP"
