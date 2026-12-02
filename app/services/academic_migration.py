"""One-time, repeatable upgrade of an existing database to the academic model.

Run through ``python run.py init-db`` (or ``flask --app wsgi init-db``). Every
step checks whether it has already been done, so running it again is harmless.

What it does, and what it NEVER does
------------------------------------
* NEVER drops a table, never deletes a row, never rewrites an existing column.
* Renames the old ``semesters`` table (the snapshots made by the former
  "restart semester" feature) to ``semester_archives`` so the name is free for
  the real academic calendar. Rows are untouched.
* Adds NULLABLE columns only (ALTER TABLE ... ADD COLUMN).
* Creates one placeholder academic session ("Legacy Records") with one
  placeholder semester, and turns every existing course into an official
  catalogue entry + lecturer assignment + ONE offering in that semester.
* Copies every ``course_enrollments`` row into ``student_course_registrations``
  (the old table stays as read-only history, with its ids kept in
  ``legacy_enrollment_id``), and points existing attendance sessions and
  registration links at their offering.
"""
from datetime import timedelta

from sqlalchemy import inspect, text

from ..extensions import db
from ..models import (
    AcademicSession, AttendanceSession, Course, CourseAssignment, CourseEnrollment,
    CourseEnrollmentRequest, CourseEnrollmentToken, CourseOffering, Semester,
    StudentCourseRegistration,
)
from ..timeutil import today_local, utcnow
from .academic import LEGACY_SESSION_NAME


LEGACY_SEMESTER_NAME = 'First Semester'

# Columns added after the first releases. create_all() never alters existing tables.
NEW_COLUMNS = [
    ('courses', 'concluded_at', 'TIMESTAMP'),
    ('courses', 'concluded_by', 'INTEGER'),
    ('courses', 'credit_units', 'INTEGER'),
    ('courses', 'academic_level', 'VARCHAR(10)'),
    ('courses', 'department', 'VARCHAR(120)'),
    ('courses', 'status', "VARCHAR(20) NOT NULL DEFAULT 'active'"),
    ('invite_codes', 'semester_id', 'INTEGER REFERENCES semesters (id)'),
    ('attendance_sessions', 'course_offering_id', 'INTEGER REFERENCES course_offerings (id)'),
    ('course_enrollment_tokens', 'course_offering_id', 'INTEGER REFERENCES course_offerings (id)'),
    ('course_enrollment_tokens', 'revoked_at', 'TIMESTAMP'),
    ('course_enrollment_tokens', 'revoked_by', 'INTEGER'),
]


def rename_legacy_semesters_table(log=print):
    """Old schema: semesters(name, started_at, ended_at, payload...). New schema has
    academic_session_id. Must run BEFORE create_all()."""
    insp = inspect(db.engine)
    if 'semesters' not in insp.get_table_names():
        return False
    cols = {c['name'] for c in insp.get_columns('semesters')}
    if 'academic_session_id' in cols:
        return False                                   # already the new table
    if 'semester_archives' in insp.get_table_names():
        raise RuntimeError("Both 'semesters' (old layout) and 'semester_archives' exist; "
                           "resolve this by hand before upgrading.")
    db.session.execute(text('ALTER TABLE semesters RENAME TO semester_archives'))
    if db.engine.dialect.name == 'postgresql':
        # Renaming a table keeps the old index/sequence names; free them for the new table.
        db.session.execute(text('ALTER INDEX IF EXISTS semesters_pkey RENAME TO semester_archives_pkey'))
        db.session.execute(text('ALTER SEQUENCE IF EXISTS semesters_id_seq RENAME TO semester_archives_id_seq'))
    db.session.commit()
    log("  ~ renamed old table 'semesters' -> 'semester_archives' (rows untouched)")
    return True


def add_missing_columns(log=print):
    insp = inspect(db.engine)
    tables = set(insp.get_table_names())
    for table, column, ddl in NEW_COLUMNS:
        if table not in tables:
            continue
        existing = {c['name'] for c in insp.get_columns(table)}
        if column in existing:
            continue
        ddl_sql = ddl
        if db.engine.dialect.name == 'sqlite':
            ddl_sql = ddl.replace('DEFAULT FALSE', 'DEFAULT 0')
        db.session.execute(text(f'ALTER TABLE {table} ADD COLUMN {column} {ddl_sql}'))
        db.session.commit()
        log(f'  + added column {table}.{column}')


def widen_token_column(log=print):
    """PostgreSQL only: new registration links are longer than the old 10 characters."""
    if db.engine.dialect.name != 'postgresql':
        return
    insp = inspect(db.engine)
    for col in insp.get_columns('course_enrollment_tokens'):
        if col['name'] == 'token_code' and getattr(col['type'], 'length', None) and col['type'].length < 64:
            db.session.execute(text(
                'ALTER TABLE course_enrollment_tokens ALTER COLUMN token_code TYPE VARCHAR(64)'))
            db.session.commit()
            log('  ~ widened course_enrollment_tokens.token_code to VARCHAR(64)')


def replace_per_course_active_session_index(log=print):
    """One active attendance session per OFFERING (was per course). An index holds no data."""
    db.session.execute(text('DROP INDEX IF EXISTS uq_one_active_session_per_course'))
    db.session.execute(text(
        'CREATE UNIQUE INDEX IF NOT EXISTS uq_one_active_session_per_offering '
        "ON attendance_sessions (course_offering_id) WHERE status = 'active'"))
    db.session.commit()


def _legacy_semester():
    session = AcademicSession.query.filter_by(name=LEGACY_SESSION_NAME).first()
    if session is None:
        first = db.session.query(db.func.min(Course.created_at)).scalar()
        start = first.date() if first else today_local()
        end = max(today_local(), start) + timedelta(days=1)
        session = AcademicSession(name=LEGACY_SESSION_NAME, start_date=start, end_date=end, status='active')
        db.session.add(session)
        db.session.flush()
    semester = Semester.query.filter_by(academic_session_id=session.id).first()
    if semester is None:
        semester = Semester(academic_session_id=session.id, semester_name=LEGACY_SEMESTER_NAME,
                            start_date=session.start_date, end_date=session.end_date,
                            status='active', registration_open=True)
        db.session.add(semester)
        db.session.flush()
    return semester


def migrate_legacy_data(log=print):
    """Courses -> catalogue + assignment + offering; enrollments -> registrations.

    Does nothing on a database that has no courses, and does nothing for rows that
    were already converted."""
    courses = Course.query.order_by(Course.id).all()
    unconverted = [c for c in courses if not CourseOffering.query.filter_by(course_id=c.id).first()]
    pending_links = CourseEnrollmentToken.query.filter(CourseEnrollmentToken.course_offering_id.is_(None)).count()
    pending_sessions = AttendanceSession.query.filter(AttendanceSession.course_offering_id.is_(None)).count()
    legacy_enrolled_ids = {r[0] for r in db.session.query(StudentCourseRegistration.legacy_enrollment_id)
                           .filter(StudentCourseRegistration.legacy_enrollment_id.isnot(None)).all()}
    pending_enrollments = [e for e in CourseEnrollment.query.all() if e.id not in legacy_enrolled_ids]
    if not (unconverted or pending_links or pending_sessions or pending_enrollments):
        return {'offerings': 0, 'registrations': 0, 'sessions': 0, 'links': 0}
    if not courses:
        return {'offerings': 0, 'registrations': 0, 'sessions': 0, 'links': 0}

    semester = _legacy_semester()
    made_offerings = 0
    for course in courses:
        if course.status is None:
            course.status = 'active'
        if not CourseAssignment.query.filter_by(course_id=course.id, lecturer_id=course.teacher_id).first():
            db.session.add(CourseAssignment(course_id=course.id, lecturer_id=course.teacher_id))
        if not CourseOffering.query.filter_by(course_id=course.id, lecturer_id=course.teacher_id,
                                              semester_id=semester.id).first():
            concluded = course.concluded_at is not None
            db.session.add(CourseOffering(
                course_id=course.id, lecturer_id=course.teacher_id, semester_id=semester.id,
                status='concluded' if concluded else 'open', requires_approval=False,
                created_at=course.created_at or utcnow(),
                concluded_at=course.concluded_at, concluded_by=course.concluded_by))
            made_offerings += 1
    db.session.flush()

    offering_by_course = {o.course_id: o for o in CourseOffering.query.filter_by(semester_id=semester.id).all()}

    sessions = 0
    for s in AttendanceSession.query.filter(AttendanceSession.course_offering_id.is_(None)).all():
        off = offering_by_course.get(s.course_id)
        if off:
            s.course_offering_id = off.id
            sessions += 1

    links = 0
    for t in CourseEnrollmentToken.query.filter(CourseEnrollmentToken.course_offering_id.is_(None)).all():
        off = offering_by_course.get(t.course_id)
        if off:
            t.course_offering_id = off.id
            links += 1

    regs = 0
    seen = {(r.student_id, r.course_offering_id) for r in StudentCourseRegistration.query.all()}
    for e in pending_enrollments:
        off = offering_by_course.get(e.course_id)
        if not off or (e.student_id, off.id) in seen:
            continue
        db.session.add(StudentCourseRegistration(
            student_id=e.student_id, course_offering_id=off.id, registration_type='regular',
            approval_status='approved' if (e.status or 'active') == 'active' else 'withdrawn',
            registered_at=e.enrolled_at or utcnow(), legacy_enrollment_id=e.id,
            remarks='Migrated from course enrollment'))
        seen.add((e.student_id, off.id))
        regs += 1
    for r in CourseEnrollmentRequest.query.filter(CourseEnrollmentRequest.status.in_(('pending', 'rejected'))).all():
        off = offering_by_course.get(r.course_id)
        if not off or (r.student_id, off.id) in seen:
            continue
        db.session.add(StudentCourseRegistration(
            student_id=r.student_id, course_offering_id=off.id, registration_type='regular',
            approval_status=r.status, registered_at=r.requested_at or utcnow(),
            reviewed_at=r.reviewed_at, reviewed_by=r.reviewed_by, remarks=(r.remarks or 'Migrated request')[:200]))
        seen.add((r.student_id, off.id))
        regs += 1
    db.session.commit()
    result = {'offerings': made_offerings, 'registrations': regs, 'sessions': sessions, 'links': links}
    log(f'  ~ academic migration: {made_offerings} offering(s), {regs} registration(s), '
        f'{sessions} attendance session(s), {links} link(s) converted into "{LEGACY_SESSION_NAME}"')
    return result


def verify(log=print):
    """Read-only checks. Returns a list of problems (empty = everything adds up)."""
    problems = []
    n_enroll = CourseEnrollment.query.count()
    n_mig = StudentCourseRegistration.query.filter(StudentCourseRegistration.legacy_enrollment_id.isnot(None)).count()
    if n_enroll != n_mig:
        problems.append(f'course_enrollments has {n_enroll} rows but only {n_mig} were migrated.')
    orphan_s = AttendanceSession.query.filter(AttendanceSession.course_offering_id.is_(None)).count()
    if orphan_s:
        problems.append(f'{orphan_s} attendance session(s) have no course offering.')
    orphan_t = CourseEnrollmentToken.query.filter(CourseEnrollmentToken.course_offering_id.is_(None)).count()
    if orphan_t:
        problems.append(f'{orphan_t} registration link(s) have no course offering (old links; they will be refused).')
    no_off = [c.course_code for c in Course.query.all() if not CourseOffering.query.filter_by(course_id=c.id).first()]
    if no_off:
        problems.append('Courses without any offering: ' + ', '.join(no_off))
    mismatched = db.session.query(AttendanceSession).join(
        CourseOffering, CourseOffering.id == AttendanceSession.course_offering_id
    ).filter(CourseOffering.course_id != AttendanceSession.course_id).count()
    if mismatched:
        problems.append(f'{mismatched} attendance session(s) point at an offering of a different course.')
    log(f'  verify: enrollments={n_enroll} migrated={n_mig} sessions_without_offering={orphan_s} '
        f'links_without_offering={orphan_t} problems={len(problems)}')
    return problems


def run_all(log=print):
    """Order matters: rename first, create the new tables, then columns, then data."""
    rename_legacy_semesters_table(log)
    db.create_all()
    add_missing_columns(log)
    widen_token_column(log)
    replace_per_course_active_session_index(log)
    result = migrate_legacy_data(log)
    return result
