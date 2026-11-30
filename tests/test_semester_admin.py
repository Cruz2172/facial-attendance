"""Admin deletes, teacher "End Semester", semester restart / archive / restore.

Runs against an in-memory SQLite database like test_app_integration.py:
    pytest tests/test_semester_admin.py -q
"""
import base64
import json
import os
import sqlite3
import zlib

os.environ.setdefault('APP_ENV', 'development')
os.environ.setdefault('SECRET_KEY', 'test-secret-key-not-for-production')

import pytest  # noqa: E402
from sqlalchemy import inspect  # noqa: E402

import test_app_integration as base  # noqa: E402  (reuses its fixtures)
from app import create_app, face_cache  # noqa: E402
from app.bootstrap import init_database  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    AttendanceSession, Course, CourseAttendanceRecord, CourseEnrollment, Semester, Student, User,
)

ENC = base.ENC


def build():
    """base.build() plus attendance records, a second course, and the admin id."""
    app, ids = base.build()
    with app.app_context():
        db.session.add(CourseAttendanceRecord(session_id=ids['session'], student_id=ids['alice']))
        db.session.add(CourseAttendanceRecord(session_id=ids['session'], student_id=ids['bob']))
        other_course = Course(course_code='MA201', course_name='Maths', teacher_id=ids['other'],
                              is_active=True)
        db.session.add(other_course)
        db.session.flush()
        db.session.add(CourseEnrollment(student_id=ids['alice'], course_id=other_course.id,
                                        status='active'))
        db.session.add(AttendanceSession(course_id=other_course.id, topic='M1', status='closed',
                                         created_by=ids['other'], session_token='MAT001'))
        ids['other_course'] = other_course.id
        ids['admin'] = User.query.filter_by(role='admin').first().id
        db.session.commit()
    return app, ids


def client_for(app, user_id, role):
    c = app.test_client()
    base.login_as(c, user_id, role)
    return c


def counts():
    return dict(
        users=User.query.count(), students=User.query.filter_by(role='student').count(),
        teachers=User.query.filter_by(role='teacher').count(), courses=Course.query.count(),
        sessions=AttendanceSession.query.count(), records=CourseAttendanceRecord.query.count(),
        enrollments=CourseEnrollment.query.count(), profiles=Student.query.count(),
    )


# ------------------------------------------------------------ End Semester
def test_teacher_end_semester_concludes_course_and_closes_open_session():
    app, ids = build()
    c = client_for(app, ids['teacher'], 'teacher')
    r = c.post(f"/courses/{ids['course']}/end-semester")
    assert r.status_code == 302
    with app.app_context():
        course = db.session.get(Course, ids['course'])
        assert course.concluded_at is not None
        assert course.concluded_by == ids['teacher']
        assert course.is_active is False
        assert db.session.get(AttendanceSession, ids['session']).status == 'closed'


def test_other_teacher_cannot_end_someone_elses_course():
    app, ids = build()
    c = client_for(app, ids['other'], 'teacher')
    c.post(f"/courses/{ids['course']}/end-semester")
    with app.app_context():
        assert db.session.get(Course, ids['course']).concluded_at is None


def test_concluded_course_blocks_new_sessions_and_scans(monkeypatch):
    app, ids = build()
    c = client_for(app, ids['teacher'], 'teacher')
    c.post(f"/courses/{ids['course']}/end-semester")
    before = None
    with app.app_context():
        before = AttendanceSession.query.count()
    c.post(f"/courses/{ids['course']}/start-session", data={'topic': 'late'})
    with app.app_context():
        assert AttendanceSession.query.count() == before
    r = base.scan(c, monkeypatch, ids['session'], ENC['alice'])
    assert r.get_json()['success'] is False


def test_admin_sees_concluded_status_on_courses_and_teachers_pages():
    app, ids = build()
    client_for(app, ids['teacher'], 'teacher').post(f"/courses/{ids['course']}/end-semester")
    admin = client_for(app, ids['admin'], 'admin')
    assert b'Concluded by lecturer' in admin.get('/courses').data
    page = admin.get('/admin/teachers').data
    assert b'Concluded' in page and b'Still teaching' in page   # CS101 done, MA201 not
    assert b'1 of 2 course(s)' in page


def test_teacher_pages_show_end_semester_button_then_the_ended_note():
    app, ids = build()
    t = client_for(app, ids['teacher'], 'teacher')
    assert b'End Semester' in t.get('/courses').data
    assert b'End Semester' in t.get(f"/courses/{ids['course']}").data
    t.post(f"/courses/{ids['course']}/end-semester")
    page = t.get(f"/courses/{ids['course']}").data
    assert b'End Semester' not in page and b'Semester ended' in page
    assert b'Start Attendance Session' not in page
    assert b'Semester ended' in t.get('/courses').data


def test_admin_can_reopen_a_concluded_course():
    app, ids = build()
    client_for(app, ids['teacher'], 'teacher').post(f"/courses/{ids['course']}/end-semester")
    client_for(app, ids['admin'], 'admin').post(f"/admin/courses/{ids['course']}/reopen")
    with app.app_context():
        course = db.session.get(Course, ids['course'])
        assert course.concluded_at is None and course.is_active is True


# ------------------------------------------------------------ deletes
def test_admin_pages_load():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    for url in ('/admin/students', '/admin/teachers', '/admin/semesters', '/courses'):
        assert admin.get(url).status_code == 200, url
    students = admin.get('/admin/students').data
    assert b'Alice' in students and b'Teacher' not in students.replace(b'Teachers', b'')


def test_delete_one_student_removes_only_that_student():
    app, ids = build()
    r = client_for(app, ids['admin'], 'admin').post(f"/admin/students/{ids['alice']}/delete")
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(User, ids['alice']) is None
        assert Student.query.filter_by(user_id=ids['alice']).count() == 0
        assert CourseEnrollment.query.filter_by(student_id=ids['alice']).count() == 0
        assert CourseAttendanceRecord.query.filter_by(student_id=ids['alice']).count() == 0
        for keep in ('bob', 'carol', 'teacher', 'other'):
            assert db.session.get(User, ids[keep]) is not None
        assert CourseAttendanceRecord.query.filter_by(student_id=ids['bob']).count() == 1


def test_delete_one_student_refuses_a_teacher_id():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/students/{ids['teacher']}/delete")
    with app.app_context():
        assert db.session.get(User, ids['teacher']) is not None


def test_delete_all_students_needs_the_confirmation_word():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post('/admin/students/delete-all', data={'confirm': 'nope'})
    with app.app_context():
        assert counts()['students'] == 3
    admin.post('/admin/students/delete-all', data={'confirm': 'delete'})
    with app.app_context():
        c = counts()
        assert c['students'] == 0 and c['profiles'] == 0 and c['enrollments'] == 0
        assert c['records'] == 0
        assert c['teachers'] == 2 and c['courses'] == 2 and c['sessions'] == 2
        assert User.query.filter_by(role='admin').count() == 1


def test_delete_all_students_clears_face_cache_so_deleted_faces_stop_matching():
    app, ids = build()
    with app.app_context():
        _, people = face_cache.get_known_faces()
        assert len(people) == 3
    client_for(app, ids['admin'], 'admin').post('/admin/students/delete-all',
                                                data={'confirm': 'DELETE'})
    with app.app_context():
        _, people = face_cache.get_known_faces()
        assert len(people) == 0


def test_delete_one_teacher_removes_their_courses_but_not_others():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/teachers/{ids['teacher']}/delete")
    with app.app_context():
        assert db.session.get(User, ids['teacher']) is None
        assert db.session.get(Course, ids['course']) is None
        assert db.session.get(AttendanceSession, ids['session']) is None
        assert CourseAttendanceRecord.query.filter(
            CourseAttendanceRecord.session_id == ids['session']).count() == 0
        assert db.session.get(User, ids['other']) is not None
        assert db.session.get(Course, ids['other_course']) is not None
        assert counts()['students'] == 3        # students untouched


def test_delete_all_teachers_removes_courses_and_keeps_students_and_admin():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post('/admin/teachers/delete-all', data={'confirm': 'WRONG'})
    with app.app_context():
        assert counts()['teachers'] == 2
    admin.post('/admin/teachers/delete-all', data={'confirm': 'DELETE'})
    with app.app_context():
        c = counts()
        assert c['teachers'] == 0 and c['courses'] == 0 and c['sessions'] == 0
        assert c['records'] == 0 and c['enrollments'] == 0
        assert c['students'] == 3 and c['profiles'] == 3
        assert User.query.filter_by(role='admin').count() == 1


def test_delete_one_and_all_courses():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/courses/{ids['other_course']}/delete")
    with app.app_context():
        assert counts()['courses'] == 1 and AttendanceSession.query.count() == 1
    admin.post('/admin/courses/delete-all', data={'confirm': 'DELETE'})
    with app.app_context():
        c = counts()
        assert c['courses'] == 0 and c['sessions'] == 0 and c['records'] == 0
        assert c['users'] == 1 + 2 + 3          # every account survives


@pytest.mark.parametrize('role', ['teacher', 'student'])
def test_non_admins_cannot_use_any_delete_endpoint(role):
    app, ids = build()
    c = client_for(app, ids['teacher'] if role == 'teacher' else ids['alice'], role)
    before = None
    with app.app_context():
        before = counts()
    for url, data in (('/admin/students/delete-all', {'confirm': 'DELETE'}),
                      ('/admin/teachers/delete-all', {'confirm': 'DELETE'}),
                      ('/admin/courses/delete-all', {'confirm': 'DELETE'}),
                      (f"/admin/students/{ids['bob']}/delete", {}),
                      (f"/admin/teachers/{ids['other']}/delete", {}),
                      (f"/admin/courses/{ids['course']}/delete", {}),
                      ('/admin/semesters/restart', {'confirm': 'RESTART'})):
        assert c.post(url, data=data).status_code in (302, 403), url
    with app.app_context():
        assert counts() == before


# ------------------------------------------------------------ restart / archive
def restart(admin, **extra):
    data = {'confirm': 'RESTART', 'archive_name': 'First 2026', 'new_name': 'Second 2027'}
    data.update(extra)
    return admin.post('/admin/semesters/restart', data=data)


def test_restart_requires_confirmation_word():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post('/admin/semesters/restart', data={'confirm': 'no'})
    with app.app_context():
        assert counts()['courses'] == 2
        assert Semester.query.filter(Semester.ended_at.isnot(None)).count() == 0


def test_restart_archives_then_clears_semester_data_but_keeps_accounts_and_faces():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    restart(admin)
    with app.app_context():
        c = counts()
        assert c['courses'] == 0 and c['sessions'] == 0 and c['records'] == 0 and c['enrollments'] == 0
        assert c['users'] == 1 + 2 + 3 and c['profiles'] == 3        # accounts + faces stay
        archived = Semester.query.filter(Semester.ended_at.isnot(None)).all()
        assert [s.name for s in archived] == ['First 2026']
        current = Semester.query.filter(Semester.ended_at.is_(None)).one()
        assert current.name == 'Second 2027'
        assert archived[0].started_at <= archived[0].ended_at
        # archive holds attendance history but NO biometric data
        raw = zlib.decompress(base64.b64decode(archived[0].payload)).decode()
        assert 'face_encoding' not in raw and 'face_image' not in raw
        snap = json.loads(raw)
        assert len(snap['courses']) == 2 and len(snap['records']) == 2
    page = admin.get('/admin/semesters').data
    assert b'First 2026' in page and b'Second 2027' in page


def test_restart_with_keep_courses_resets_them_for_the_new_semester():
    app, ids = build()
    client_for(app, ids['teacher'], 'teacher').post(f"/courses/{ids['course']}/end-semester")
    restart(client_for(app, ids['admin'], 'admin'), keep_courses='on')
    with app.app_context():
        c = counts()
        assert c['courses'] == 2 and c['sessions'] == 0 and c['records'] == 0 and c['enrollments'] == 0
        course = db.session.get(Course, ids['course'])
        assert course.concluded_at is None and course.is_active is True


def test_archive_can_be_viewed_and_downloaded_as_csv():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    restart(admin)
    with app.app_context():
        sid = Semester.query.filter(Semester.ended_at.isnot(None)).one().id
    view = admin.get(f'/admin/semesters/{sid}')
    assert view.status_code == 200 and b'CS101' in view.data and b'Alice' in view.data
    csv_resp = admin.get(f'/admin/semesters/{sid}/export.csv')
    assert csv_resp.status_code == 200 and csv_resp.mimetype == 'text/csv'
    text = csv_resp.data.decode()
    assert 'CS101' in text and 'Alice' in text and 'First 2026' in text


# ------------------------------------------------------------ restore
def restore(admin, sid, word='RESTORE'):
    return admin.post(f'/admin/semesters/{sid}/restore', data={'confirm': word})


def test_restore_brings_back_the_archived_semester():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    restart(admin)
    with app.app_context():
        sid = Semester.query.filter(Semester.ended_at.isnot(None)).one().id
    restore(admin, sid, word='wrong')
    with app.app_context():
        assert counts()['courses'] == 0                      # not restored without the word
    restore(admin, sid)
    with app.app_context():
        c = counts()
        assert c['courses'] == 2 and c['sessions'] == 2 and c['records'] == 2 and c['enrollments'] == 3
        cs101 = Course.query.filter_by(course_code='CS101').one()
        assert cs101.teacher_id == ids['teacher']
        # an attendance session that was still open is closed on restore
        assert AttendanceSession.query.filter_by(status='active').count() == 0
        # restored semester is the running one again, and no empty placeholder is archived
        running = Semester.query.filter(Semester.ended_at.is_(None)).one()
        assert running.name == 'First 2026' and running.restored_at is not None
        assert Semester.query.filter(Semester.ended_at.isnot(None)).count() == 0
        assert counts()['users'] == 6


def test_restore_archives_the_running_semester_first():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    restart(admin)                                           # archive #1 (CS101 + MA201)
    with app.app_context():
        sid = Semester.query.filter(Semester.ended_at.isnot(None)).one().id
        db.session.add(Course(course_code='NEW300', course_name='New', teacher_id=ids['teacher']))
        db.session.commit()
    restore(admin, sid)
    with app.app_context():
        codes = sorted(c.course_code for c in Course.query.all())
        assert codes == ['CS101', 'MA201']                   # NEW300 is not live any more ...
        archived = Semester.query.filter(Semester.ended_at.isnot(None)).all()
        assert [s.name for s in archived] == ['Second 2027']  # ... it was archived, not lost
        snap = json.loads(zlib.decompress(base64.b64decode(archived[0].payload)))
        assert [c['course_code'] for c in snap['courses']] == ['NEW300']


def test_restore_after_deleting_students_recreates_accounts_without_face_data():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    restart(admin, delete_students='on')
    with app.app_context():
        assert counts()['students'] == 0 and counts()['profiles'] == 0
        sid = Semester.query.filter(Semester.ended_at.isnot(None)).one().id
    restore(admin, sid)
    with app.app_context():
        c = counts()
        assert c['students'] == 2 and c['profiles'] == 0     # alice + bob back, no faces
        assert c['records'] == 2 and c['enrollments'] == 3
        alice = User.query.filter_by(email='alice@uni.edu').one()
        assert CourseAttendanceRecord.query.filter_by(student_id=alice.id).count() == 1


def test_restore_reuses_existing_accounts_instead_of_duplicating_them():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    restart(admin)
    with app.app_context():
        sid = Semester.query.filter(Semester.ended_at.isnot(None)).one().id
    restore(admin, sid)
    with app.app_context():
        assert User.query.filter_by(email='alice@uni.edu').count() == 1
        assert db.session.get(User, ids['alice']) is not None     # same account, same id


# ------------------------------------------------------------ upgrade path
def test_init_db_adds_the_new_columns_to_an_existing_database(tmp_path):
    path = tmp_path / 'old.db'
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE courses (
        id INTEGER PRIMARY KEY, course_code VARCHAR(20) NOT NULL UNIQUE,
        course_name VARCHAR(200) NOT NULL, description TEXT, schedule VARCHAR(100),
        teacher_id INTEGER NOT NULL, is_active BOOLEAN, created_at DATETIME)""")
    con.commit()
    con.close()

    class OldDbConfig(base.IntegrationConfig):
        SQLALCHEMY_DATABASE_URI = f'sqlite:///{path}'

    face_cache.reset_for_tests()
    app = create_app(OldDbConfig)
    assert init_database(app, log=lambda *_: None)
    assert init_database(app, log=lambda *_: None)            # safe to run twice
    with app.app_context():
        cols = {c['name'] for c in inspect(db.engine).get_columns('courses')}
        assert {'concluded_at', 'concluded_by'} <= cols
        assert 'semesters' in inspect(db.engine).get_table_names()
