"""Account removal helpers and read-only access to LEGACY semester archives.

The destructive "restart semester" / "restore semester" operations that used to
live here are gone: the academic calendar (services/academic.py) now closes and
archives semesters by changing status flags only, so nothing is ever wiped.

What is left:

* ``delete_students`` / ``delete_teachers``: remove ONE person's account. A
  lecturer who has taught offerings cannot be deleted (the route refuses; the
  account should be deactivated), so no teaching history is ever lost.
* ``unpack_snapshot`` / ``build_archive_report`` / ``archive_report_csv``: view
  and export the snapshots the old restart feature stored in ``semester_archives``.

Everything here changes the session but NEVER commits: the calling route owns
the transaction. Functions that remove face photos return the file names so the
caller can delete the files only AFTER the commit succeeded.
"""
import base64
import csv
import io
import json
import zlib

from ..extensions import db
from ..models import (
    AttendanceRecord, AttendanceSession, Course, CourseAssignment, CourseAttendanceRecord,
    CourseEnrollment, CourseEnrollmentRequest, CourseEnrollmentToken, InviteCode,
    StudentCourseRegistration, Student, User,
)
from ..utils import _chunked


def _delete_sessions(session_ids):
    """Attendance sessions and their attendance records."""
    for batch in _chunked(session_ids):
        CourseAttendanceRecord.query.filter(
            CourseAttendanceRecord.session_id.in_(batch)
        ).delete(synchronize_session=False)
        AttendanceSession.query.filter(
            AttendanceSession.id.in_(batch)
        ).delete(synchronize_session=False)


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

    Lecturers who taught offerings must be refused by the caller beforehand.
    Admin accounts are refused here as a last line of defence. Returns (count_removed, face_image_names).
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
        StudentCourseRegistration.query.filter(
            StudentCourseRegistration.student_id.in_(batch)).delete(synchronize_session=False)
        CourseAssignment.query.filter(
            CourseAssignment.lecturer_id.in_(batch)).delete(synchronize_session=False)
        # Catalogue courses keep teacher_id as a plain reference; it must not dangle.
        Course.query.filter(Course.teacher_id.in_(batch)).update(
            {'teacher_id': _any_admin_id()}, synchronize_session=False)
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


def _any_admin_id():
    return db.session.query(User.id).filter(User.role == 'admin').order_by(User.id).limit(1).scalar()


def delete_students(user_ids):
    """Delete the given student accounts. Returns (students_removed, face_image_names)."""
    return purge_users(_ids_with_role('student', user_ids))


def delete_teachers(user_ids):
    """Delete lecturer accounts that taught nothing. Returns (removed, face_image_names)."""
    return purge_users(_ids_with_role('teacher', user_ids))


# ─────────────────────────────────────────────────────────────
# Legacy archives (read-only)
# ─────────────────────────────────────────────────────────────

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
