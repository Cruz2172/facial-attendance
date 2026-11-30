"""Admin data management: bulk deletes, semester restart, archive and restore.

Everything here changes the session but NEVER commits: the calling route owns
the transaction (one commit, or one rollback if anything fails). Functions that
remove face photos return the file names so the caller can delete the files
only AFTER the commit succeeded.

Archive format
--------------
A closed semester keeps a JSON snapshot in ``Semester.payload`` (zlib-compressed,
base64). It holds the courses, rosters, sessions and attendance records plus the
identity fields of the people involved (name, e-mail, student ID). It does NOT
hold face templates or photos, so archiving never duplicates biometric data and
deleting a person's face data really removes it. Restoring an account that no
longer exists therefore brings back the name, e-mail and attendance history, and
the student simply enrols their face again.
"""
import base64
import csv
import io
import json
import zlib
from datetime import date, datetime, time

from ..extensions import db
from ..models import (
    AttendanceRecord, AttendanceSession, Course, CourseAttendanceRecord,
    CourseEnrollment, CourseEnrollmentRequest, CourseEnrollmentToken,
    InviteCode, Semester, Student, User,
)
from ..timeutil import utcnow
from ..utils import _chunked

SNAPSHOT_VERSION = 1


# ─────────────────────────────────────────────────────────────
# Low-level deletes (bulk, chunked for SQLite's variable limit)
# ─────────────────────────────────────────────────────────────

def _delete_sessions(session_ids):
    """Attendance sessions and their attendance records."""
    for batch in _chunked(session_ids):
        CourseAttendanceRecord.query.filter(
            CourseAttendanceRecord.session_id.in_(batch)
        ).delete(synchronize_session=False)
        AttendanceSession.query.filter(
            AttendanceSession.id.in_(batch)
        ).delete(synchronize_session=False)


def delete_courses_by_ids(course_ids):
    """Courses plus everything that hangs off them. Returns the number of courses."""
    course_ids = list(course_ids)
    for batch in _chunked(course_ids):
        session_ids = [row[0] for row in db.session.query(AttendanceSession.id).filter(
            AttendanceSession.course_id.in_(batch)).all()]
        _delete_sessions(session_ids)
        CourseEnrollmentRequest.query.filter(
            CourseEnrollmentRequest.course_id.in_(batch)).delete(synchronize_session=False)
        CourseEnrollment.query.filter(
            CourseEnrollment.course_id.in_(batch)).delete(synchronize_session=False)
        CourseEnrollmentToken.query.filter(
            CourseEnrollmentToken.course_id.in_(batch)).delete(synchronize_session=False)
        Course.query.filter(Course.id.in_(batch)).delete(synchronize_session=False)
    return len(course_ids)


def _ids_with_role(role, user_ids=None):
    """Ids of accounts with this role (all of them, or only those in user_ids)."""
    if user_ids is None:
        return [row[0] for row in db.session.query(User.id).filter(User.role == role).all()]
    found = []
    for batch in _chunked(list(user_ids)):
        found.extend(row[0] for row in db.session.query(User.id).filter(
            User.id.in_(batch), User.role == role).all())
    return found


def purge_users(user_ids):
    """Remove accounts and every row that points at them.

    The caller must already have removed the courses these users teach
    (``Course.teacher_id`` is NOT NULL). Admin accounts are refused here as a
    last line of defence. Returns (count_removed, face_image_names).
    """
    safe_ids = []
    for batch in _chunked(list(user_ids)):
        safe_ids.extend(row[0] for row in db.session.query(User.id).filter(
            User.id.in_(batch), User.role != 'admin').all())
    user_ids = safe_ids

    face_images = []
    for batch in _chunked(user_ids):
        profiles = Student.query.filter(Student.user_id.in_(batch)).all()
        student_numbers = [p.student_id for p in profiles]
        face_images.extend(p.face_image for p in profiles if p.face_image)

        for nums in _chunked(student_numbers):
            AttendanceRecord.query.filter(
                AttendanceRecord.student_id.in_(nums)).delete(synchronize_session=False)

        CourseAttendanceRecord.query.filter(
            CourseAttendanceRecord.student_id.in_(batch)).delete(synchronize_session=False)
        CourseEnrollment.query.filter(
            CourseEnrollment.student_id.in_(batch)).delete(synchronize_session=False)
        CourseEnrollmentRequest.query.filter(
            CourseEnrollmentRequest.student_id.in_(batch)).delete(synchronize_session=False)
        CourseEnrollmentRequest.query.filter(
            CourseEnrollmentRequest.reviewed_by.in_(batch)).update(
            {'reviewed_by': None}, synchronize_session=False)
        Student.query.filter(Student.user_id.in_(batch)).delete(synchronize_session=False)

        # Sessions started by these users on courses that are staying.
        started = [row[0] for row in db.session.query(AttendanceSession.id).filter(
            AttendanceSession.created_by.in_(batch)).all()]
        _delete_sessions(started)

        CourseEnrollmentToken.query.filter(
            CourseEnrollmentToken.created_by.in_(batch)).delete(synchronize_session=False)
        InviteCode.query.filter(InviteCode.used_by.in_(batch)).update(
            {'used_by': None}, synchronize_session=False)
        InviteCode.query.filter(InviteCode.created_by.in_(batch)).delete(
            synchronize_session=False)
        User.query.filter(User.id.in_(batch)).delete(synchronize_session=False)

    return len(user_ids), face_images


def delete_students(user_ids=None):
    """Delete the given student accounts, or ALL students when user_ids is None.
    Returns (students_removed, face_image_names)."""
    return purge_users(_ids_with_role('student', user_ids))


def delete_teachers(user_ids=None):
    """Delete teacher accounts AND the courses they teach (with all sessions,
    rosters and attendance). All teachers when user_ids is None.
    Returns (teachers_removed, courses_removed, face_image_names)."""
    teacher_ids = _ids_with_role('teacher', user_ids)
    course_ids = []
    for batch in _chunked(teacher_ids):
        course_ids.extend(row[0] for row in db.session.query(Course.id).filter(
            Course.teacher_id.in_(batch)).all())
    courses_removed = delete_courses_by_ids(course_ids)
    removed, images = purge_users(teacher_ids)
    return removed, courses_removed, images


def delete_all_courses():
    course_ids = [row[0] for row in db.session.query(Course.id).all()]
    return delete_courses_by_ids(course_ids)


# ─────────────────────────────────────────────────────────────
# Current semester
# ─────────────────────────────────────────────────────────────

def get_current_semester():
    """The semester in progress; created on first use. It starts when the
    system was first used (the oldest account), which is what "used from"
    means on the archive list."""
    sem = (Semester.query.filter(Semester.ended_at.is_(None))
           .order_by(Semester.started_at.desc()).first())
    if sem is None:
        first_used = db.session.query(db.func.min(User.created_at)).scalar()
        sem = Semester(name='Semester 1', started_at=first_used or utcnow())
        db.session.add(sem)
        db.session.flush()
    return sem


def current_counts():
    """Live numbers for the semester page."""
    total_courses = Course.query.count()
    concluded = Course.query.filter(Course.concluded_at.isnot(None)).count()
    return {
        'courses': total_courses,
        'concluded_courses': concluded,
        'sessions': AttendanceSession.query.count(),
        'attendance_records': CourseAttendanceRecord.query.count(),
        'enrollments': CourseEnrollment.query.count(),
        'students': User.query.filter_by(role='student').count(),
        'teachers': User.query.filter_by(role='teacher').count(),
    }


def _has_semester_data():
    return bool(Course.query.first() or AttendanceSession.query.first()
                or CourseEnrollment.query.first())


# ─────────────────────────────────────────────────────────────
# Snapshot (build / pack / unpack)
# ─────────────────────────────────────────────────────────────

def _iso(value):
    return value.isoformat() if value else None


def build_snapshot():
    """Everything the current semester consists of, as plain JSON-able data."""
    courses = Course.query.order_by(Course.id).all()
    enrollments = CourseEnrollment.query.all()
    requests_ = CourseEnrollmentRequest.query.all()
    sessions = AttendanceSession.query.order_by(AttendanceSession.id).all()
    records = CourseAttendanceRecord.query.all()

    user_ids = {c.teacher_id for c in courses}
    user_ids.update(e.student_id for e in enrollments)
    user_ids.update(r.student_id for r in requests_)
    user_ids.update(r.student_id for r in records)
    user_ids.discard(None)

    users, profiles = [], []
    ids = list(user_ids)
    for batch in _chunked(ids):
        for u in User.query.filter(User.id.in_(batch)).all():
            users.append({
                'id': u.id, 'fullname': u.fullname, 'email': u.email,
                'password': u.password, 'role': u.role,
                'is_approved': bool(u.is_approved), 'created_at': _iso(u.created_at),
            })
        # Identity fields only -- NO face_encoding / face_image.
        for s in Student.query.filter(Student.user_id.in_(batch)).all():
            profiles.append({
                'user_id': s.user_id, 'student_id': s.student_id, 'fullname': s.fullname,
                'email': s.email, 'course': s.course, 'level': s.level,
            })

    return {
        'version': SNAPSHOT_VERSION,
        'users': users,
        'students': profiles,
        'courses': [{
            'id': c.id, 'course_code': c.course_code, 'course_name': c.course_name,
            'description': c.description, 'schedule': c.schedule,
            'teacher_id': c.teacher_id, 'is_active': bool(c.is_active),
            'created_at': _iso(c.created_at), 'concluded_at': _iso(c.concluded_at),
            'concluded_by': c.concluded_by,
        } for c in courses],
        'enrollments': [{
            'student_id': e.student_id, 'course_id': e.course_id,
            'enrolled_at': _iso(e.enrolled_at), 'status': e.status,
        } for e in enrollments],
        'requests': [{
            'student_id': r.student_id, 'course_id': r.course_id, 'status': r.status,
            'requested_at': _iso(r.requested_at), 'reviewed_at': _iso(r.reviewed_at),
            'reviewed_by': r.reviewed_by, 'remarks': r.remarks,
        } for r in requests_],
        'sessions': [{
            'id': s.id, 'course_id': s.course_id, 'session_date': _iso(s.session_date),
            'session_time': _iso(s.session_time), 'topic': s.topic, 'status': s.status,
            'created_by': s.created_by, 'created_at': _iso(s.created_at),
            'session_token': s.session_token,
        } for s in sessions],
        'records': [{
            'session_id': r.session_id, 'student_id': r.student_id,
            'marked_at': _iso(r.marked_at), 'face_confidence': r.face_confidence,
            'status': r.status, 'remarks': r.remarks,
        } for r in records],
    }


def pack_snapshot(snapshot):
    raw = json.dumps(snapshot, separators=(',', ':')).encode('utf-8')
    return base64.b64encode(zlib.compress(raw, 6)).decode('ascii')


def unpack_snapshot(payload):
    if not payload:
        return None
    return json.loads(zlib.decompress(base64.b64decode(payload)).decode('utf-8'))


def _summary_of(snapshot):
    total = len(snapshot['courses'])
    return {
        'courses': total,
        'concluded_courses': sum(1 for c in snapshot['courses'] if c.get('concluded_at')),
        'sessions': len(snapshot['sessions']),
        'attendance_records': len(snapshot['records']),
        'students': len({e['student_id'] for e in snapshot['enrollments']}),
        'teachers': len({c['teacher_id'] for c in snapshot['courses']}),
    }


# ─────────────────────────────────────────────────────────────
# Restart
# ─────────────────────────────────────────────────────────────

def _wipe_semester_data(keep_courses):
    CourseAttendanceRecord.query.delete(synchronize_session=False)
    AttendanceSession.query.delete(synchronize_session=False)
    CourseEnrollmentRequest.query.delete(synchronize_session=False)
    CourseEnrollment.query.delete(synchronize_session=False)
    CourseEnrollmentToken.query.delete(synchronize_session=False)
    if keep_courses:
        # Same course list, fresh semester: reopened and no longer "concluded".
        Course.query.update(
            {'concluded_at': None, 'concluded_by': None, 'is_active': True},
            synchronize_session=False)
    else:
        Course.query.delete(synchronize_session=False)


def archive_and_restart(archive_name, new_name, user_id, keep_courses=False,
                        delete_student_accounts=False):
    """Close the current semester (saving its data) and start a new one.

    Returns (archived_semester, new_semester, face_image_names).
    """
    current = get_current_semester()
    snapshot = build_snapshot()
    now = utcnow()

    current.name = (archive_name or current.name).strip()[:120] or current.name
    current.ended_at = now
    current.ended_by = user_id
    current.summary = json.dumps(_summary_of(snapshot))
    current.payload = pack_snapshot(snapshot)

    _wipe_semester_data(keep_courses)

    images = []
    if delete_student_accounts:
        _, images = delete_students()

    number = Semester.query.count() + 1
    fresh = Semester(name=(new_name or '').strip()[:120] or f'Semester {number}',
                     started_at=now)
    db.session.add(fresh)
    db.session.flush()
    return current, fresh, images


# ─────────────────────────────────────────────────────────────
# Restore
# ─────────────────────────────────────────────────────────────

def _dt(value):
    return datetime.fromisoformat(value) if value else None


def _d(value):
    return date.fromisoformat(value) if value else None


def _t(value):
    return time.fromisoformat(value) if value else None


def restore_semester(semester, user_id):
    """Make an archived semester the live one again.

    The semester currently running is archived first (unless it is empty), so
    nothing is lost. Accounts that still exist are reused (matched by e-mail);
    accounts that were deleted since are re-created WITHOUT face data.
    Returns a dict of counts for the confirmation message.
    """
    snapshot = unpack_snapshot(semester.payload)
    if snapshot is None:
        raise ValueError('This archive holds no data.')

    # 1. Put the running semester away.
    current = get_current_semester()
    archived_current = None
    if _has_semester_data():
        current_snapshot = build_snapshot()
        current.ended_at = utcnow()
        current.ended_by = user_id
        current.summary = json.dumps(_summary_of(current_snapshot))
        current.payload = pack_snapshot(current_snapshot)
        archived_current = current
    _wipe_semester_data(keep_courses=False)
    if archived_current is None:
        db.session.delete(current)       # empty placeholder, nothing to keep
    db.session.flush()

    # 2. Accounts: reuse by e-mail, re-create the missing ones (no face data).
    user_map, recreated = {}, 0
    for u in snapshot['users']:
        email = (u['email'] or '').strip().lower()
        existing = User.query.filter(db.func.lower(User.email) == email).first()
        if existing:
            user_map[u['id']] = existing.id
            continue
        fresh = User(fullname=u['fullname'], email=u['email'], password=u['password'],
                     role=u['role'], is_approved=u['is_approved'],
                     created_at=_dt(u['created_at']) or utcnow())
        db.session.add(fresh)
        db.session.flush()
        user_map[u['id']] = fresh.id
        recreated += 1

    # 3. Courses.
    course_objs = []
    for c in snapshot['courses']:
        obj = Course(
            course_code=c['course_code'], course_name=c['course_name'],
            description=c['description'], schedule=c['schedule'],
            teacher_id=user_map[c['teacher_id']], is_active=c['is_active'],
            created_at=_dt(c['created_at']) or utcnow(),
            concluded_at=_dt(c['concluded_at']), concluded_by=(
                user_map.get(c['concluded_by']) if c.get('concluded_by') else None),
        )
        course_objs.append((c['id'], obj))
    db.session.add_all([o for _, o in course_objs])
    db.session.flush()
    course_map = {old: obj.id for old, obj in course_objs}

    # 4. Sessions (a session that was still open is closed: it belongs to the past).
    session_objs = []
    for s in snapshot['sessions']:
        if s['course_id'] not in course_map:
            continue
        obj = AttendanceSession(
            course_id=course_map[s['course_id']], session_date=_d(s['session_date']),
            session_time=_t(s['session_time']), topic=s['topic'], status='closed',
            created_by=user_map.get(s['created_by'], user_id),
            created_at=_dt(s['created_at']) or utcnow(),
            session_token=s['session_token'],
        )
        session_objs.append((s['id'], obj))
    db.session.add_all([o for _, o in session_objs])
    db.session.flush()
    session_map = {old: obj.id for old, obj in session_objs}

    # 5. Rosters, requests, attendance.
    enrollment_rows = [{
        'student_id': user_map[e['student_id']], 'course_id': course_map[e['course_id']],
        'enrolled_at': _dt(e['enrolled_at']) or utcnow(), 'status': e['status'],
    } for e in snapshot['enrollments']
        if e['course_id'] in course_map and e['student_id'] in user_map]
    request_rows = [{
        'student_id': user_map[r['student_id']], 'course_id': course_map[r['course_id']],
        'status': r['status'], 'requested_at': _dt(r['requested_at']) or utcnow(),
        'reviewed_at': _dt(r['reviewed_at']),
        'reviewed_by': user_map.get(r['reviewed_by']) if r.get('reviewed_by') else None,
        'remarks': r['remarks'],
    } for r in snapshot['requests']
        if r['course_id'] in course_map and r['student_id'] in user_map]
    record_rows = [{
        'session_id': session_map[r['session_id']], 'student_id': user_map[r['student_id']],
        'marked_at': _dt(r['marked_at']) or utcnow(), 'face_confidence': r['face_confidence'],
        'status': r['status'], 'remarks': r['remarks'],
    } for r in snapshot['records']
        if r['session_id'] in session_map and r['student_id'] in user_map]

    if enrollment_rows:
        db.session.bulk_insert_mappings(CourseEnrollment, enrollment_rows)
    if request_rows:
        db.session.bulk_insert_mappings(CourseEnrollmentRequest, request_rows)
    if record_rows:
        db.session.bulk_insert_mappings(CourseAttendanceRecord, record_rows)

    # 6. The archive becomes the live semester again.
    semester.ended_at = None
    semester.ended_by = None
    semester.payload = None
    semester.summary = None
    semester.restored_at = utcnow()
    db.session.flush()

    return {
        'courses': len(course_objs), 'sessions': len(session_objs),
        'records': len(record_rows), 'recreated_accounts': recreated,
        'archived_previous': archived_current.name if archived_current else None,
    }


# ─────────────────────────────────────────────────────────────
# Read-only report of an archive (page + CSV)
# ─────────────────────────────────────────────────────────────

def build_archive_report(snapshot):
    """Per course: sessions held and, for each enrolled student, attendance."""
    users = {u['id']: u for u in snapshot['users']}
    profiles = {p['user_id']: p for p in snapshot['students']}
    sessions_by_course, session_course = {}, {}
    for s in snapshot['sessions']:
        sessions_by_course.setdefault(s['course_id'], []).append(s['id'])
        session_course[s['id']] = s['course_id']

    attended = {}
    for r in snapshot['records']:
        cid = session_course.get(r['session_id'])
        if cid is not None:
            key = (cid, r['student_id'])
            attended[key] = attended.get(key, 0) + 1

    roster = {}
    for e in snapshot['enrollments']:
        if e.get('status', 'active') == 'active':
            roster.setdefault(e['course_id'], []).append(e['student_id'])

    report = []
    for c in snapshot['courses']:
        total = len(sessions_by_course.get(c['id'], []))
        rows = []
        for uid in roster.get(c['id'], []):
            u = users.get(uid, {})
            p = profiles.get(uid, {})
            got = attended.get((c['id'], uid), 0)
            rows.append({
                'name': u.get('fullname') or p.get('fullname') or 'Unknown',
                'student_id': p.get('student_id', ''),
                'email': u.get('email', ''),
                'attended': got, 'total': total,
                'percentage': round(got / total * 100, 1) if total else 0,
            })
        rows.sort(key=lambda r: r['name'].lower())
        teacher = users.get(c['teacher_id'], {})
        report.append({
            'course_code': c['course_code'], 'course_name': c['course_name'],
            'teacher': teacher.get('fullname', 'Unknown'),
            'sessions': total, 'students': rows,
            'concluded_at': c.get('concluded_at'),
        })
    return report


def _csv_safe(value):
    """Stop spreadsheet formula injection from names typed by users."""
    text = '' if value is None else str(value)
    return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text


def archive_report_csv(semester, report):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['Semester', 'Period start', 'Period end', 'Course code', 'Course name',
                     'Lecturer', 'Course concluded', 'Student', 'Student ID', 'Email',
                     'Sessions held', 'Attended', 'Attendance %'])
    start = semester.started_at.strftime('%Y-%m-%d') if semester.started_at else ''
    end = semester.ended_at.strftime('%Y-%m-%d') if semester.ended_at else ''
    for course in report:
        concluded = (course['concluded_at'] or '')[:16].replace('T', ' ')
        base = [_csv_safe(semester.name), start, end, _csv_safe(course['course_code']),
                _csv_safe(course['course_name']), _csv_safe(course['teacher']), concluded]
        if not course['students']:
            writer.writerow(base + ['', '', '', course['sessions'], '', ''])
        for s in course['students']:
            writer.writerow(base + [_csv_safe(s['name']), _csv_safe(s['student_id']),
                                    _csv_safe(s['email']), s['total'], s['attended'],
                                    s['percentage']])
    return buf.getvalue()
