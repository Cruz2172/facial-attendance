"""Academic sessions, semesters, catalogue, offerings, registration links,
carryovers, attendance integration, semester closure and the legacy upgrade.

    DATABASE_URL=sqlite:// pytest tests/test_academic.py -q
"""
import os
import shutil
from datetime import date, timedelta

os.environ.setdefault('APP_ENV', 'development')
os.environ.setdefault('SECRET_KEY', 'test-secret-key-not-for-production')

import pytest  # noqa: E402
from sqlalchemy import inspect  # noqa: E402

import test_app_integration as base  # noqa: E402
from app import create_app, face_cache  # noqa: E402
from app.bootstrap import init_database  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    AcademicSession, AttendanceSession, AuditLog, Course, CourseAssignment, CourseAttendanceRecord,
    CourseEnrollment, CourseEnrollmentToken, CourseOffering, LecturerCode, Semester, SemesterArchive, Student,
    StudentCourseRegistration, User,
)
from app.services import academic  # noqa: E402
from app.services.academic import AcademicError  # noqa: E402
from app.timeutil import utcnow  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), 'fixtures', 'legacy_pre_academic.sqlite')


# ───────────────────────────── helpers ─────────────────────────────
def client_for(app, user_id, role):
    c = app.test_client()
    base.login_as(c, user_id, role)
    return c


def build():
    """base.build() (active session+semester, CS101 offering, Alice+Bob registered)
    plus an admin id, a 300-level student (Dan) with a face, and extra catalogue courses."""
    app, ids = base.build()
    with app.app_context():
        ids['admin'] = User.query.filter_by(role='admin').first().id
        dan = base.make_user('dan@uni.edu', 'Dan', 'student')
        base.make_student(dan, 'D004', base.ENC['carol'] * 0 + base.RNG.normal(0, 0.09, 128))
        Student.query.filter_by(user_id=dan.id).first().level = '300'
        math = Course(course_code='MTH201', course_name='Calculus II', teacher_id=ids['teacher'],
                      academic_level='200', credit_units=3, is_active=True)
        phy = Course(course_code='PHY101', course_name='Mechanics', teacher_id=ids['teacher'],
                     academic_level='100', credit_units=2, is_active=True)
        db.session.add_all([math, phy])
        db.session.flush()
        db.session.add(CourseAssignment(course_id=math.id, lecturer_id=ids['teacher']))
        db.session.commit()
        ids.update(dan=dan.id, math=math.id, phy=phy.id)
    return app, ids


def make_offering(app, ids, course_key='math', lecturer_key='teacher', requires_approval=False, semester=None):
    with app.app_context():
        off = CourseOffering(course_id=ids[course_key], lecturer_id=ids[lecturer_key],
                             semester_id=semester or ids['semester'], status='open',
                             requires_approval=requires_approval)
        db.session.add(off)
        db.session.commit()
        return off.id


def make_link(app, offering_id, actor_id, **kw):
    with app.app_context():
        actor = db.session.get(User, actor_id)
        off = db.session.get(CourseOffering, offering_id)
        token = academic.create_registration_link(actor, off, **kw)
        db.session.commit()
        return token.token_code


def regs(offering_id, student_id=None):
    q = StudentCourseRegistration.query.filter_by(course_offering_id=offering_id)
    if student_id:
        q = q.filter_by(student_id=student_id)
    return q.all()


# ───────────────────── administrator: sessions & semesters ─────────────────────
def test_admin_creates_session_semester_and_activates_in_order():
    app, ids = build()
    c = client_for(app, ids['admin'], 'admin')
    # the fixture session is active, so a new one cannot be activated yet
    r = c.post('/admin/academic/sessions/create',
               data={'name': '2027/2028', 'start_date': '2027-09-01', 'end_date': '2028-07-31'})
    assert r.status_code == 302
    with app.app_context():
        new = AcademicSession.query.filter_by(name='2027/2028').one()
        assert new.status == 'upcoming'
        sid = new.id
    c.post(f'/admin/academic/sessions/{sid}/activate')
    with app.app_context():
        assert db.session.get(AcademicSession, sid).status == 'upcoming'      # blocked: another is active
        assert AuditLog.query.filter(AuditLog.action == 'academic_session.create').count() == 1


def test_session_validation_rules():
    app, ids = build()
    with app.app_context():
        with pytest.raises(AcademicError):
            academic.create_academic_session('2026-2027', date(2030, 9, 1), date(2031, 7, 1))      # bad name
        with pytest.raises(AcademicError):
            academic.create_academic_session('2030/2032', date(2030, 9, 1), date(2031, 7, 1))      # not consecutive
        with pytest.raises(AcademicError):
            academic.create_academic_session('2030/2031', date(2031, 7, 1), date(2030, 9, 1))      # end before start
        with pytest.raises(AcademicError):
            academic.create_academic_session('2026/2027', date(2030, 9, 1), date(2031, 7, 1))      # duplicate name
        with pytest.raises(AcademicError):
            academic.create_academic_session('2028/2029', date(2027, 1, 1), date(2027, 3, 1))      # overlaps 2026/27
        ses = db.session.get(AcademicSession, ids['academic_session'])
        with pytest.raises(AcademicError):
            academic.create_semester(ses, 'First Semester', date(2026, 9, 1), date(2027, 1, 31))   # exists
        with pytest.raises(AcademicError):
            academic.create_semester(ses, 'Second Semester', date(2025, 1, 1), date(2025, 5, 1))   # outside session
        with pytest.raises(AcademicError):
            academic.create_semester(ses, 'Third Semester', date(2027, 2, 1), date(2027, 6, 1))    # bad name


def test_only_one_active_semester_unless_configured():
    app, ids = build()
    with app.app_context():
        ses = db.session.get(AcademicSession, ids['academic_session'])
        second = academic.create_semester(ses, 'Second Semester', date(2027, 2, 1), date(2027, 6, 30))
        with pytest.raises(AcademicError, match='still active'):
            academic.activate_semester(second)
        app.config['ALLOW_CONCURRENT_ACADEMIC_PERIODS'] = True
        academic.activate_semester(second)
        assert second.status == 'active'


def test_non_admin_cannot_reach_academic_management():
    app, ids = build()
    for uid, role in ((ids['teacher'], 'teacher'), (ids['alice'], 'student')):
        c = client_for(app, uid, role)
        assert c.get('/admin/academic/').status_code in (302, 403)
        assert c.post('/admin/academic/semesters/1/close').status_code in (302, 403)
    with app.app_context():
        assert db.session.get(Semester, ids['semester']).status == 'active'


# ───────────────────── catalogue & assignment ─────────────────────
def test_course_with_history_cannot_be_deleted_only_retired():
    app, ids = build()
    with app.app_context():
        with pytest.raises(AcademicError, match='history'):
            academic.delete_catalogue_course(db.session.get(Course, ids['course']))
        assert academic.delete_catalogue_course(db.session.get(Course, ids['phy']))   # never offered


# ───────────────────── lecturer offerings ─────────────────────
def test_lecturer_cannot_touch_another_lecturers_offering():
    app, ids = build()
    other = client_for(app, ids['other'], 'teacher')
    assert other.get(f"/offerings/{ids['offering']}").status_code == 302
    r = other.post(f"/offerings/{ids['offering']}/links", data={'max_uses': 5, 'expires_days': 3})
    assert r.status_code == 302
    r = other.post(f"/offerings/{ids['offering']}/end-semester")
    with app.app_context():
        assert CourseEnrollmentToken.query.filter_by(course_offering_id=ids['offering']).count() == 0
        assert db.session.get(CourseOffering, ids['offering']).status == 'open'
    assert other.get(f"/courses/session/{ids['session']}").status_code == 302
    r = other.post(f"/courses/session/{ids['session']}/manual-mark", data={'student_user_id': ids['alice']})
    assert r.status_code == 403


# ───────────────────── registration through the lecturer's link ─────────────────────
def test_carryover_is_accepted_without_review_when_levels_fit():
    app, ids = build()
    oid = make_offering(app, ids)             # MTH201 is level 200, Dan is level 300
    code = make_link(app, oid, ids['teacher'])
    c = client_for(app, ids['dan'], 'student')
    c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})
    with app.app_context():
        reg = regs(oid, ids['dan'])[0]
        assert (reg.registration_type, reg.approval_status) == ('carryover', 'approved')
        assert face_cache.get_roster_ids(oid)          # roster contains Dan's face now


def test_duplicate_registration_is_refused_and_does_not_burn_link_uses():
    app, ids = build()
    oid = make_offering(app, ids)
    code = make_link(app, oid, ids['teacher'])
    c = client_for(app, ids['dan'], 'student')
    c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})
    r = c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'}, follow_redirects=True)
    assert b'already registered' in r.data
    with app.app_context():
        assert len(regs(oid, ids['dan'])) == 1
        assert CourseEnrollmentToken.query.filter_by(token_code=code).one().used_count == 1


def test_link_rules_expiry_revocation_limit_and_invalid():
    app, ids = build()
    oid = make_offering(app, ids)
    c = client_for(app, ids['dan'], 'student')

    # invalid code
    r = c.post('/courses/enroll/not-a-real-token', data={'registration_type': 'regular'}, follow_redirects=True)
    assert b'not valid' in r.data
    # expired
    code = make_link(app, oid, ids['teacher'])
    with app.app_context():
        t = CourseEnrollmentToken.query.filter_by(token_code=code).one()
        t.expires_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
    r = c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'}, follow_redirects=True)
    assert b'expired' in r.data
    with app.app_context():
        assert regs(oid) == []
    # revoked by the lecturer
    code2 = make_link(app, oid, ids['teacher'])
    t = client_for(app, ids['teacher'], 'teacher')
    with app.app_context():
        tid = CourseEnrollmentToken.query.filter_by(token_code=code2).one().id
    t.post(f'/offerings/{oid}/links/{tid}/revoke')
    r = c.post(f'/courses/enroll/{code2}', data={'registration_type': 'carryover'}, follow_redirects=True)
    assert b'withdrawn' in r.data
    # another lecturer cannot revoke it
    code3 = make_link(app, oid, ids['teacher'])
    with app.app_context():
        tid3 = CourseEnrollmentToken.query.filter_by(token_code=code3).one().id
    client_for(app, ids['other'], 'teacher').post(f'/offerings/{oid}/links/{tid3}/revoke')
    with app.app_context():
        assert db.session.get(CourseEnrollmentToken, tid3).revoked_at is None
    # maximum uses
    code4 = make_link(app, oid, ids['teacher'], max_uses=1)
    c.post(f'/courses/enroll/{code4}', data={'registration_type': 'carryover'})
    r = client_for(app, ids['carol'], 'student').post(f'/courses/enroll/{code4}', data={'registration_type': 'carryover'},
                                                      follow_redirects=True)
    assert b'maximum' in r.data
    with app.app_context():
        assert len(regs(oid)) == 1


def test_possession_of_a_link_is_not_identity():
    app, ids = build()
    oid = make_offering(app, ids)
    code = make_link(app, oid, ids['teacher'])
    # a lecturer, an admin and an anonymous visitor can never register
    for uid, role in ((ids['teacher'], 'teacher'), (ids['admin'], 'admin')):
        client_for(app, uid, role).post(f'/courses/enroll/{code}', data={'registration_type': 'regular'})
    app.test_client().post(f'/courses/enroll/{code}', data={'registration_type': 'regular'})
    with app.app_context():
        assert regs(oid) == []
        # a student account without face enrollment is sent to enroll first
        faceless = base.make_user('faceless@uni.edu', 'Faceless', 'student')
        db.session.commit()
        fid = faceless.id
    c = client_for(app, fid, 'student')
    r = c.post(f'/courses/enroll/{code}', data={'registration_type': 'regular'})
    assert r.status_code == 302 and '/enroll' in r.headers['Location']
    with app.app_context():
        assert regs(oid) == []


def test_registration_requires_approval_and_roster_follows_the_decision():
    app, ids = build()
    oid = make_offering(app, ids, requires_approval=True)
    code = make_link(app, oid, ids['teacher'])
    client_for(app, ids['alice'], 'student').post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})
    with app.app_context():
        reg = regs(oid, ids['alice'])[0]
        assert reg.approval_status == 'pending'
        assert not academic.is_registered_and_approved(ids['alice'], oid)
        rid = reg.id
    # another lecturer cannot decide it
    client_for(app, ids['other'], 'teacher').post(f'/teacher/enrollment-requests/{rid}/approve')
    with app.app_context():
        assert db.session.get(StudentCourseRegistration, rid).approval_status == 'pending'
    client_for(app, ids['teacher'], 'teacher').post(f'/teacher/enrollment-requests/{rid}/approve')
    with app.app_context():
        assert academic.is_registered_and_approved(ids['alice'], oid)
        assert AuditLog.query.filter_by(action='registration.approve').count() == 1


def test_registration_windows_semester_flag_and_wrong_semester():
    app, ids = build()
    oid = make_offering(app, ids)
    code = make_link(app, oid, ids['teacher'])
    c = client_for(app, ids['dan'], 'student')
    # offering window not open yet
    with app.app_context():
        off = db.session.get(CourseOffering, oid)
        off.registration_open = utcnow() + timedelta(days=1)
        db.session.commit()
    assert b'not opened yet' in c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'},
                                       follow_redirects=True).data
    with app.app_context():
        off = db.session.get(CourseOffering, oid)
        off.registration_open = None
        db.session.get(Semester, ids['semester']).registration_open = False
        db.session.commit()
    assert b'registration period' in c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'},
                                            follow_redirects=True).data
    with app.app_context():
        assert regs(oid) == []


# ───────────────────── attendance integration ─────────────────────
def test_attendance_is_tied_to_the_offering_and_only_approved_students_count(monkeypatch):
    app, ids = build()
    math_off = make_offering(app, ids)
    code = make_link(app, math_off, ids['teacher'])
    client_for(app, ids['dan'], 'student').post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})
    t = client_for(app, ids['teacher'], 'teacher')
    t.post(f'/offerings/{math_off}/start-session', data={'topic': 'Intro'})
    with app.app_context():
        sess = AttendanceSession.query.filter_by(course_offering_id=math_off).one()
        assert sess.course_id == ids['math']
        sid = sess.id
    # Alice is registered for CS101 only -> she must not be markable on the MTH201 session
    r = base.scan(t, monkeypatch, sid, base.ENC['alice'])
    assert r.get_json()['success'] is False
    r = t.post(f'/courses/session/{sid}/manual-mark', data={'student_user_id': ids['alice']})
    with app.app_context():
        assert CourseAttendanceRecord.query.filter_by(session_id=sid, student_id=ids['alice']).count() == 0
    t.post(f'/courses/session/{sid}/manual-mark', data={'student_user_id': ids['dan']})
    t.post(f'/courses/session/{sid}/manual-mark', data={'student_user_id': ids['dan']})   # duplicate
    with app.app_context():
        assert CourseAttendanceRecord.query.filter_by(session_id=sid, student_id=ids['dan']).count() == 1
        # the CS101 session is untouched
        assert CourseAttendanceRecord.query.filter_by(session_id=ids['session']).count() == 0


def test_a_second_active_session_for_the_same_offering_is_refused():
    app, ids = build()
    t = client_for(app, ids['teacher'], 'teacher')
    t.post(f"/offerings/{ids['offering']}/start-session", data={'topic': 'again'})
    with app.app_context():
        assert AttendanceSession.query.filter_by(course_offering_id=ids['offering'], status='active').count() == 1


# ───────────────────── semester closure and the next semester ─────────────────────
def test_closing_a_semester_keeps_everything_and_blocks_new_activity(monkeypatch):
    app, ids = build()
    with app.app_context():
        db.session.add(CourseAttendanceRecord(session_id=ids['session'], student_id=ids['alice']))
        db.session.commit()
        before = dict(users=User.query.count(), students=Student.query.count(), courses=Course.query.count(),
                      regs=StudentCourseRegistration.query.count(), sessions=AttendanceSession.query.count(),
                      records=CourseAttendanceRecord.query.count(),
                      levels=sorted((s.student_id, s.level) for s in Student.query.all()),
                      faces=sorted(s.face_encoding for s in Student.query.all()))
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    with app.app_context():
        sem = db.session.get(Semester, ids['semester'])
        assert sem.status == 'closed' and sem.registration_open is False
        off = db.session.get(CourseOffering, ids['offering'])
        assert off.status == 'closed' and off.is_read_only
        assert db.session.get(AttendanceSession, ids['session']).status == 'closed'    # open session was closed
        after = dict(users=User.query.count(), students=Student.query.count(), courses=Course.query.count(),
                     regs=StudentCourseRegistration.query.count(), sessions=AttendanceSession.query.count(),
                     records=CourseAttendanceRecord.query.count(),
                     levels=sorted((s.student_id, s.level) for s in Student.query.all()),
                     faces=sorted(s.face_encoding for s in Student.query.all()))
        assert before == after
    t = client_for(app, ids['teacher'], 'teacher')
    # history is still viewable by lecturer and student
    assert t.get(f"/offerings/{ids['offering']}").status_code == 200
    assert t.get(f"/courses/session/{ids['session']}").status_code == 200
    assert client_for(app, ids['alice'], 'student').get(f"/student/course/{ids['offering']}").status_code == 200
    # but nothing new: sessions, links, manual marks, scans
    t.post(f"/offerings/{ids['offering']}/start-session", data={'topic': 'late'})
    r = t.post(f"/offerings/{ids['offering']}/links", data={'max_uses': 5, 'expires_days': 3})
    t.post(f"/courses/session/{ids['session']}/manual-mark", data={'student_user_id': ids['bob']})
    with app.app_context():
        assert AttendanceSession.query.filter_by(course_offering_id=ids['offering']).count() == 1
        assert CourseEnrollmentToken.query.filter_by(course_offering_id=ids['offering']).count() == 0
        assert CourseAttendanceRecord.query.filter_by(session_id=ids['session'], student_id=ids['bob']).count() == 0
    r = base.scan(t, monkeypatch, ids['session'], base.ENC['alice'])
    assert r.get_json()['success'] is False


def test_closed_semester_refuses_registration_until_admin_grants_exception():
    app, ids = build()
    oid = make_offering(app, ids)
    code = make_link(app, oid, ids['teacher'])
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    c = client_for(app, ids['dan'], 'student')
    r = c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'}, follow_redirects=True)
    assert b'closed' in r.data
    with app.app_context():
        assert regs(oid) == []
    admin.post(f'/admin/academic/offerings/{oid}/exception', data={'days': 3})
    c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})
    with app.app_context():
        assert len(regs(oid, ids['dan'])) == 1
        assert AuditLog.query.filter_by(action='offering.registration_exception').count() == 1


def test_new_semester_starts_clean_while_old_records_stay_and_students_can_retake():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/semesters/create",
               data={'semester_name': 'Second Semester', 'start_date': '2027-02-01', 'end_date': '2027-06-30'})
    with app.app_context():
        second = Semester.query.filter_by(semester_name='Second Semester').one()
        sid2 = second.id
    admin.post(f'/admin/academic/semesters/{sid2}/activate')
    with app.app_context():
        assert db.session.get(Semester, sid2).status == 'active'
    # the lecturer offers CS101 again; Alice registers again (a resit) in the new offering
    t = client_for(app, ids['teacher'], 'teacher')
    t.post('/teacher/offerings/new', data={'course_id': ids['course'], 'semester_id': sid2})
    with app.app_context():
        new_off = CourseOffering.query.filter_by(course_id=ids['course'], semester_id=sid2).one()
        new_id = new_off.id
    code = make_link(app, new_id, ids['teacher'])
    client_for(app, ids['alice'], 'student').post(f'/courses/enroll/{code}', data={'registration_type': 'resit'})
    with app.app_context():
        assert len(regs(ids['offering'], ids['alice'])) == 1          # old registration intact
        assert len(regs(new_id, ids['alice'])) == 1                   # new one added
        assert StudentCourseRegistration.query.filter_by(student_id=ids['alice']).count() == 2
        assert Student.query.filter_by(user_id=ids['alice']).one().level == '100'


def test_archived_records_are_protected_but_admin_can_correct_with_a_reason():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    admin.post(f"/admin/academic/semesters/{ids['semester']}/archive")
    with app.app_context():
        assert db.session.get(Semester, ids['semester']).status == 'archived'
        assert db.session.get(CourseOffering, ids['offering']).status == 'archived'
        reg = regs(ids['offering'], ids['alice'])[0]
        rid = reg.id
    # a lecturer cannot touch it, and nobody can reopen an archived semester
    client_for(app, ids['teacher'], 'teacher').post(f"/courses/session/{ids['session']}/manual-mark",
                                                    data={'student_user_id': ids['bob']})
    admin.post(f"/admin/academic/semesters/{ids['semester']}/reopen")
    with app.app_context():
        assert db.session.get(Semester, ids['semester']).status == 'archived'
        with pytest.raises(AcademicError):
            academic.grant_registration_exception(db.session.get(CourseOffering, ids['offering']), 3)
    # admin correction: needs a reason, is audited
    admin.post(f'/admin/academic/registrations/{rid}/correct',
               data={'registration_type': 'resit', 'approval_status': 'approved', 'reason': ''})
    with app.app_context():
        assert db.session.get(StudentCourseRegistration, rid).registration_type == 'regular'
    admin.post(f'/admin/academic/registrations/{rid}/correct',
               data={'registration_type': 'resit', 'approval_status': 'approved', 'reason': 'Typed wrong on the form'})
    with app.app_context():
        assert db.session.get(StudentCourseRegistration, rid).registration_type == 'resit'
        log = AuditLog.query.filter_by(action='registration.correct').one()
        assert 'Typed wrong on the form' in log.details


def test_lecturer_concluding_an_offering_and_admin_reopening_it():
    app, ids = build()
    t = client_for(app, ids['teacher'], 'teacher')
    t.post(f"/offerings/{ids['offering']}/end-semester")
    with app.app_context():
        off = db.session.get(CourseOffering, ids['offering'])
        assert off.status == 'concluded' and off.concluded_by == ids['teacher']
        assert db.session.get(AttendanceSession, ids['session']).status == 'closed'
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/offerings/{ids['offering']}/reopen")
    with app.app_context():
        assert db.session.get(CourseOffering, ids['offering']).status == 'open'


def test_deleting_a_lecturer_with_teaching_history_is_refused():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/teachers/{ids['teacher']}/delete")
    with app.app_context():
        assert db.session.get(User, ids['teacher']) is not None
        assert CourseOffering.query.count() == 1


def test_student_pages_show_registrations_types_and_status():
    app, ids = build()
    oid = make_offering(app, ids)
    code = make_link(app, oid, ids['teacher'])
    c = client_for(app, ids['dan'], 'student')
    c.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})
    page = c.get('/student/courses')
    assert page.status_code == 200 and b'MTH201' in page.data and b'Carryover' in page.data
    dash = c.get('/student/dashboard')
    assert dash.status_code == 200 and b'MTH201' in dash.data
    assert c.get('/student/attendance-history').status_code == 200
    assert c.get('/student/attendance-stats').status_code == 200
    assert c.get('/courses/browse', follow_redirects=True).status_code == 200


def test_all_main_pages_render_for_each_role():
    app, ids = build()
    pages = {
        'admin': ['/admin/academic/', f"/admin/academic/semesters/{ids['semester']}", '/admin/academic/catalogue',
                  '/admin/academic/audit', f"/admin/academic/offerings/{ids['offering']}/registrations",
                  '/records/', f"/records/course/{ids['offering']}", f"/records/student/{ids['alice']}",
                  '/admin/students', '/admin/teachers', '/admin/semesters', '/admin/dashboard',
                  '/attendance-report', f"/offerings/{ids['offering']}"],
        'teacher': ['/teacher/dashboard', '/teacher/offerings', '/teacher/offerings/new',
                    f"/offerings/{ids['offering']}", f"/offerings/{ids['offering']}/settings",
                    f"/offerings/{ids['offering']}/start-session", f"/courses/session/{ids['session']}",
                    '/teacher/manage-links', '/teacher/enrollment-requests', '/attendance-report',
                    f"/attendance-report/print/{ids['offering']}", '/courses/create', '/records/',
                    f"/records/course/{ids['offering']}", f"/records/student/{ids['alice']}"],
        'student': ['/student/dashboard', '/student/courses', f"/student/course/{ids['offering']}",
                    '/courses/enroll', '/courses/carryover', '/mark_attendance'],
    }
    uid = {'admin': ids['admin'], 'teacher': ids['teacher'], 'student': ids['alice']}
    for role, urls in pages.items():
        c = client_for(app, uid[role], role)
        for url in urls:
            r = c.get(url, follow_redirects=True)
            assert r.status_code == 200, (role, url, r.status_code)


# ───────────────────── upgrading a real pre-upgrade database ─────────────────────
def _upgraded_app(tmp_path):
    path = tmp_path / 'legacy.sqlite'
    shutil.copy(FIXTURE, path)

    class LegacyConfig(base.IntegrationConfig):
        SQLALCHEMY_DATABASE_URI = f'sqlite:///{path}'

    face_cache.reset_for_tests()
    app = create_app(LegacyConfig)
    return app, path


def test_upgrade_of_a_legacy_database_preserves_every_record(tmp_path):
    import sqlite3
    app, path = _upgraded_app(tmp_path)
    con = sqlite3.connect(path)
    before = {t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in
              ('users', 'students', 'courses', 'course_enrollments', 'attendance_sessions',
               'course_attendance_records', 'course_enrollment_tokens', 'semesters')}
    faces_before = sorted(r[0] for r in con.execute('SELECT face_encoding FROM students'))
    con.close()

    assert init_database(app, log=lambda *_: None)
    assert init_database(app, log=lambda *_: None)                 # second run changes nothing

    with app.app_context():
        assert User.query.count() == before['users']
        assert Student.query.count() == before['students']
        assert sorted(s.face_encoding for s in Student.query.all()) == faces_before
        assert Course.query.count() == before['courses']
        assert CourseEnrollment.query.count() == before['course_enrollments']       # old table untouched
        assert AttendanceSession.query.count() == before['attendance_sessions']
        assert CourseAttendanceRecord.query.count() == before['course_attendance_records']
        assert SemesterArchive.query.count() == before['semesters']                  # renamed, rows kept
        names = inspect(db.engine).get_table_names()
        assert 'semester_archives' in names and 'student_course_registrations' in names

        # every enrollment + the pending request became a registration; nothing lost
        assert StudentCourseRegistration.query.count() == before['course_enrollments'] + 1
        assert StudentCourseRegistration.query.filter_by(approval_status='pending').count() == 1
        assert AttendanceSession.query.filter(AttendanceSession.course_offering_id.is_(None)).count() == 0
        for sess in AttendanceSession.query.all():
            assert sess.offering.course_id == sess.course_id
        # one offering per course, in a clearly-labelled placeholder period
        assert CourseOffering.query.count() == before['courses']
        legacy = AcademicSession.query.filter_by(name='Legacy Records').one()
        assert legacy.semesters[0].status == 'active'
        # the concluded course stays concluded
        phy = Course.query.filter_by(course_code='PHY101').one()
        assert phy.offerings[0].status == 'concluded'
        # levels untouched
        assert sorted(s.level for s in Student.query.all()) == ['100', '200', '200', '300']


def test_old_links_and_attendance_keep_working_after_the_upgrade(tmp_path):
    app, path = _upgraded_app(tmp_path)
    init_database(app, log=lambda *_: None)
    with app.app_context():
        lecturer = User.query.filter_by(email='t1@uni.edu').one()
        student = User.query.filter_by(email='s4@uni.edu').one()        # had a PENDING request for CSC301
        lid, sid = lecturer.id, student.id
        old_session = AttendanceSession.query.filter_by(session_token='BBB222').one()
        old_id = old_session.id
    # the old 8-character link still opens the right offering
    c = client_for(app, sid, 'student')
    r = c.get('/courses/enroll/ABCD2345')
    assert r.status_code == 200 and b'CSC301' in r.data and b'Legacy Records' in r.data
    # the lecturer still sees the session that was active before the upgrade
    t = client_for(app, lid, 'teacher')
    assert t.get(f'/courses/session/{old_id}').status_code == 200
    assert t.get('/teacher/dashboard').status_code == 200


# ───────────────────── recovering from a mistaken close; guided page ─────────────────────
def test_closing_the_session_by_mistake_is_recoverable_by_reopening_the_semester():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/close")
    with app.app_context():
        assert db.session.get(AcademicSession, ids['academic_session']).status == 'closed'
        assert db.session.get(Semester, ids['semester']).status == 'closed'
    admin.post(f"/admin/academic/semesters/{ids['semester']}/reopen")       # used to be refused
    with app.app_context():
        assert db.session.get(AcademicSession, ids['academic_session']).status == 'active'
        assert db.session.get(Semester, ids['semester']).status == 'active'
        assert db.session.get(CourseOffering, ids['offering']).status == 'open'
        assert AuditLog.query.filter_by(action='academic_session.reopen').count() == 1


def test_a_closed_session_can_be_reopened_directly_but_not_an_archived_one():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/close")
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/reopen")
    with app.app_context():
        assert db.session.get(AcademicSession, ids['academic_session']).status == 'active'
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/close")
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/archive")
    admin.post(f"/admin/academic/sessions/{ids['academic_session']}/reopen")
    admin.post(f"/admin/academic/semesters/{ids['semester']}/reopen")
    with app.app_context():
        assert db.session.get(AcademicSession, ids['academic_session']).status == 'archived'
        assert db.session.get(Semester, ids['semester']).status == 'archived'


def test_legacy_placeholder_never_blocks_creating_the_real_session(tmp_path):
    app, path = _upgraded_app(tmp_path)
    init_database(app, log=lambda *_: None)
    with app.app_context():
        legacy = AcademicSession.query.filter_by(name='Legacy Records').one()
        legacy.end_date = date(2099, 1, 1)                      # even a very long placeholder
        db.session.commit()
        ses = academic.create_academic_session('2026/2027', date(2026, 9, 1), date(2027, 7, 31))
        assert ses.status == 'upcoming'
        with pytest.raises(AcademicError, match='overlap'):      # but real sessions still can't overlap
            academic.create_academic_session('2027/2028', date(2027, 1, 1), date(2027, 3, 1))


# ───────────────────── lecturers create their own courses ─────────────────────
def test_lecturer_creates_a_new_course_in_the_running_semester():
    app, ids = build()
    c = client_for(app, ids['other'], 'teacher')
    r = c.post('/teacher/offerings/new', data={'course_code': 'bio 110', 'course_name': 'Biology',
                                                'academic_level': '100L', 'credit_units': '3'})
    assert r.status_code == 302
    with app.app_context():
        course = Course.query.filter_by(course_code='BIO 110').one()
        assert (course.academic_level, course.credit_units) == ('100', 3)
        off = CourseOffering.query.filter_by(course_id=course.id).one()
        assert off.lecturer_id == ids['other'] and off.semester_id == ids['semester'] and off.status == 'open'
    # the same code again in the same semester is refused, not duplicated
    c.post('/teacher/offerings/new', data={'course_code': 'BIO 110', 'course_name': 'Biology'})
    with app.app_context():
        assert CourseOffering.query.filter_by(course_id=course.id).count() == 1


def test_two_lecturers_can_teach_the_same_course_code_separately():
    app, ids = build()
    client_for(app, ids['other'], 'teacher').post('/teacher/offerings/new',
                                                  data={'course_code': 'CS101', 'course_name': 'ignored'})
    with app.app_context():
        assert Course.query.filter_by(course_code='CS101').count() == 1
        assert CourseOffering.query.filter_by(course_id=ids['course']).count() == 2
        assert CourseOffering.query.filter_by(course_id=ids['course'], lecturer_id=ids['other']).one().id != ids['offering']


def test_lecturer_can_teach_a_previous_course_again_but_not_someone_elses():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'Second Semester', 'start_date': '2027-02-01',
                                                         'end_date': '2027-06-30', 'session_name': '2026/2027'})
    t = client_for(app, ids['teacher'], 'teacher')
    t.post('/teacher/offerings/new', data={'course_id': ids['course']})                  # taught before: fine
    with app.app_context():
        assert CourseOffering.query.filter_by(course_id=ids['course']).count() == 2
    other = client_for(app, ids['other'], 'teacher')
    other.post('/teacher/offerings/new', data={'course_id': ids['course']})            # never taught it: refused
    with app.app_context():
        assert CourseOffering.query.filter_by(course_id=ids['course'], lecturer_id=ids['other']).count() == 0


def test_no_course_can_be_created_without_a_running_semester():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/semesters/{ids['semester']}/close")
    c = client_for(app, ids['other'], 'teacher')
    c.post('/teacher/offerings/new', data={'course_code': 'ZZZ 100', 'course_name': 'Nope'})
    with app.app_context():
        assert Course.query.filter_by(course_code='ZZZ 100').count() == 0
    assert b'no running semester' in c.get('/teacher/offerings/new').data.lower()


# ───────────────────── admin: start the next semester, get its link ─────────────────────
def test_admin_cannot_start_a_semester_while_one_is_running():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'Second Semester', 'start_date': '2027-02-01',
                                                         'end_date': '2027-06-30', 'session_name': '2026/2027'})
    with app.app_context():
        assert Semester.query.count() == 1


def test_admin_starts_next_semesters_and_the_session_is_handled_automatically():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    # second semester of the same year joins the same session
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'Second Semester', 'start_date': '2027-02-01',
                                                         'end_date': '2027-06-30', 'session_name': '2026/2027'})
    with app.app_context():
        second = Semester.query.filter_by(semester_name='Second Semester').one()
        assert second.status == 'active' and second.registration_open
        assert second.academic_session_id == ids['academic_session']
        assert AcademicSession.query.count() == 1
        sid = second.id
    admin.post(f'/admin/academic/semesters/{sid}/close')
    # next year: a new session is created, the old one is closed, only one is active
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'First Semester', 'start_date': '2027-09-15',
                                                         'end_date': '2028-01-31', 'session_name': ''})
    with app.app_context():
        new = AcademicSession.query.filter_by(name='2027/2028').one()      # name derived from the start date
        assert new.status == 'active'
        assert db.session.get(AcademicSession, ids['academic_session']).status == 'closed'
        assert AcademicSession.query.filter_by(status='active').count() == 1
        assert Semester.query.filter_by(status='active').count() == 1
        # everything from the previous semesters is still there
        assert StudentCourseRegistration.query.count() == 2 and AttendanceSession.query.count() == 1


def test_each_semester_gets_a_student_link_and_a_new_link_replaces_the_old_one():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/link")
    with app.app_context():
        first = academic.active_semester_link().code
    admin.post(f"/admin/academic/semesters/{ids['semester']}/link")
    with app.app_context():
        second = academic.active_semester_link().code
    assert first != second
    anon = app.test_client()
    r = anon.post('/register', data={
        'fullname': 'New Kid', 'email': 'new@uni.edu', 'password': 'Password-123',
        'confirm_password': 'Password-123', 'invite_code': first}, follow_redirects=True)
    assert b'expired' in r.data.lower()
    with app.app_context():
        assert User.query.filter_by(email='new@uni.edu').count() == 0                      # old link is dead
    anon.post('/register', data={'fullname': 'New Kid', 'email': 'new@uni.edu', 'password': 'Password-123',
                                 'confirm_password': 'Password-123', 'invite_code': second})
    with app.app_context():
        kid = User.query.filter_by(email='new@uni.edu').one()
        assert kid.role == 'student' and kid.is_approved
    # ending the semester withdraws its link
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    with app.app_context():
        assert academic.active_semester_link() is None


def test_returning_student_opening_the_semester_link_goes_straight_to_adding_codes():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/semesters/{ids['semester']}/link")
    with app.app_context():
        code = academic.active_semester_link().code
    r = client_for(app, ids['alice'], 'student').get(f'/register?code={code}')
    assert r.status_code == 302 and r.headers['Location'].endswith('/courses/enroll')
    # logged out: after logging in they land on the add-code page
    anon = app.test_client()
    anon.get(f'/register?code={code}')
    r = anon.post('/login', data={'email': 'alice@uni.edu', 'password': 'Password-123'})
    assert r.headers['Location'].endswith('/courses/enroll')


# ───────────────────── student: several codes, one after another ─────────────────────
# ───────────────────── attendance records archive ─────────────────────
def _records_world(monkeypatch=None):
    app, ids = build()
    with app.app_context():
        s2 = AttendanceSession(course_id=ids['course'], course_offering_id=ids['offering'], topic='Week 2',
                               status='closed', created_by=ids['teacher'], session_token='TOK222')
        db.session.add(s2)
        db.session.flush()
        db.session.add(CourseAttendanceRecord(session_id=ids['session'], student_id=ids['alice']))
        db.session.add(CourseAttendanceRecord(session_id=s2.id, student_id=ids['alice']))
        db.session.add(CourseAttendanceRecord(session_id=s2.id, student_id=ids['bob']))
        db.session.commit()
    return app, ids


def test_course_records_show_name_regno_missed_and_percentage():
    app, ids = _records_world()
    t = client_for(app, ids['teacher'], 'teacher')
    page = t.get(f"/records/course/{ids['offering']}").data.decode()
    assert 'Alice' in page and 'Bob' in page and 'A001' in page
    assert '100.0%' in page and '50.0%' in page                       # Alice 2/2, Bob 1/2
    assert 'Missed' in page


def test_records_index_is_grouped_by_semester_and_collapsed_by_default():
    app, ids = _records_world()
    page = client_for(app, ids['teacher'], 'teacher').get('/records/').data.decode()
    assert '2026/2027 - First Semester' in page
    assert 'accordion-button collapsed' in page and 'CS101' in page


def test_search_by_name_or_registration_number_shows_the_whole_history():
    app, ids = _records_world()
    t = client_for(app, ids['teacher'], 'teacher')
    for query in ('alic', 'A001', 'a001'):
        page = t.get(f'/records/?q={query}').data.decode()
        assert 'Alice' in page and f"/records/student/{ids['alice']}" in page, query
    detail = t.get(f"/records/student/{ids['alice']}").data.decode()
    assert 'CS101' in detail and 'Week 1' in detail and 'Week 2' in detail and 'Present' in detail
    bob = t.get(f"/records/student/{ids['bob']}").data.decode()
    assert 'Absent' in bob                                              # Bob missed Week 1
    assert 'Alice' not in t.get('/records/?q=zzzz').data.decode().split('Search results')[-1]


def test_records_are_scoped_to_the_lecturers_own_courses_admin_sees_all():
    app, ids = _records_world()
    other = client_for(app, ids['other'], 'teacher')
    assert other.get(f"/records/course/{ids['offering']}").status_code == 302          # not theirs
    assert f"/records/student/{ids['alice']}" not in other.get('/records/?q=alice').data.decode()
    assert other.get(f"/records/student/{ids['alice']}").status_code == 302
    admin = client_for(app, ids['admin'], 'admin')
    assert f"/records/student/{ids['alice']}" in admin.get('/records/?q=alice').data.decode()
    assert b'Week 2' in admin.get(f"/records/student/{ids['alice']}").data
    # students cannot open the archive at all
    assert client_for(app, ids['alice'], 'student').get('/records/').status_code in (302, 403)


def test_records_survive_ending_the_semester_and_starting_the_next():
    app, ids = _records_world()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'Second Semester', 'start_date': '2027-02-01',
                                                         'end_date': '2027-06-30', 'session_name': '2026/2027'})
    t = client_for(app, ids['teacher'], 'teacher')
    page = t.get(f"/records/course/{ids['offering']}").data.decode()
    assert 'Alice' in page and '100.0%' in page
    index = t.get('/records/').data.decode()
    assert 'First Semester' in index


# ───────────────────── lecturer: courses are never "deleted" ─────────────────────
def test_lecturer_courses_stay_visible_when_the_semester_ends_and_can_be_brought_back():
    app, ids = build()
    with app.app_context():
        db.session.add(CourseOffering(course_id=ids['math'], lecturer_id=ids['teacher'],
                                      semester_id=ids['semester'], status='open'))
        db.session.commit()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    t = client_for(app, ids['teacher'], 'teacher')
    mine = t.get('/teacher/offerings').data.decode()
    assert 'CS101' in mine and 'MTH201' in mine and 'Your courses are safe' in mine
    assert 'safe' in t.get('/teacher/dashboard').data.decode().lower()
    assert 'CS101' in t.get('/records/').data.decode()                       # attendance archive still lists it
    # next semester starts: both courses can be brought back in one click, old records untouched
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'Second Semester', 'start_date': '2027-02-01',
                                                         'end_date': '2027-06-30', 'session_name': '2026/2027'})
    assert b'Bring all 2 back' in t.get('/teacher/offerings').data
    t.post('/teacher/offerings/repeat-all')
    with app.app_context():
        second = Semester.query.filter_by(semester_name='Second Semester').one()
        assert CourseOffering.query.filter_by(semester_id=second.id, lecturer_id=ids['teacher']).count() == 2
        assert CourseOffering.query.filter_by(semester_id=ids['semester']).count() == 2     # first semester unchanged
        assert StudentCourseRegistration.query.filter_by(course_offering_id=ids['offering']).count() == 2
    assert b'Bring all' not in t.get('/teacher/offerings').data                              # nothing left to bring
    # another lecturer cannot bring back someone else's courses
    client_for(app, ids['other'], 'teacher').post('/teacher/offerings/repeat-all')
    with app.app_context():
        assert CourseOffering.query.filter_by(lecturer_id=ids['other']).count() == 0


# ───────────────────── student: the course stays active after enrolling ─────────────────────
def test_student_course_stays_active_after_enrolling(monkeypatch):
    app, ids = build()
    oid = make_offering(app, ids)
    code = make_link(app, oid, ids['teacher'])
    stu = client_for(app, ids['dan'], 'student')
    stu.post(f'/courses/enroll/{code}', data={'registration_type': 'carryover'})

    def everywhere(client):
        for url in ('/student/dashboard', '/student/courses', '/courses/enroll'):
            page = client.get(url).data.decode()
            assert 'MTH201' in page and 'Approved' in page, url
        assert b'MTH201' in client.get(f'/student/course/{oid}').data
        assert b'MTH201' in client.get('/mark_attendance').data           # still selectable for attendance

    everywhere(stu)
    # it is still there after logging out and in again (stored in the database, not the session)
    fresh = app.test_client()
    assert fresh.post('/login', data={'email': 'dan@uni.edu', 'password': 'Password-123'}).status_code == 302
    everywhere(fresh)
    # and attendance works for it: the lecturer takes it, the student's record counts
    t = client_for(app, ids['teacher'], 'teacher')
    t.post(f'/offerings/{oid}/start-session', data={'topic': 'Intro'})
    with app.app_context():
        sid = AttendanceSession.query.filter_by(course_offering_id=oid).one().id
    t.post(f'/courses/session/{sid}/manual-mark', data={'student_user_id': ids['dan']})
    assert b'1/1' in fresh.get('/student/courses').data or b'100' in fresh.get('/student/courses').data
    everywhere(fresh)


def test_student_dashboard_keeps_showing_courses_after_the_semester_ends():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/semesters/{ids['semester']}/close")
    page = client_for(app, ids['alice'], 'student').get('/student/dashboard').data.decode()
    assert 'CS101' in page and '(ended)' in page                       # visible, honestly labelled
    assert 'CS101' in client_for(app, ids['alice'], 'student').get('/student/courses').data.decode()


# ───────────────────── the course code works out of the box ─────────────────────
def test_bringing_back_earlier_courses_also_creates_their_codes():
    app, ids = build()
    admin = client_for(app, ids['admin'], 'admin')
    admin.post(f"/admin/academic/semesters/{ids['semester']}/close")
    admin.post('/admin/academic/semesters/start', data={'semester_name': 'Second Semester', 'start_date': '2027-02-01',
                                                         'end_date': '2027-06-30', 'session_name': '2026/2027'})
    client_for(app, ids['teacher'], 'teacher').post('/teacher/offerings/repeat-all')
    with app.app_context():
        new = CourseOffering.query.filter(CourseOffering.course_id == ids['course'],
                                          CourseOffering.id != ids['offering']).one()
        assert [t for t in new.tokens if t.is_valid()]


def test_opening_an_older_course_creates_its_first_code():
    app, ids = build()
    with app.app_context():
        assert CourseEnrollmentToken.query.filter_by(course_offering_id=ids['offering']).count() == 0
    t = client_for(app, ids['teacher'], 'teacher')
    page = t.get(f"/offerings/{ids['offering']}").data.decode()
    with app.app_context():
        tok = CourseEnrollmentToken.query.filter_by(course_offering_id=ids['offering']).one()
        assert tok.token_code in page
    t.get(f"/offerings/{ids['offering']}")                                   # reopening does not make more
    with app.app_context():
        assert CourseEnrollmentToken.query.filter_by(course_offering_id=ids['offering']).count() == 1
    # an admin looking at it does not create codes on the lecturer's behalf
    app2, ids2 = build()
    client_for(app2, ids2['admin'], 'admin').get(f"/offerings/{ids2['offering']}")
    with app2.app_context():
        assert CourseEnrollmentToken.query.filter_by(course_offering_id=ids2['offering']).count() == 0


# ───────────────────── one step: type the code, you are registered ─────────────────────
# ───────────────────── teacher: one place to see and generate every course's code ─────────────────────
# ───────────────────── students who already have an account ─────────────────────
def test_registered_students_do_not_sign_up_again_they_log_in_and_add_codes():
    app, ids = build()
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/semesters/{ids['semester']}/link")
    with app.app_context():
        code = academic.active_semester_link().code
    anon = app.test_client()
    page = anon.get(f'/register?code={code}').data.decode()
    assert 'Already registered?' in page and 'Log in' in page                      # clear way out for returning students
    # their email is already taken, so signing up again is refused and nothing changes
    before = None
    with app.app_context():
        before = User.query.count()
    anon.post('/register', data={'fullname': 'Alice', 'email': 'alice@uni.edu', 'password': 'Password-123',
                                 'confirm_password': 'Password-123', 'invite_code': code})
    with app.app_context():
        assert User.query.count() == before
        faces_before = Student.query.filter_by(user_id=ids['alice']).count()
    # logging in takes them straight to adding courses; their face and earlier registrations are untouched
    r = anon.post('/login', data={'email': 'alice@uni.edu', 'password': 'Password-123'})
    assert r.headers['Location'].endswith('/courses/enroll')
    page = anon.get('/courses/enroll').data.decode()
    assert 'CS101' in page                                                          # earlier course still listed
    with app.app_context():
        assert faces_before == 1 and Student.query.filter_by(user_id=ids['alice']).count() == 1


# ───────────────────── ONE class code per lecturer + a separate Carryover menu ─────────────────────
def class_code(app, lecturer_id, semester_id):
    with app.app_context():
        lc = academic.ensure_lecturer_code(db.session.get(User, lecturer_id), db.session.get(Semester, semester_id))
        db.session.commit()
        return lc.code


def two_courses_for_teacher(app, ids):
    """CS101 (offered by the fixture) + MTH201 and PHY101 offered by the same lecturer."""
    math_off = make_offering(app, ids, 'math')
    phy_off = make_offering(app, ids, 'phy')
    return math_off, phy_off


def test_one_class_code_registers_a_student_for_all_the_lecturers_courses():
    app, ids = build()
    math_off, phy_off = two_courses_for_teacher(app, ids)
    other_off = make_offering(app, ids, 'phy', 'other')                 # a different lecturer's course
    code = class_code(app, ids['teacher'], ids['semester'])
    assert len(code) == 8 and code == code.upper()
    c = client_for(app, ids['carol'], 'student')
    r = c.post('/courses/enroll', data={'token_code': code.lower()}, follow_redirects=True)      # case does not matter
    assert b'Registered for 3 course(s)' in r.data
    with app.app_context():
        got = {x.course_offering_id: (x.registration_type, x.approval_status)
               for x in StudentCourseRegistration.query.filter_by(student_id=ids['carol']).all()}
        assert set(got) == {ids['offering'], math_off, phy_off}            # all of this lecturer's, none of the other's
        assert all(kind == 'regular' for kind, _ in got.values())
        assert LecturerCode.query.filter_by(code=code).one().used_count == 1
    page = c.get('/courses/enroll').data.decode()
    assert 'CS101' in page and 'MTH201' in page and 'PHY101' in page


def test_a_class_code_cannot_be_used_twice_by_the_same_student():
    app, ids = build()
    two_courses_for_teacher(app, ids)
    code = class_code(app, ids['teacher'], ids['semester'])
    c = client_for(app, ids['carol'], 'student')
    c.post('/courses/enroll', data={'token_code': code})
    r = c.post('/courses/enroll', data={'token_code': code}, follow_redirects=True)
    assert b'already registered for all' in r.data and b'cannot be used twice' in r.data
    with app.app_context():
        assert StudentCourseRegistration.query.filter_by(student_id=ids['carol']).count() == 3
        assert LecturerCode.query.filter_by(code=code).one().used_count == 1          # the second try did not count


def test_a_course_added_later_is_picked_up_by_the_same_code_without_duplicating_the_rest():
    app, ids = build()
    code = class_code(app, ids['teacher'], ids['semester'])
    c = client_for(app, ids['carol'], 'student')
    c.post('/courses/enroll', data={'token_code': code})
    make_offering(app, ids, 'math')                                          # lecturer adds MTH201 afterwards
    r = c.post('/courses/enroll', data={'token_code': code}, follow_redirects=True)
    assert b'Registered for 1 course(s)' in r.data and b'MTH201' in r.data
    with app.app_context():
        assert StudentCourseRegistration.query.filter_by(student_id=ids['carol']).count() == 2


def test_class_code_respects_approval_levels_and_closed_courses():
    app, ids = build()
    math_off = make_offering(app, ids, 'math', requires_approval=True)
    phy_off = make_offering(app, ids, 'phy')
    with app.app_context():
        db.session.get(CourseOffering, phy_off).status = 'concluded'            # a concluded course is not offered
        db.session.commit()
    code = class_code(app, ids['teacher'], ids['semester'])
    c = client_for(app, ids['dan'], 'student')                                   # a 300-level student
    c.post('/courses/enroll', data={'token_code': code})
    with app.app_context():
        got = {x.course_offering_id: x for x in StudentCourseRegistration.query.filter_by(student_id=ids['dan']).all()}
        assert set(got) == {ids['offering'], math_off}                           # PHY101 (concluded) skipped
        assert got[math_off].approval_status == 'pending'                        # lecturer approval required
        assert 'Level check' in (got[ids['offering']].remarks or '')             # 100-level course, 300-level student
        assert got[ids['offering']].approval_status == 'pending'
        assert Student.query.filter_by(user_id=ids['dan']).one().level == '300'  # level never changes


def test_class_code_rules_wrong_replaced_closed_and_identity():
    app, ids = build()
    code = class_code(app, ids['teacher'], ids['semester'])
    c = client_for(app, ids['carol'], 'student')
    assert b'not valid' in c.post('/courses/enroll', data={'token_code': 'ZZZZZZZZ'}, follow_redirects=True).data
    # the lecturer replaces the code: the old one is dead, the new one works
    t = client_for(app, ids['teacher'], 'teacher')
    t.post('/teacher/class-code/new')
    with app.app_context():
        new = academic.get_lecturer_code(ids['teacher'], db.session.get(Semester, ids['semester'])).code
    assert new != code
    assert b'replaced' in c.post('/courses/enroll', data={'token_code': code}, follow_redirects=True).data
    # nobody else can rotate it; a student/anon cannot register without the right account
    client_for(app, ids['other'], 'teacher').post('/teacher/class-code/new')
    with app.app_context():
        assert academic.get_lecturer_code(ids['teacher'], db.session.get(Semester, ids['semester'])).code == new
    app.test_client().post('/courses/enroll', data={'token_code': new})
    client_for(app, ids['teacher'], 'teacher').post('/courses/enroll', data={'token_code': new})
    with app.app_context():
        assert StudentCourseRegistration.query.filter_by(student_id=ids['carol']).count() == 0
        faceless = base.make_user('nf2@uni.edu', 'No Face', 'student')
        db.session.commit()
        fid = faceless.id
    r = client_for(app, fid, 'student').post('/courses/enroll', data={'token_code': new})
    assert r.status_code == 302 and r.headers['Location'].endswith('/enroll') and 'courses' not in r.headers['Location']
    # registration period closed -> refused
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/semesters/{ids['semester']}/registration", data={'open': '0'})
    r = c.post('/courses/enroll', data={'token_code': new}, follow_redirects=True)
    assert b'closed' in r.data
    with app.app_context():
        assert StudentCourseRegistration.query.filter_by(student_id=ids['carol']).count() == 0


def test_opening_the_class_code_link_shows_the_courses_then_registers():
    app, ids = build()
    two_courses_for_teacher(app, ids)
    code = class_code(app, ids['teacher'], ids['semester'])
    anon = app.test_client()
    r = anon.get(f'/courses/enroll/{code}')
    assert r.status_code == 302 and '/login' in r.headers['Location']
    r = anon.post('/login', data={'email': 'carol@uni.edu', 'password': 'Password-123'})
    assert r.headers['Location'].endswith(f'/courses/enroll/{code}')
    page = anon.get(f'/courses/enroll/{code}').data.decode()
    assert 'CS101' in page and 'MTH201' in page and 'PHY101' in page and 'Will be added' in page
    anon.post(f'/courses/enroll/{code}')
    with app.app_context():
        assert StudentCourseRegistration.query.filter_by(student_id=ids['carol']).count() == 3


# ───────────────────── Carryover menu: the code of ONE course ─────────────────────
def test_carryover_menu_registers_one_course_as_carryover():
    app, ids = build()
    oid = make_offering(app, ids, 'math')
    course_code = make_link(app, oid, ids['teacher'])
    c = client_for(app, ids['dan'], 'student')
    assert c.get('/courses/carryover').status_code == 200
    r = c.post('/courses/carryover', data={'token_code': course_code.lower()}, follow_redirects=True)
    assert b'Carryover registered: MTH201' in r.data
    with app.app_context():
        reg = regs(oid, ids['dan'])
        assert len(reg) == 1 and (reg[0].registration_type, reg[0].approval_status) == ('carryover', 'approved')
        assert Student.query.filter_by(user_id=ids['dan']).one().level == '300'
    assert b'MTH201' in c.get('/courses/carryover').data and b'MTH201' in c.get('/student/courses').data
    # registering it again is refused
    r = c.post('/courses/carryover', data={'token_code': course_code}, follow_redirects=True)
    assert b'cannot be registered twice' in r.data
    with app.app_context():
        assert len(regs(oid, ids['dan'])) == 1


def test_a_course_already_registered_through_the_class_code_cannot_be_registered_again_as_carryover():
    app, ids = build()
    code = class_code(app, ids['teacher'], ids['semester'])
    carry = make_link(app, ids['offering'], ids['teacher'])
    c = client_for(app, ids['carol'], 'student')
    c.post('/courses/enroll', data={'token_code': code})
    r = c.post('/courses/carryover', data={'token_code': carry}, follow_redirects=True)
    assert b'cannot be registered twice' in r.data
    with app.app_context():
        reg = regs(ids['offering'], ids['carol'])
        assert len(reg) == 1 and reg[0].registration_type == 'regular'


def test_each_kind_of_code_only_works_in_its_own_place_and_says_why():
    app, ids = build()
    class_c = class_code(app, ids['teacher'], ids['semester'])
    course_c = make_link(app, ids['offering'], ids['teacher'])
    c = client_for(app, ids['carol'], 'student')
    r = c.post('/courses/enroll', data={'token_code': course_c}, follow_redirects=True)          # course code on Add courses
    assert b'only for carryover' in r.data
    r = c.post('/courses/carryover', data={'token_code': class_c}, follow_redirects=True)        # class code on Carryover
    assert b"lecturer's class code" in r.data
    with app.app_context():
        assert StudentCourseRegistration.query.filter_by(student_id=ids['carol']).count() == 0
        from app.models import InviteCode
        invite = InviteCode(code='SIGNUPCODE12', role='student', created_by=ids['teacher'], is_teacher_invite=True)
        db.session.add(invite)
        db.session.commit()
    assert b'sign-up code' in c.post('/courses/enroll', data={'token_code': 'SIGNUPCODE12'}, follow_redirects=True).data
    assert b'sign-up code' in c.get('/courses/enroll/SIGNUPCODE12').data


def test_carryover_course_codes_follow_the_link_rules():
    app, ids = build()
    oid = make_offering(app, ids, 'math')
    code = make_link(app, oid, ids['teacher'])
    t = client_for(app, ids['teacher'], 'teacher')
    t.post(f'/offerings/{oid}/code/new')                         # lecturer replaces the course's carryover code
    c = client_for(app, ids['dan'], 'student')
    assert b'withdrawn' in c.post('/courses/carryover', data={'token_code': code}, follow_redirects=True).data
    with app.app_context():
        fresh = [x.token_code for x in db.session.get(CourseOffering, oid).tokens if x.is_valid()][0]
    c.post('/courses/carryover', data={'token_code': fresh})
    with app.app_context():
        assert len(regs(oid, ids['dan'])) == 1
    client_for(app, ids['admin'], 'admin').post(f"/admin/academic/semesters/{ids['semester']}/close")
    assert b'closed' in client_for(app, ids['carol'], 'student').post(
        '/courses/carryover', data={'token_code': fresh}, follow_redirects=True).data


def test_lecturer_sees_the_class_code_and_a_carryover_code_per_course():
    app, ids = build()
    two_courses_for_teacher(app, ids)
    t = client_for(app, ids['teacher'], 'teacher')
    page = t.get('/teacher/offerings').data.decode()
    code = class_code(app, ids['teacher'], ids['semester'])
    assert code in page and 'ONE CODE FOR ALL YOUR COURSES' in page and 'all 3 of your course' in page
    assert page.count('Carryover code') >= 3                                   # one per course card
    # a brand-new lecturer with no courses has no class code yet
    assert 'ONE CODE FOR ALL' not in client_for(app, ids['other'], 'teacher').get('/teacher/offerings').data.decode()
    # creating the first course creates the code
    client_for(app, ids['other'], 'teacher').post('/teacher/offerings/new', data={'course_code': 'ENG 507', 'course_name': 'SE'})
    assert 'ONE CODE FOR ALL' in client_for(app, ids['other'], 'teacher').get('/teacher/offerings').data.decode()
