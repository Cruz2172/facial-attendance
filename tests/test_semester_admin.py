"""Admin account removal, lecturer "End semester", and the read-only legacy archives.

(The destructive restart / restore / delete-all features were replaced by the academic
lifecycle; see test_academic.py.)

    DATABASE_URL=sqlite:// pytest tests/test_semester_admin.py -q
"""
import base64
import json
import os
import zlib

os.environ.setdefault('APP_ENV', 'development')
os.environ.setdefault('SECRET_KEY', 'test-secret-key-not-for-production')

import pytest  # noqa: E402

import test_app_integration as base  # noqa: E402  (reuses its fixtures)
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    AttendanceSession, Course, CourseAttendanceRecord, CourseOffering, SemesterArchive, Student,
    StudentCourseRegistration, User,
)
from app.timeutil import utcnow  # noqa: E402

ENC = base.ENC


def build():
    app, ids = base.build()
    with app.app_context():
        db.session.add(CourseAttendanceRecord(session_id=ids['session'], student_id=ids['alice']))
        db.session.add(CourseAttendanceRecord(session_id=ids['session'], student_id=ids['bob']))
        ids['admin'] = User.query.filter_by(role='admin').first().id
        db.session.commit()
    return app, ids


def client_for(app, user_id, role):
    c = app.test_client()
    base.login_as(c, user_id, role)
    return c


# ------------------------------------------------------------ End semester (per course)
def test_teacher_end_semester_concludes_offering_and_closes_open_session():
    app, ids = build()
    c = client_for(app, ids['teacher'], 'teacher')
    assert c.post(f"/offerings/{ids['offering']}/end-semester").status_code == 302
    with app.app_context():
        off = db.session.get(CourseOffering, ids['offering'])
        assert off.status == 'concluded' and off.concluded_by == ids['teacher']
        assert db.session.get(AttendanceSession, ids['session']).status == 'closed'
        assert StudentCourseRegistration.query.count() == 2          # nothing removed


def test_concluded_offering_blocks_new_sessions_and_scans(monkeypatch):
    app, ids = build()
    c = client_for(app, ids['teacher'], 'teacher')
    c.post(f"/offerings/{ids['offering']}/end-semester")
    c.post(f"/offerings/{ids['offering']}/start-session", data={'topic': 'late'})
    with app.app_context():
        assert AttendanceSession.query.count() == 1
    r = base.scan(c, monkeypatch, ids['session'], ENC['alice'])
    assert r.get_json()['success'] is False


def test_admin_sees_concluded_status_on_teachers_and_semester_pages():
    app, ids = build()
    client_for(app, ids['teacher'], 'teacher').post(f"/offerings/{ids['offering']}/end-semester")
    admin = client_for(app, ids['admin'], 'admin')
    assert b'concluded' in admin.get('/admin/teachers').data
    assert b'Concluded' in admin.get(f"/admin/academic/semesters/{ids['semester']}").data


# ------------------------------------------------------------ account removal
def test_delete_one_student_removes_only_that_student():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/students/{ids['alice']}/delete")
    with app.app_context():
        assert db.session.get(User, ids['alice']) is None
        assert Student.query.filter_by(user_id=ids['alice']).count() == 0
        assert StudentCourseRegistration.query.filter_by(student_id=ids['alice']).count() == 0
        assert db.session.get(User, ids['bob']) is not None
        assert CourseAttendanceRecord.query.filter_by(student_id=ids['bob']).count() == 1
        assert Course.query.count() == 1


def test_delete_one_student_refuses_a_teacher_id():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/students/{ids['teacher']}/delete")
    with app.app_context():
        assert db.session.get(User, ids['teacher']) is not None


def test_bulk_delete_and_restart_endpoints_no_longer_exist():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    for path in ('/admin/students/delete-all', '/admin/teachers/delete-all', '/admin/courses/delete-all',
                 '/admin/semesters/restart', '/admin/semesters/1/restore'):
        assert admin.post(path, data={'confirm': 'DELETE'}).status_code in (404, 405)
    with app.app_context():
        assert User.query.count() == 6 and StudentCourseRegistration.query.count() == 2


def test_teacher_without_history_can_be_deleted_and_assignments_go_with_them():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/teachers/{ids['other']}/delete")
    with app.app_context():
        assert db.session.get(User, ids['other']) is None
        assert db.session.get(User, ids['teacher']) is not None


@pytest.mark.parametrize('role', ['teacher', 'student'])
def test_non_admins_cannot_use_any_delete_endpoint(role):
    app, ids = build()
    c = client_for(app, ids['alice' if role == 'student' else role], role)
    for path in (f"/admin/students/{ids['bob']}/delete", f"/admin/teachers/{ids['other']}/delete",
                 f"/admin/students/{ids['bob']}/level"):
        assert c.post(path, data={'level': '400'}).status_code in (302, 403)
    with app.app_context():
        assert db.session.get(User, ids['bob']) is not None and db.session.get(User, ids['other']) is not None
        assert Student.query.filter_by(user_id=ids['bob']).one().level == '100'


def test_admin_can_set_a_student_level_and_nothing_else_does():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/students/{ids['bob']}/level", data={'level': '200'})
    with app.app_context():
        assert Student.query.filter_by(user_id=ids['bob']).one().level == '200'


# ------------------------------------------------------------ legacy archives
def _snapshot():
    snap = {'courses': [{'id': 1, 'course_code': 'OLD101', 'course_name': 'Old', 'teacher_id': 9,
                         'concluded_at': None}],
            'users': [{'id': 9, 'fullname': 'Old Teacher', 'email': 'o@x'},
                      {'id': 8, 'fullname': 'Old Student', 'email': 's@x'}],
            'students': [{'user_id': 8, 'student_id': 'S1', 'fullname': 'Old Student'}],
            'enrollments': [{'student_id': 8, 'course_id': 1, 'status': 'active'}],
            'sessions': [{'id': 1, 'course_id': 1}], 'records': [{'session_id': 1, 'student_id': 8}]}
    return base64.b64encode(zlib.compress(json.dumps(snap).encode())).decode()


def test_legacy_archive_can_still_be_viewed_and_exported():
    app, ids = build()
    with app.app_context():
        arc = SemesterArchive(name='2025 First', started_at=utcnow(), ended_at=utcnow(),
                              summary=json.dumps({'courses': 1}), payload=_snapshot())
        db.session.add(arc)
        db.session.commit()
        aid = arc.id
    admin = client_for(app, ids['admin'], 'admin')
    assert b'2025 First' in admin.get('/admin/semesters').data
    assert b'OLD101' in admin.get(f'/admin/semesters/{aid}').data
    csv = admin.get(f'/admin/semesters/{aid}/export.csv')
    assert csv.status_code == 200 and b'OLD101' in csv.data and b'Old Student' in csv.data
