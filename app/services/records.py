"""Read-only attendance records: by semester, by course, and by student.

Who sees what
-------------
* a lecturer sees only the offerings they teach (and so only the students registered in them);
* an administrator sees everything.

Nothing here changes data.
"""
from sqlalchemy import func, or_

from ..extensions import db
from ..models import (
    AttendanceSession, CourseAttendanceRecord, CourseOffering, Semester, Student,
    StudentCourseRegistration, User,
)
from . import academic

SEARCH_LIMIT = 40


def semesters_with_offerings(user):
    """[(semester, [offerings])] newest semester first; only semesters the user has courses in."""
    offerings = academic.offerings_for(user)
    by_sem = {}
    for o in offerings:
        by_sem.setdefault(o.semester_id, []).append(o)
    if not by_sem:
        return []
    sems = Semester.query.filter(Semester.id.in_(list(by_sem))).order_by(Semester.start_date.desc()).all()
    return [(s, sorted(by_sem[s.id], key=lambda o: o.course.course_code)) for s in sems]


def offering_counts(offering_ids):
    """{offering_id: (registered_students, sessions)} in two queries."""
    if not offering_ids:
        return {}
    regs = dict(db.session.query(StudentCourseRegistration.course_offering_id,
                                 func.count(StudentCourseRegistration.id))
                .filter(StudentCourseRegistration.course_offering_id.in_(offering_ids),
                        StudentCourseRegistration.approval_status == 'approved')
                .group_by(StudentCourseRegistration.course_offering_id).all())
    sess = dict(db.session.query(AttendanceSession.course_offering_id, func.count(AttendanceSession.id))
                .filter(AttendanceSession.course_offering_id.in_(offering_ids))
                .group_by(AttendanceSession.course_offering_id).all())
    return {oid: (regs.get(oid, 0), sess.get(oid, 0)) for oid in offering_ids}


def offering_rows(offering):
    """One row per approved student: name, reg number, attended, missed, percentage."""
    session_ids = [r[0] for r in db.session.query(AttendanceSession.id).filter_by(
        course_offering_id=offering.id).all()]
    total = len(session_ids)
    attended = {}
    if session_ids:
        attended = dict(db.session.query(CourseAttendanceRecord.student_id, func.count(CourseAttendanceRecord.id))
                        .filter(CourseAttendanceRecord.session_id.in_(session_ids))
                        .group_by(CourseAttendanceRecord.student_id).all())
    rows = []
    q = (db.session.query(StudentCourseRegistration, User, Student)
         .join(User, User.id == StudentCourseRegistration.student_id)
         .outerjoin(Student, Student.user_id == User.id)
         .filter(StudentCourseRegistration.course_offering_id == offering.id,
                 StudentCourseRegistration.approval_status == 'approved'))
    for reg, user, student in q.all():
        got = attended.get(user.id, 0)
        rows.append({
            'user_id': user.id, 'name': user.fullname,
            'reg_no': student.student_id if student else '—',
            'level': student.level if student else None,
            'type': reg.registration_type, 'attended': got,
            'missed': max(total - got, 0), 'total': total,
            'percentage': round(got / total * 100, 1) if total else 0,
        })
    rows.sort(key=lambda r: (r['name'] or '').lower())
    return rows, total


def search_students(user, text):
    """Students whose name or registration number contains ``text``."""
    text = (text or '').strip()
    if len(text) < 2:
        return []
    like = f'%{text}%'
    q = (db.session.query(User, Student)
         .join(Student, Student.user_id == User.id)
         .filter(User.role == 'student', or_(User.fullname.ilike(like), Student.student_id.ilike(like))))
    if user.role != 'admin':
        mine = db.session.query(StudentCourseRegistration.student_id).join(
            CourseOffering, CourseOffering.id == StudentCourseRegistration.course_offering_id
        ).filter(CourseOffering.lecturer_id == user.id)
        q = q.filter(User.id.in_(mine))
    return [{'user_id': u.id, 'name': u.fullname, 'reg_no': s.student_id, 'level': s.level,
             'department': s.course}
            for u, s in q.order_by(User.fullname).limit(SEARCH_LIMIT).all()]


def student_history(user, student_user_id):
    """Everything about one student that the viewer is allowed to see, grouped by semester."""
    student_user = db.session.get(User, student_user_id)
    if student_user is None or student_user.role != 'student':
        return None
    profile = Student.query.filter_by(user_id=student_user_id).first()

    q = (StudentCourseRegistration.query.filter_by(student_id=student_user_id)
         .join(CourseOffering, CourseOffering.id == StudentCourseRegistration.course_offering_id))
    if user.role != 'admin':
        q = q.filter(CourseOffering.lecturer_id == user.id)
        if q.first() is None:
            return None          # not this lecturer's student
    regs = q.all()

    offering_ids = [r.course_offering_id for r in regs]
    sessions = (AttendanceSession.query.filter(AttendanceSession.course_offering_id.in_(offering_ids))
                .order_by(AttendanceSession.session_date, AttendanceSession.session_time).all()
                if offering_ids else [])
    marked = {}
    if sessions:
        for rec in CourseAttendanceRecord.query.filter(
                CourseAttendanceRecord.student_id == student_user_id,
                CourseAttendanceRecord.session_id.in_([s.id for s in sessions])).all():
            marked[rec.session_id] = rec
    sessions_by_offering = {}
    for s in sessions:
        sessions_by_offering.setdefault(s.course_offering_id, []).append(s)

    groups = {}
    for reg in regs:
        off = reg.offering
        items = []
        got = 0
        for s in sessions_by_offering.get(off.id, []):
            rec = marked.get(s.id)
            got += 1 if rec else 0
            items.append({'date': s.session_date, 'time': s.session_time, 'topic': s.topic,
                          'present': rec is not None, 'marked_at': rec.marked_at if rec else None,
                          'how': (rec.remarks or 'Face scan') if rec else None})
        total = len(items)
        groups.setdefault(off.semester_id, {'semester': off.semester, 'courses': []})['courses'].append({
            'offering': off, 'registration': reg, 'sessions': items, 'attended': got,
            'missed': total - got, 'total': total,
            'percentage': round(got / total * 100, 1) if total else 0})
    ordered = sorted(groups.values(), key=lambda g: g['semester'].start_date, reverse=True)
    for g in ordered:
        g['courses'].sort(key=lambda c: c['offering'].course.course_code)
    return {'user': student_user, 'profile': profile, 'semesters': ordered}
