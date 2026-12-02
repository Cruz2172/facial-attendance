"""Academic calendar, course offerings and student registration rules.

All the business rules live here so routes stay thin and every rule is tested
in one place.

Conventions
-----------
* Functions that change data add to the session and ``audit()`` but NEVER
  commit: the calling route owns the transaction (one commit, or one rollback).
  The exceptions are ``register_via_link`` and the migration helpers, which
  need to handle races themselves and say so in their docstrings.
* A rule violation raises ``AcademicError`` carrying a message that is safe to
  show to the person.
* Nothing here deletes registrations, attendance or students. Closing and
  archiving only change status flags.
"""
import re
import secrets
from datetime import timedelta

from flask import current_app
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from ..audit import audit
from ..extensions import db
from ..face_cache import invalidate_course_roster_cache
from ..models import (
    AcademicSession, AttendanceSession, Course, CourseAssignment,
    CourseEnrollmentToken, CourseOffering, InviteCode, LecturerCode, Semester, SEMESTER_NAMES, Student,
    StudentCourseRegistration, User, REGISTRATION_TYPES, parse_level,
)
from ..timeutil import utcnow


class AcademicError(Exception):
    """A rule was broken. ``str(exc)`` is safe to show to the person."""


class NeedsFaceEnrollment(AcademicError):
    """The student must finish face enrollment before registering."""


# Placeholder session created by the upgrade to hold pre-upgrade records. Its dates are
# only a guess, so it never counts as a date clash for real sessions.
LEGACY_SESSION_NAME = 'Legacy Records'

_SESSION_NAME_RE = re.compile(r'^(\d{4})/(\d{4})$')


def _allow_concurrent():
    return bool(current_app.config.get('ALLOW_CONCURRENT_ACADEMIC_PERIODS'))


# ─────────────────────────────────────────────────────────────
# Lookups
# ─────────────────────────────────────────────────────────────

def get_active_session():
    return AcademicSession.query.filter_by(status='active').order_by(AcademicSession.start_date.desc()).first()


def get_active_semester():
    return Semester.query.filter_by(status='active').order_by(Semester.start_date.desc()).first()


def assigned_courses(lecturer_id):
    """Active catalogue courses an administrator has assigned to the lecturer."""
    return (Course.query.join(CourseAssignment, CourseAssignment.course_id == Course.id)
            .filter(CourseAssignment.lecturer_id == lecturer_id, Course.status == 'active')
            .order_by(Course.course_code).all())


def is_assigned(lecturer_id, course_id):
    return CourseAssignment.query.filter_by(lecturer_id=lecturer_id, course_id=course_id).first() is not None


def can_manage_offering(user, offering):
    """Admins manage every offering; a lecturer only their own."""
    return bool(user and offering and (user.role == 'admin' or offering.lecturer_id == user.id))


def offerings_for(user, semester_id=None):
    q = CourseOffering.query
    if user.role != 'admin':
        q = q.filter(CourseOffering.lecturer_id == user.id)
    if semester_id:
        q = q.filter(CourseOffering.semester_id == semester_id)
    return q.order_by(CourseOffering.created_at.desc()).all()


# ─────────────────────────────────────────────────────────────
# Academic sessions
# ─────────────────────────────────────────────────────────────

def _validate_dates(start, end, what):
    if not start or not end:
        raise AcademicError(f'{what}: start and end dates are required.')
    if end <= start:
        raise AcademicError(f'{what}: the end date must be after the start date.')


def create_academic_session(name, start_date, end_date, actor_id=None):
    name = (name or '').strip()
    m = _SESSION_NAME_RE.match(name)
    if not m or int(m.group(2)) != int(m.group(1)) + 1:
        raise AcademicError('Session name must look like 2026/2027 (two consecutive years).')
    _validate_dates(start_date, end_date, 'Academic session')
    if AcademicSession.query.filter_by(name=name).first():
        raise AcademicError(f'The academic session {name} already exists.')
    clash = AcademicSession.query.filter(
        AcademicSession.name != LEGACY_SESSION_NAME,
        AcademicSession.start_date <= end_date, AcademicSession.end_date >= start_date).first()
    if clash:
        raise AcademicError(f'These dates overlap the academic session {clash.name}.')
    obj = AcademicSession(name=name, start_date=start_date, end_date=end_date,
                          status='upcoming', created_by=actor_id)
    db.session.add(obj)
    db.session.flush()
    audit('academic_session.create', 'academic_session', obj.id, f'{name} {start_date}..{end_date}')
    return obj


def update_academic_session(obj, name, start_date, end_date):
    if obj.status in ('closed', 'archived'):
        raise AcademicError('A closed or archived session can no longer be edited.')
    name = (name or '').strip()
    m = _SESSION_NAME_RE.match(name)
    if not m or int(m.group(2)) != int(m.group(1)) + 1:
        raise AcademicError('Session name must look like 2026/2027 (two consecutive years).')
    _validate_dates(start_date, end_date, 'Academic session')
    if AcademicSession.query.filter(AcademicSession.name == name, AcademicSession.id != obj.id).first():
        raise AcademicError(f'The academic session {name} already exists.')
    if AcademicSession.query.filter(
            AcademicSession.id != obj.id, AcademicSession.name != LEGACY_SESSION_NAME,
            AcademicSession.start_date <= end_date,
            AcademicSession.end_date >= start_date).first():
        raise AcademicError('These dates overlap another academic session.')
    for sem in obj.semesters:
        if sem.start_date < start_date or sem.end_date > end_date:
            raise AcademicError(f'{sem.semester_name} would fall outside the new session dates.')
    before = f'{obj.name} {obj.start_date}..{obj.end_date}'
    obj.name, obj.start_date, obj.end_date = name, start_date, end_date
    audit('academic_session.update', 'academic_session', obj.id, f'{before} -> {name} {start_date}..{end_date}')
    return obj


def activate_academic_session(obj):
    if obj.status == 'active':
        raise AcademicError(f'{obj.name} is already active.')
    if obj.status in ('closed', 'archived'):
        raise AcademicError('A closed or archived session cannot be activated again.')
    other = AcademicSession.query.filter(AcademicSession.status == 'active', AcademicSession.id != obj.id).first()
    if other and not _allow_concurrent():
        raise AcademicError(f'{other.name} is still active. Close it first - only one academic session '
                            f'can be active at a time.')
    obj.status = 'active'
    audit('academic_session.activate', 'academic_session', obj.id, obj.name)
    return obj


def deactivate_academic_session(obj):
    """Back to 'upcoming'. Only allowed while none of its semesters is active."""
    if obj.status != 'active':
        raise AcademicError('Only an active session can be deactivated.')
    if any(s.status == 'active' for s in obj.semesters):
        raise AcademicError('Close the active semester of this session first.')
    obj.status = 'upcoming'
    audit('academic_session.deactivate', 'academic_session', obj.id, obj.name)
    return obj


def close_academic_session(obj):
    """Closes the session and every semester of it that is not already closed."""
    if obj.status in ('closed', 'archived'):
        raise AcademicError(f'{obj.name} is already {obj.status}.')
    for sem in obj.semesters:
        if sem.status in ('active', 'upcoming'):
            close_semester(sem)
    obj.status = 'closed'
    obj.closed_at = utcnow()
    audit('academic_session.close', 'academic_session', obj.id, obj.name)
    return obj


def reopen_academic_session(obj):
    """Undo a mistaken session close (not allowed once archived). Its semesters stay
    closed: reopen the one you need."""
    if obj.status != 'closed':
        raise AcademicError('Only a closed session can be reopened.')
    other = AcademicSession.query.filter(AcademicSession.status == 'active',
                                         AcademicSession.id != obj.id).first()
    if other and not _allow_concurrent():
        raise AcademicError(f'{other.name} is active. Close it before reopening {obj.name}.')
    obj.status = 'active'
    obj.closed_at = None
    audit('academic_session.reopen', 'academic_session', obj.id, obj.name)
    return obj


def archive_academic_session(obj):
    if obj.status == 'archived':
        raise AcademicError(f'{obj.name} is already archived.')
    if obj.status != 'closed':
        raise AcademicError('Close the academic session before archiving it.')
    for sem in obj.semesters:
        if sem.status == 'closed':
            archive_semester(sem)
    obj.status = 'archived'
    obj.archived_at = utcnow()
    audit('academic_session.archive', 'academic_session', obj.id, obj.name)
    return obj


# ─────────────────────────────────────────────────────────────
# Semesters
# ─────────────────────────────────────────────────────────────

def create_semester(academic_session, semester_name, start_date, end_date):
    if academic_session.status in ('closed', 'archived'):
        raise AcademicError('Semesters cannot be added to a closed or archived session.')
    if semester_name not in SEMESTER_NAMES:
        raise AcademicError('Semester must be First Semester or Second Semester.')
    _validate_dates(start_date, end_date, 'Semester')
    if start_date < academic_session.start_date or end_date > academic_session.end_date:
        raise AcademicError(f'Semester dates must lie within {academic_session.name} '
                            f'({academic_session.start_date} to {academic_session.end_date}).')
    if Semester.query.filter_by(academic_session_id=academic_session.id, semester_name=semester_name).first():
        raise AcademicError(f'{academic_session.name} already has a {semester_name}.')
    if Semester.query.filter(Semester.academic_session_id == academic_session.id,
                             Semester.start_date <= end_date, Semester.end_date >= start_date).first():
        raise AcademicError('These dates overlap the other semester of this session.')
    obj = Semester(academic_session_id=academic_session.id, semester_name=semester_name,
                   start_date=start_date, end_date=end_date, status='upcoming', registration_open=False)
    db.session.add(obj)
    db.session.flush()
    audit('semester.create', 'semester', obj.id, f'{academic_session.name} {semester_name} {start_date}..{end_date}')
    return obj


def update_semester(obj, start_date, end_date):
    if obj.status in ('closed', 'archived'):
        raise AcademicError('A closed or archived semester can no longer be edited.')
    _validate_dates(start_date, end_date, 'Semester')
    ses = obj.academic_session
    if start_date < ses.start_date or end_date > ses.end_date:
        raise AcademicError(f'Semester dates must lie within {ses.name}.')
    if Semester.query.filter(Semester.academic_session_id == ses.id, Semester.id != obj.id,
                             Semester.start_date <= end_date, Semester.end_date >= start_date).first():
        raise AcademicError('These dates overlap the other semester of this session.')
    audit('semester.update', 'semester', obj.id,
          f'{obj.start_date}..{obj.end_date} -> {start_date}..{end_date}')
    obj.start_date, obj.end_date = start_date, end_date
    return obj


def activate_semester(obj):
    """Make the semester the running one and open its registration period."""
    if obj.status == 'active':
        raise AcademicError(f'{obj.label} is already active.')
    if obj.status in ('closed', 'archived'):
        raise AcademicError('A closed or archived semester cannot be activated. '
                            'Create or activate the next semester instead.')
    if obj.academic_session.status != 'active':
        raise AcademicError(f'Activate the academic session {obj.academic_session.name} first.')
    other = Semester.query.filter(Semester.status == 'active', Semester.id != obj.id).first()
    if other and not _allow_concurrent():
        raise AcademicError(f'{other.label} is still active. Close it first - only one semester '
                            f'can be active at a time.')
    obj.status = 'active'
    obj.registration_open = True
    audit('semester.activate', 'semester', obj.id, obj.label)
    return obj


def set_semester_registration(obj, is_open):
    if obj.status != 'active':
        raise AcademicError('Registration can only be opened or closed for the active semester.')
    obj.registration_open = bool(is_open)
    audit('semester.registration_open' if is_open else 'semester.registration_close',
          'semester', obj.id, obj.label)
    return obj


def close_semester(obj):
    """End of semester. Only STATUS flags change:

    * new registrations stop (unless an administrator grants an exception),
    * the semester's offerings become read-only ('closed'),
    * attendance sessions still open are closed.

    Students, accounts, face data, courses, registrations, attendance sessions
    and attendance records are all left exactly as they are, and no student's
    academic level is touched.
    """
    if obj.status in ('closed', 'archived'):
        raise AcademicError(f'{obj.label} is already {obj.status}.')
    now = utcnow()
    offering_ids = [o.id for o in obj.offerings]
    closed_sessions = 0
    if offering_ids:
        closed_sessions = AttendanceSession.query.filter(
            AttendanceSession.course_offering_id.in_(offering_ids), AttendanceSession.status == 'active'
        ).update({'status': 'closed'}, synchronize_session=False)
        CourseOffering.query.filter(
            CourseOffering.id.in_(offering_ids), CourseOffering.status.in_(('open', 'concluded'))
        ).update({'status': 'closed'}, synchronize_session=False)
    obj.status = 'closed'
    obj.registration_open = False
    obj.closed_at = now
    expire_semester_links(obj.id)
    audit('semester.close', 'semester', obj.id,
          f'{obj.label} offerings={len(offering_ids)} open_attendance_sessions_closed={closed_sessions}')
    invalidate_course_roster_cache()
    return obj


def suggest_session_name(start_date):
    """Academic years run roughly September to August: 2026-10-05 -> 2026/2027."""
    year = start_date.year if start_date.month >= 8 else start_date.year - 1
    return f'{year}/{year + 1}'


def start_new_semester(semester_name, start_date, end_date, session_name=None, actor_id=None):
    """The administrator's one action each semester.

    Requires that the previous semester has been ended (nothing is ended implicitly, so
    nothing can be closed by accident). Finds or creates the academic session behind the
    scenes, starts the semester with registration open and generates its student link.
    Returns ``(semester, invite)``.
    """
    running = get_active_semester()
    if running and not _allow_concurrent():
        raise AcademicError(f'{running.label} is still running. End it first, then start the new semester.')
    if semester_name not in SEMESTER_NAMES:
        raise AcademicError('Semester must be First Semester or Second Semester.')
    _validate_dates(start_date, end_date, 'Semester')
    session_name = (session_name or '').strip() or suggest_session_name(start_date)

    ses = AcademicSession.query.filter_by(name=session_name).first()
    if ses is None:
        ses = create_academic_session(session_name, start_date, end_date, actor_id)
    elif ses.status == 'archived':
        raise AcademicError(f'{session_name} is archived and protected. Use a different session name.')
    else:
        if ses.status == 'closed':
            reopen_academic_session(ses)
        # The session simply spans its semesters.
        new_start, new_end = min(ses.start_date, start_date), max(ses.end_date, end_date)
        if (new_start, new_end) != (ses.start_date, ses.end_date):
            if AcademicSession.query.filter(
                    AcademicSession.id != ses.id, AcademicSession.name != LEGACY_SESSION_NAME,
                    AcademicSession.start_date <= new_end, AcademicSession.end_date >= new_start).first():
                raise AcademicError('These dates overlap another academic session.')
            ses.start_date, ses.end_date = new_start, new_end

    # Only one session at a time: the previous year's session is finished once its semesters are.
    for other in AcademicSession.query.filter(AcademicSession.status == 'active',
                                              AcademicSession.id != ses.id).all():
        if not _allow_concurrent():
            close_academic_session(other)
    if ses.status == 'upcoming':
        activate_academic_session(ses)

    semester = create_semester(ses, semester_name, start_date, end_date)
    activate_semester(semester)
    invite = generate_semester_link(semester, actor_id)
    return semester, invite


def generate_semester_link(semester, actor_id=None):
    """A fresh student sign-up link for the semester. Any older link stops working, so
    "generate a new link" always means the previous one is withdrawn."""
    if semester.status != 'active':
        raise AcademicError('A student link can only be generated for the running semester.')
    expire_semester_links()
    code = secrets.token_urlsafe(9)
    invite = InviteCode(code=code, role='student', created_by=actor_id or _any_admin_id(), max_uses=-1,
                        is_teacher_invite=True, semester_id=semester.id)
    db.session.add(invite)
    db.session.flush()
    audit('semester.link', 'semester', semester.id, semester.label)
    return invite


def expire_semester_links(semester_id=None):
    """Withdraw semester student links (all of them, or one semester's)."""
    q = InviteCode.query.filter(InviteCode.semester_id.isnot(None))
    if semester_id:
        q = q.filter(InviteCode.semester_id == semester_id)
    now = utcnow()
    for inv in q.all():
        if inv.expires_at is None or inv.expires_at > now:
            inv.expires_at = now


def active_semester_link():
    """The current valid student link of the running semester, or None."""
    sem = get_active_semester()
    if not sem:
        return None
    now = utcnow()
    for inv in InviteCode.query.filter_by(semester_id=sem.id).order_by(InviteCode.id.desc()).all():
        if inv.expires_at is None or inv.expires_at > now:
            return inv
    return None


def _any_admin_id():
    return db.session.query(User.id).filter(User.role == 'admin').order_by(User.id).limit(1).scalar()


def reopen_semester(obj):
    """Undo a mistaken close (not allowed once archived)."""
    if obj.status != 'closed':
        raise AcademicError('Only a closed semester can be reopened.')
    if obj.academic_session.status == 'closed':
        reopen_academic_session(obj.academic_session)        # reopening a semester reopens its session too
    elif obj.academic_session.status != 'active':
        raise AcademicError(f'The academic session {obj.academic_session.name} is archived and protected.')
    other = Semester.query.filter(Semester.status == 'active', Semester.id != obj.id).first()
    if other and not _allow_concurrent():
        raise AcademicError(f'{other.label} is active. Close it before reopening this one.')
    obj.status = 'active'
    obj.closed_at = None
    CourseOffering.query.filter_by(semester_id=obj.id, status='closed').update(
        {'status': 'open'}, synchronize_session=False)
    audit('semester.reopen', 'semester', obj.id, obj.label)
    invalidate_course_roster_cache()
    return obj


def archive_semester(obj):
    if obj.status == 'archived':
        raise AcademicError(f'{obj.label} is already archived.')
    if obj.status != 'closed':
        raise AcademicError('Close the semester before archiving it.')
    CourseOffering.query.filter_by(semester_id=obj.id).update(
        {'status': 'archived', 'registration_exception_until': None}, synchronize_session=False)
    obj.status = 'archived'
    obj.archived_at = utcnow()
    audit('semester.archive', 'semester', obj.id, obj.label)
    return obj


# ─────────────────────────────────────────────────────────────
# Official course catalogue + lecturer assignment
# ─────────────────────────────────────────────────────────────

def _clean_level(value):
    value = (value or '').strip()
    if not value:
        return None
    lvl = parse_level(value)
    if lvl is None:
        raise AcademicError('Academic level must be a number such as 100, 200, 300.')
    return str(lvl)


def _clean_units(value):
    if value in (None, ''):
        return None
    try:
        units = int(value)
    except (TypeError, ValueError):
        raise AcademicError('Credit units must be a whole number.')
    if not 0 <= units <= 30:
        raise AcademicError('Credit units must be between 0 and 30.')
    return units


def create_catalogue_course(actor, code, title, credit_units=None, academic_level=None, department=None,
                            description=None, lecturer_ids=()):
    """Create a course. Lecturers create the courses they teach (and are recorded as
    teaching it); administrators may create any course."""
    if actor.role not in ('admin', 'teacher'):
        raise AcademicError('Only lecturers can create courses.')
    code = re.sub(r'\s+', ' ', (code or '').strip().upper())
    title = (title or '').strip()
    if not code or not title:
        raise AcademicError('Course code and title are required.')
    if len(code) > 20 or len(title) > 200:
        raise AcademicError('Course code (max 20) or title (max 200) is too long.')
    if Course.query.filter(db.func.upper(Course.course_code) == code).first():
        raise AcademicError(f'The course code {code} already exists.')
    course = Course(course_code=code, course_name=title, description=(description or '').strip() or None,
                    credit_units=_clean_units(credit_units), academic_level=_clean_level(academic_level),
                    department=((department or '').strip() or None), status='active', is_active=True,
                    teacher_id=actor.id)
    db.session.add(course)
    db.session.flush()
    audit('course.create', 'course', course.id, f'{code} - {title} by={actor.role}')
    ids = set(lecturer_ids)
    if actor.role == 'teacher':
        ids.add(actor.id)
    for lid in ids:
        assign_lecturer(actor, course, lid)
    return course


def update_catalogue_course(actor, course, title, credit_units, academic_level, department, status):
    if actor.role != 'admin':
        raise AcademicError('Only an administrator can edit the official catalogue.')
    title = (title or '').strip()
    if not title:
        raise AcademicError('Course title is required.')
    if status not in ('active', 'inactive', 'retired'):
        raise AcademicError('Invalid course status.')
    course.course_name = title
    course.credit_units = _clean_units(credit_units)
    course.academic_level = _clean_level(academic_level)
    course.department = (department or '').strip() or None
    course.status = status
    course.is_active = status == 'active'       # legacy mirror of status
    audit('course.update', 'course', course.id, f'{course.course_code} status={status}')
    return course


def assign_lecturer(actor, course, lecturer_id):
    """Record that a lecturer teaches a course (done automatically when they create or offer it)."""
    if actor.role != 'admin' and not (actor.role == 'teacher' and actor.id == lecturer_id):
        raise AcademicError('You can only record your own courses.')
    lecturer = db.session.get(User, lecturer_id)
    if not lecturer or lecturer.role != 'teacher':
        raise AcademicError('Choose a valid lecturer account.')
    existing = CourseAssignment.query.filter_by(course_id=course.id, lecturer_id=lecturer_id).first()
    if existing:
        return existing
    row = CourseAssignment(course_id=course.id, lecturer_id=lecturer_id, assigned_by=actor.id)
    db.session.add(row)
    audit('course.assign', 'course', course.id, f'{course.course_code} -> lecturer {lecturer_id}')
    return row


def unassign_lecturer(course, lecturer_id):
    """Removing an assignment never touches offerings that already exist."""
    row = CourseAssignment.query.filter_by(course_id=course.id, lecturer_id=lecturer_id).first()
    if row:
        db.session.delete(row)
        audit('course.unassign', 'course', course.id, f'{course.course_code} x lecturer {lecturer_id}')
    return row


def delete_catalogue_course(course):
    """Only a course that was never offered can be deleted; otherwise retire it."""
    if CourseOffering.query.filter_by(course_id=course.id).first() or \
            AttendanceSession.query.filter_by(course_id=course.id).first():
        raise AcademicError(f'{course.course_code} has teaching history, so it cannot be deleted. '
                            f'Set its status to Retired instead.')
    label = f'{course.course_code} - {course.course_name}'
    CourseAssignment.query.filter_by(course_id=course.id).delete(synchronize_session=False)
    db.session.delete(course)
    audit('course.delete', 'course', course.id, label)
    return label


# ─────────────────────────────────────────────────────────────
# Offerings
# ─────────────────────────────────────────────────────────────

def create_offering(actor, course, semester, lecturer_id=None, registration_open=None,
                    registration_close=None, requires_approval=False):
    lecturer_id = lecturer_id if (actor.role == 'admin' and lecturer_id) else actor.id
    if actor.role not in ('admin', 'teacher'):
        raise AcademicError('Only lecturers can create course offerings.')
    if course.status != 'active':
        raise AcademicError(f'{course.course_code} is {course.status} in the catalogue and cannot be offered.')
    if semester.status not in ('upcoming', 'active'):
        raise AcademicError(f'{semester.label} is {semester.status}; offerings can only be created '
                            f'for an upcoming or active semester.')
    if CourseOffering.query.filter_by(course_id=course.id, lecturer_id=lecturer_id,
                                      semester_id=semester.id).first():
        raise AcademicError(f'{course.course_code} is already offered in {semester.label}.')
    if registration_open and registration_close and registration_close <= registration_open:
        raise AcademicError('The registration close time must be after the open time.')
    offering = CourseOffering(course_id=course.id, lecturer_id=lecturer_id, semester_id=semester.id,
                              registration_open=registration_open, registration_close=registration_close,
                              requires_approval=bool(requires_approval), status='open')
    db.session.add(offering)
    if not is_assigned(lecturer_id, course.id):
        db.session.add(CourseAssignment(course_id=course.id, lecturer_id=lecturer_id, assigned_by=actor.id))
    db.session.flush()
    audit('offering.create', 'offering', offering.id, f'{course.course_code} {semester.label} lecturer={lecturer_id}')
    return offering


def courses_taught_by(lecturer_id):
    """Courses this lecturer has offered before (newest first), for "teach it again"."""
    return (Course.query.join(CourseOffering, CourseOffering.course_id == Course.id)
            .filter(CourseOffering.lecturer_id == lecturer_id, Course.status == 'active')
            .group_by(Course.id).order_by(Course.course_code).all())


def offer_course(actor, semester, course_id=None, code=None, title=None, academic_level=None,
                 credit_units=None, department=None, requires_approval=False):
    """What a lecturer does: teach a course in the running semester.

    Either ``course_id`` (a course they taught before) or ``code`` + ``title`` (a new
    course; if that code already exists the existing course is used). Returns the offering.
    """
    if actor.role != 'teacher':
        raise AcademicError('Only lecturers can create courses and offerings.')
    if course_id:
        course = db.session.get(Course, course_id)
        if course is None or not CourseOffering.query.filter_by(course_id=course.id, lecturer_id=actor.id).first():
            raise AcademicError('Choose one of your own courses.')
    else:
        norm = re.sub(r'\s+', ' ', (code or '').strip().upper())
        if not norm:
            raise AcademicError('Enter the course code.')
        course = Course.query.filter(db.func.upper(Course.course_code) == norm).first()
        if course is None:
            course = create_catalogue_course(actor, norm, title, credit_units, academic_level, department)
    offering = create_offering(actor, course, semester, requires_approval=requires_approval)
    ensure_course_code(actor, offering)          # per-course code: used for carryover registrations
    ensure_lecturer_code(actor, semester)        # the one code for the whole class
    return offering


def ensure_course_code(actor, offering):
    """Give the offering a usable course code straight away (the lecturer shares it with
    students). Lecturers can still generate more, or revoke it, on the course page."""
    for t in offering.tokens:
        if t.is_valid():
            return t
    return create_registration_link(actor, offering, max_uses=500, expires_in_days=120)


def earlier_courses_not_offered(lecturer_id, semester):
    """Courses the lecturer taught before that are not yet offered in ``semester``."""
    taught_now = {o.course_id for o in CourseOffering.query.filter_by(
        lecturer_id=lecturer_id, semester_id=semester.id).all()}
    return [c for c in courses_taught_by(lecturer_id) if c.id not in taught_now]


def repeat_offerings(actor, semester, course_ids=None):
    """Teach earlier courses again in the running semester (all of them, or only ``course_ids``).
    Nothing from earlier semesters is touched. Returns the new offerings."""
    if actor.role != 'teacher':
        raise AcademicError('Only lecturers can create offerings.')
    wanted = earlier_courses_not_offered(actor.id, semester)
    if course_ids is not None:
        wanted = [c for c in wanted if c.id in set(course_ids)]
    made = [create_offering(actor, c, semester) for c in wanted]
    for offering in made:
        ensure_course_code(actor, offering)
    if made:
        ensure_lecturer_code(actor, semester)
    return made


# ─────────────────────────────────────────────────────────────
# The lecturer's single code (covers all their courses in the semester)
# ─────────────────────────────────────────────────────────────

def get_lecturer_code(lecturer_id, semester):
    return (LecturerCode.query.filter_by(lecturer_id=lecturer_id, semester_id=semester.id, revoked_at=None)
            .order_by(LecturerCode.id.desc()).first())


def ensure_lecturer_code(actor, semester):
    """Every lecturer with courses in the running semester always has one live code."""
    if actor.role != 'teacher':
        raise AcademicError('Only lecturers have a registration code.')
    existing = get_lecturer_code(actor.id, semester)
    if existing:
        return existing
    row = LecturerCode(lecturer_id=actor.id, semester_id=semester.id, code=_new_course_code())
    db.session.add(row)
    db.session.flush()
    audit('lecturer_code.create', 'semester', semester.id, f'lecturer={actor.id} {semester.label}')
    return row


def rotate_lecturer_code(actor, semester):
    """Replace the lecturer's code. The old one stops working; students already registered stay registered."""
    if actor.role != 'teacher':
        raise AcademicError('Only lecturers have a registration code.')
    if semester.status != 'active':
        raise AcademicError('Codes can only be generated for the running semester.')
    for old in LecturerCode.query.filter_by(lecturer_id=actor.id, semester_id=semester.id, revoked_at=None).all():
        old.revoked_at = utcnow()
    row = LecturerCode(lecturer_id=actor.id, semester_id=semester.id, code=_new_course_code())
    db.session.add(row)
    db.session.flush()
    audit('lecturer_code.rotate', 'semester', semester.id, f'lecturer={actor.id} {semester.label}')
    return row


def find_lecturer_code(code):
    code = (code or '').strip().upper().replace(' ', '')
    return LecturerCode.query.filter_by(code=code).first() if code else None


def lecturer_offerings(lc):
    """The courses a lecturer code registers a student for: the lecturer's open courses in its semester."""
    return (CourseOffering.query.filter_by(lecturer_id=lc.lecturer_id, semester_id=lc.semester_id, status='open')
            .join(Course, Course.id == CourseOffering.course_id).order_by(Course.course_code).all())


def lecturer_code_block_reason(lc):
    if lc is None:
        return 'This code is not valid. Check it and try again.'
    if not lc.is_valid:
        return "This code has been replaced by your lecturer's newer code. Ask for the current one."
    sem = lc.semester
    if sem.status != 'active':
        return f'{sem.label} is not running, so registration with this code is closed.'
    if not sem.registration_open:
        return f'The registration period for {sem.label} is closed.'
    if not lecturer_offerings(lc):
        return "This lecturer has no open courses to register for."
    return None


def register_via_lecturer_code(user, lc):
    """Register a logged-in student for ALL of the lecturer's open courses (regular type).

    Courses the student is already registered for are left alone, so a code can never
    register anyone twice. COMMITS (settles races itself). Returns
    ``{'created': [...], 'existing': [...], 'blocked': [(offering, reason), ...]}``.
    """
    if user.role != 'student':
        raise AcademicError('Only students can register for courses.')
    student = Student.query.filter_by(user_id=user.id).first()
    if student is None:
        raise NeedsFaceEnrollment('Complete your face enrollment before registering for courses.')
    reason = lecturer_code_block_reason(lc)
    if reason:
        raise AcademicError(reason)

    created, existing, blocked = [], [], []
    have = {r.course_offering_id: r for r in StudentCourseRegistration.query.filter_by(student_id=user.id).all()}
    for offering in lecturer_offerings(lc):
        if offering.id in have:
            existing.append(have[offering.id])
            continue
        why = registration_block_reason(offering)
        if why:
            blocked.append((offering, why))
            continue
        remarks = level_mismatch(student, offering.course, 'regular')
        reg = StudentCourseRegistration(
            student_id=user.id, course_offering_id=offering.id, registration_type='regular',
            approval_status='pending' if (offering.requires_approval or remarks) else 'approved',
            remarks=remarks, registered_at=utcnow())
        db.session.add(reg)
        created.append(reg)
    if not created:
        db.session.rollback()
        if not existing:
            raise AcademicError(blocked[0][1] if blocked else 'There is nothing to register for with this code.')
        return {'created': [], 'existing': existing, 'blocked': blocked}
    try:
        LecturerCode.query.filter_by(id=lc.id).update({LecturerCode.used_count: LecturerCode.used_count + 1})
        db.session.commit()
    except IntegrityError:
        db.session.rollback()             # a double click registered the same courses a moment ago
        again = StudentCourseRegistration.query.filter(
            StudentCourseRegistration.student_id == user.id,
            StudentCourseRegistration.course_offering_id.in_([o.id for o in lecturer_offerings(lc)])).all()
        return {'created': [], 'existing': again, 'blocked': blocked}
    if any(r.approval_status == 'approved' for r in created):
        invalidate_course_roster_cache()
    return {'created': created, 'existing': existing, 'blocked': blocked}


def rotate_course_code(actor, offering):
    """"Generate a new code": the previous live code stops working, so only the code the
    lecturer last shared is valid. Registrations already made are untouched."""
    if not can_manage_offering(actor, offering):
        raise AcademicError('You can only create codes for your own courses.')
    _require_teaching_open(offering)
    for t in offering.tokens:
        if t.is_valid():
            revoke_registration_link(actor, t)
    return create_registration_link(actor, offering, max_uses=500, expires_in_days=120)


def _require_teaching_open(offering):
    if not offering.is_teaching_open:
        raise AcademicError(f'{offering.label} is {offering.status if offering.status != "open" else offering.semester.status} '
                            f'and read-only.')


def update_offering_settings(actor, offering, registration_open, registration_close, requires_approval):
    if not can_manage_offering(actor, offering):
        raise AcademicError('You can only change your own course offerings.')
    _require_teaching_open(offering)
    if registration_open and registration_close and registration_close <= registration_open:
        raise AcademicError('The registration close time must be after the open time.')
    offering.registration_open = registration_open
    offering.registration_close = registration_close
    offering.requires_approval = bool(requires_approval)
    audit('offering.settings', 'offering', offering.id,
          f'open={registration_open} close={registration_close} approval={bool(requires_approval)}')
    return offering


def conclude_offering(actor, offering):
    """Lecturer presses "End semester" for this course: attendance and
    registration stop, history stays. An administrator can reopen it."""
    if not can_manage_offering(actor, offering):
        raise AcademicError('You can only conclude your own course offerings.')
    if offering.status != 'open':
        raise AcademicError(f'{offering.label} is already {offering.status}.')
    closed = AttendanceSession.query.filter_by(course_offering_id=offering.id, status='active').update(
        {'status': 'closed'}, synchronize_session=False)
    offering.status = 'concluded'
    offering.concluded_at = utcnow()
    offering.concluded_by = actor.id
    audit('offering.conclude', 'offering', offering.id, f'{offering.label} open_sessions_closed={closed}')
    invalidate_course_roster_cache()
    return offering


def reopen_offering(offering):
    if offering.status != 'concluded':
        raise AcademicError('Only a concluded offering can be reopened.')
    if offering.semester.status != 'active':
        raise AcademicError('The semester is not active, so this offering cannot be reopened.')
    offering.status = 'open'
    offering.concluded_at = None
    offering.concluded_by = None
    audit('offering.reopen', 'offering', offering.id, offering.label)
    invalidate_course_roster_cache()
    return offering


def grant_registration_exception(offering, days):
    """Administrator lets students register on a closed (not archived) offering for a limited time."""
    if offering.status == 'archived' or offering.semester.status == 'archived':
        raise AcademicError('Archived records are protected and cannot take new registrations.')
    if not 1 <= int(days) <= 60:
        raise AcademicError('An exception must last between 1 and 60 days.')
    offering.registration_exception_until = utcnow() + timedelta(days=int(days))
    audit('offering.registration_exception', 'offering', offering.id,
          f'{offering.label} until={offering.registration_exception_until:%Y-%m-%d %H:%M} UTC')
    return offering


# ─────────────────────────────────────────────────────────────
# Registration links
# ─────────────────────────────────────────────────────────────

_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'      # no 0/O/1/I: easy to read out and type


def _new_course_code():
    """Short enough to type, still unguessable: 32^8 combinations, codes expire or can be
    replaced, and sign-in plus rate limits apply. Unique across course AND lecturer codes."""
    while True:
        code = ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        if not CourseEnrollmentToken.query.filter_by(token_code=code).first() and \
                not LecturerCode.query.filter_by(code=code).first():
            return code


def create_registration_link(actor, offering, max_uses=50, expires_in_days=7):
    if not can_manage_offering(actor, offering):
        raise AcademicError('You can only create links for your own course offerings.')
    _require_teaching_open(offering)
    try:
        max_uses = int(max_uses)
        days = int(expires_in_days)
    except (TypeError, ValueError):
        raise AcademicError('Maximum uses and expiry must be numbers.')
    if max_uses != -1 and not 1 <= max_uses <= 5000:
        raise AcademicError('Maximum uses must be between 1 and 5000 (or -1 for unlimited).')
    if not 1 <= days <= 120:
        raise AcademicError('A link must stay valid for between 1 and 120 days.')
    token = CourseEnrollmentToken(
        course_id=offering.course_id, course_offering_id=offering.id,
        token_code=_new_course_code(), expires_at=utcnow() + timedelta(days=days),
        max_uses=max_uses, created_by=actor.id, is_active=True)
    db.session.add(token)
    db.session.flush()
    audit('registration_link.create', 'offering', offering.id,
          f'{offering.label} token_id={token.id} max_uses={max_uses} days={days}')
    return token


def revoke_registration_link(actor, token):
    offering = token.offering
    if offering is None or not can_manage_offering(actor, offering):
        raise AcademicError('You can only revoke links for your own course offerings.')
    if token.revoked_at is None:
        token.revoked_at = utcnow()
        token.revoked_by = actor.id
        token.is_active = False
        audit('registration_link.revoke', 'offering', offering.id, f'{offering.label} token_id={token.id}')
    return token


def find_link(code):
    code = (code or '').strip()
    if not code:
        return None
    return (CourseEnrollmentToken.query.filter_by(token_code=code).first()
            or CourseEnrollmentToken.query.filter_by(token_code=code.upper().replace(' ', '')).first())


def link_block_reason(token, now=None):
    """Why a link cannot be used right now, or None when it can."""
    now = now or utcnow()
    if token is None:
        return 'This registration link is not valid. Please ask your lecturer for a new one.'
    if token.revoked_at is not None or not token.is_active:
        return 'This registration link has been withdrawn by your lecturer.'
    if token.expires_at and now > token.expires_at:
        return 'This registration link has expired.'
    if token.max_uses != -1 and token.used_count >= token.max_uses:
        return 'This registration link has reached its maximum number of registrations.'
    if token.course_offering_id is None:
        return 'This registration link is not attached to a course offering. Ask your lecturer for a new one.'
    return None


def registration_block_reason(offering, now=None):
    """Why nobody can register for the offering right now, or None when they can."""
    now = now or utcnow()
    sem = offering.semester
    if sem.status == 'archived' or offering.status == 'archived':
        return f'{offering.course.course_code} belongs to an archived semester and is closed for registration.'
    excepted = bool(offering.registration_exception_until and offering.registration_exception_until > now)
    if excepted:
        return None
    if sem.status != 'active':
        return (f'Registration for {sem.label} is closed.' if sem.status == 'closed'
                else f'{sem.label} has not started yet, so registration is not open.')
    if not sem.registration_open:
        return f'The registration period for {sem.label} is closed.'
    if offering.status != 'open':
        return f'{offering.course.course_code} is no longer accepting registrations.'
    if offering.registration_open and now < offering.registration_open:
        return f'Registration for {offering.course.course_code} has not opened yet.'
    if offering.registration_close and now > offering.registration_close:
        return f'Registration for {offering.course.course_code} has closed.'
    return None


# ─────────────────────────────────────────────────────────────
# Student registration
# ─────────────────────────────────────────────────────────────

def level_mismatch(student, course, registration_type):
    """Text describing why the lecturer should look at this registration, or None.

    * regular: the course level should equal the student's current level.
    * carryover / resit / deferred: the course should not be ABOVE the student's level.
    If either level is unknown there is nothing to compare.
    """
    s_level, c_level = parse_level(student.level), parse_level(course.academic_level)
    if s_level is None or c_level is None:
        return None
    if registration_type == 'regular' and c_level != s_level:
        return f'Level check: {c_level}-level course registered as regular by a {s_level}-level student.'
    if registration_type != 'regular' and c_level > s_level:
        return f'Level check: {c_level}-level course registered as {registration_type} by a {s_level}-level student.'
    return None


def _claim_link_use(token):
    claimed = CourseEnrollmentToken.query.filter(
        CourseEnrollmentToken.id == token.id,
        CourseEnrollmentToken.is_active.is_(True),
        CourseEnrollmentToken.revoked_at.is_(None),
        or_(CourseEnrollmentToken.max_uses == -1,
            CourseEnrollmentToken.used_count < CourseEnrollmentToken.max_uses),
    ).update({CourseEnrollmentToken.used_count: CourseEnrollmentToken.used_count + 1},
             synchronize_session=False)
    return bool(claimed)


def register_via_link(user, token, registration_type='regular'):
    """Register a logged-in student for the offering a link belongs to.

    Returns ``(registration, created)``. COMMITS (it must settle races between
    simultaneous registrations itself): the link use and the registration are
    saved together or not at all.

    Having the link proves nothing about who you are: the caller must already
    have authenticated the user, and this function additionally requires a
    student account with a completed face enrollment.
    """
    if user.role != 'student':
        raise AcademicError('Only students can register for courses.')
    student = Student.query.filter_by(user_id=user.id).first()
    if student is None:
        raise NeedsFaceEnrollment('Complete your face enrollment before registering for a course.')
    if registration_type not in REGISTRATION_TYPES:
        raise AcademicError('Choose a valid registration type.')

    reason = link_block_reason(token)
    if reason:
        raise AcademicError(reason)
    offering = token.offering
    reason = registration_block_reason(offering)
    if reason:
        raise AcademicError(reason)

    existing = StudentCourseRegistration.query.filter_by(
        student_id=user.id, course_offering_id=offering.id).first()
    if existing:
        return existing, False

    remarks = level_mismatch(student, offering.course, registration_type)
    needs_review = offering.requires_approval or remarks is not None
    reg = StudentCourseRegistration(
        student_id=user.id, course_offering_id=offering.id, registration_type=registration_type,
        approval_status='pending' if needs_review else 'approved', remarks=remarks,
        token_id=token.id, registered_at=utcnow())
    try:
        if not _claim_link_use(token):
            db.session.rollback()
            raise AcademicError('This registration link has reached its maximum number of registrations.')
        db.session.add(reg)
        db.session.commit()
    except IntegrityError:
        # The same student registered a moment ago (double click / two tabs).
        db.session.rollback()
        existing = StudentCourseRegistration.query.filter_by(
            student_id=user.id, course_offering_id=offering.id).first()
        if existing:
            return existing, False
        raise
    if reg.approval_status == 'approved':
        invalidate_course_roster_cache()
    return reg, True


def review_registration(actor, reg, approve, remarks=None):
    offering = reg.offering
    if not can_manage_offering(actor, offering):
        raise AcademicError('You can only review registrations for your own course offerings.')
    if actor.role != 'admin':
        _require_teaching_open(offering)
    if reg.approval_status != 'pending':
        raise AcademicError(f'This registration is already {reg.approval_status}.')
    reg.approval_status = 'approved' if approve else 'rejected'
    reg.reviewed_at = utcnow()
    reg.reviewed_by = actor.id
    if remarks:
        reg.remarks = remarks.strip()[:200]
    audit('registration.approve' if approve else 'registration.reject', 'registration', reg.id,
          f'{offering.label} student_user_id={reg.student_id}')
    invalidate_course_roster_cache()
    return reg


def correct_registration(admin, reg, registration_type, approval_status, reason):
    """Audited correction of a historical registration (works on archived semesters too)."""
    if admin.role != 'admin':
        raise AcademicError('Only an administrator can correct historical records.')
    reason = (reason or '').strip()
    if len(reason) < 5:
        raise AcademicError('Explain the correction (at least a few words) - it is written to the audit log.')
    from ..models import APPROVAL_STATUSES
    if registration_type not in REGISTRATION_TYPES or approval_status not in APPROVAL_STATUSES:
        raise AcademicError('Invalid registration type or approval status.')
    before = f'type={reg.registration_type} status={reg.approval_status}'
    reg.registration_type = registration_type
    reg.approval_status = approval_status
    reg.reviewed_at = utcnow()
    reg.reviewed_by = admin.id
    audit('registration.correct', 'registration', reg.id,
          f'{reg.offering.label} student_user_id={reg.student_id} {before} -> '
          f'type={registration_type} status={approval_status} reason={reason[:300]}')
    invalidate_course_roster_cache()
    return reg


# ─────────────────────────────────────────────────────────────
# Rosters & attendance eligibility
# ─────────────────────────────────────────────────────────────

def approved_student_ids(offering_id):
    return [r[0] for r in db.session.query(StudentCourseRegistration.student_id).filter_by(
        course_offering_id=offering_id, approval_status='approved').all()]


def is_registered_and_approved(user_id, offering_id):
    return StudentCourseRegistration.query.filter_by(
        student_id=user_id, course_offering_id=offering_id, approval_status='approved').first() is not None


def attendance_write_block_reason(offering, actor, reason=None):
    """None when attendance for this offering may be created or changed by the actor."""
    if offering.is_teaching_open:
        return None
    if actor.role == 'admin':
        if (reason or '').strip():
            return None
        return 'This offering is closed. An administrator must give a reason to correct its attendance.'
    return f'{offering.label} is closed, so its attendance can no longer be changed.'
