import json
from datetime import datetime

import numpy as np
from flask import current_app
from sqlalchemy import text

from .extensions import db
from .timeutil import utcnow, now_local, today_local

# ── Academic lifecycle vocabulary (single source of truth) ──────────────────
SESSION_STATUSES = ('upcoming', 'active', 'closed', 'archived')
SEMESTER_STATUSES = ('upcoming', 'active', 'closed', 'archived')
SEMESTER_NAMES = ('First Semester', 'Second Semester')
OFFERING_STATUSES = ('open', 'concluded', 'closed', 'archived')
REGISTRATION_TYPES = ('regular', 'carryover', 'resit', 'deferred')
APPROVAL_STATUSES = ('approved', 'pending', 'rejected', 'withdrawn')
COURSE_STATUSES = ('active', 'inactive', 'retired')


def parse_level(value):
    """'300', '300L', 'Level 300' -> 300; anything unusable -> None."""
    digits = ''.join(ch for ch in str(value or '') if ch.isdigit())
    return int(digits) if digits else None


class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    fullname = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default='student')
    is_approved = db.Column(db.Boolean, default=False)
    invite_code = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    courses_teaching = db.relationship('Course', backref='teacher', lazy=True, foreign_keys='Course.teacher_id')
    enrollments = db.relationship('CourseEnrollment', backref='student', lazy=True, foreign_keys='CourseEnrollment.student_id', cascade='all, delete-orphan')
    registrations = db.relationship('StudentCourseRegistration', backref='student', lazy=True, foreign_keys='StudentCourseRegistration.student_id', cascade='all, delete-orphan')
    enrollment_requests = db.relationship('CourseEnrollmentRequest', backref='student', lazy=True, foreign_keys='CourseEnrollmentRequest.student_id', cascade='all, delete-orphan')
    attendance_records = db.relationship('CourseAttendanceRecord', backref='student', lazy=True, foreign_keys='CourseAttendanceRecord.student_id', cascade='all, delete-orphan')
    student_profile = db.relationship('Student', backref='user', lazy=True, uselist=False, cascade='all, delete-orphan')

    def to_dict(self):
        return {
            'id': self.id,
            'fullname': self.fullname,
            'email': self.email,
            'role': self.role,
            'is_approved': self.is_approved,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }


class Student(db.Model):
    __tablename__ = 'students'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), unique=True, nullable=False)
    student_id = db.Column(db.String(50), unique=True, nullable=False)
    fullname = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    course = db.Column(db.String(120), nullable=False)
    level = db.Column(db.String(20), nullable=True)
    face_encoding = db.Column(db.Text, nullable=False)
    face_image = db.Column(db.String(256))
    enrolled_at = db.Column(db.DateTime, default=utcnow)

    __table_args__ = (
        db.Index('idx_student_student_id', 'student_id'),
        db.Index('idx_student_email', 'email'),
        db.Index('idx_student_user_id', 'user_id'),
    )

    def get_encodings(self):
        """All stored face templates as an array of shape (k, 128), or None.
        Reads both the legacy single-encoding and the multi-image format."""
        from .face_core import parse_encodings
        return parse_encodings(self.face_encoding)

    def get_encoding(self):
        """First face template as a 1-D array (kept for backwards compatibility)."""
        templates = self.get_encodings()
        if templates is None:
            current_app.logger.error(f"No usable face encoding for student {self.id}")
            return np.array([])
        return templates[0]

    def to_dict(self):
        return {
            'id': self.id,
            'student_id': self.student_id,
            'fullname': self.fullname,
            'email': self.email,
            'course': self.course,
            'level': self.level,
            'has_face_image': bool(self.face_image),
            'enrolled_at': self.enrolled_at.isoformat() if self.enrolled_at else None,
        }


class AttendanceRecord(db.Model):
    """Legacy global (non-course-scoped) attendance table. Kept only for
    /recognize_face and /camera_test — the real workflow uses
    CourseAttendanceRecord. See legacy.py."""
    __tablename__ = 'attendance'
    __table_args__ = (
        db.UniqueConstraint('student_id', 'date', name='unique_daily_attendance'),
    )
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.String(50), db.ForeignKey('students.student_id'), nullable=False)
    student_name = db.Column(db.String(120), nullable=False)
    date = db.Column(db.String(10), nullable=False)
    time = db.Column(db.String(8), nullable=False)
    timestamp = db.Column(db.DateTime, default=utcnow)

    def to_dict(self):
        return {
            'student_id': self.student_id,
            'student_name': self.student_name,
            'date': self.date,
            'time': self.time,
            'timestamp': self.timestamp.isoformat() if self.timestamp else None,
        }


class InviteCode(db.Model):
    __tablename__ = 'invite_codes'
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=False)
    role = db.Column(db.String(20), nullable=False)
    used = db.Column(db.Boolean, default=False)
    used_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=True)
    max_uses = db.Column(db.Integer, default=1)
    uses_count = db.Column(db.Integer, default=0)
    is_teacher_invite = db.Column(db.Boolean, default=False)
    # Set when the administrator generated this as the student link of a semester.
    semester_id = db.Column(db.Integer, db.ForeignKey('semesters.id'), nullable=True)

    def is_valid(self):
        if self.used and self.max_uses != -1:
            return False
        if self.expires_at and utcnow() > self.expires_at:
            return False
        if self.max_uses != -1 and self.uses_count >= self.max_uses:
            return False
        return True


class Course(db.Model):
    __tablename__ = 'courses'

    id = db.Column(db.Integer, primary_key=True)
    course_code = db.Column(db.String(20), unique=True, nullable=False)
    course_name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    schedule = db.Column(db.String(100))
    teacher_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    # Set when the lecturer presses "End Semester" for this course. The admin
    # pages read these to confirm the lecturer has concluded with the students.
    # concluded_by has no foreign key on purpose (like AuditLog.user_id) so the
    # history survives deleting the account.
    concluded_at = db.Column(db.DateTime, nullable=True)
    concluded_by = db.Column(db.Integer, nullable=True)

    # --- Official course catalogue fields (a Course row IS the catalogue entry).
    # teacher_id is kept for history/compatibility: it is the lecturer the
    # course was first created for (or the admin who added it). Who may TEACH
    # the course is decided by CourseAssignment, never by this column.
    credit_units = db.Column(db.Integer, nullable=True)
    academic_level = db.Column(db.String(10), nullable=True)      # '100', '200', ...
    department = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='active', server_default='active')  # active | inactive | retired

    offerings = db.relationship('CourseOffering', backref='course', lazy=True)
    assignments = db.relationship('CourseAssignment', backref='course', lazy=True, cascade='all, delete-orphan')

    enrollments = db.relationship('CourseEnrollment', backref='course', lazy=True, cascade='all, delete-orphan')
    sessions = db.relationship('AttendanceSession', backref='course', lazy=True, cascade='all, delete-orphan')
    enrollment_requests = db.relationship('CourseEnrollmentRequest', backref='course', lazy=True, cascade='all, delete-orphan')
    enrollment_tokens = db.relationship('CourseEnrollmentToken', backref='course', lazy=True, cascade='all, delete-orphan')

    def to_dict(self):
        return {
            'id': self.id,
            'course_code': self.course_code,
            'course_name': self.course_name,
            'description': self.description,
            'schedule': self.schedule,
            'teacher_id': self.teacher_id,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'concluded_at': self.concluded_at.isoformat() if self.concluded_at else None,
        }

    @property
    def is_concluded(self):
        return self.concluded_at is not None

    def get_concluded_by_name(self):
        if not self.concluded_by:
            return None
        try:
            u = User.query.get(self.concluded_by)
            return u.fullname if u else 'Deleted account'
        except Exception:
            return None

    def get_enrolled_count(self):
        """Approved, face-enrolled students across every offering of this course."""
        return sum(o.get_enrolled_count() for o in self.offerings)

    def get_pending_requests_count(self):
        return sum(o.get_pending_count() for o in self.offerings)

    @property
    def level_number(self):
        return parse_level(self.academic_level)

    def get_teacher_name(self):
        try:
            teacher = User.query.get(self.teacher_id)
            return teacher.fullname if teacher else "Unknown Teacher"
        except Exception:
            return "Unknown Teacher"


class CourseEnrollment(db.Model):
    __tablename__ = 'course_enrollments'

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    enrolled_at = db.Column(db.DateTime, default=utcnow)
    status = db.Column(db.String(20), default='active')

    __table_args__ = (
        db.UniqueConstraint('student_id', 'course_id', name='unique_course_enrollment'),
        db.Index('idx_enrollment_student', 'student_id'),
        db.Index('idx_enrollment_course', 'course_id'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'student_id': self.student_id,
            'course_id': self.course_id,
            'enrolled_at': self.enrolled_at.isoformat() if self.enrolled_at else None,
            'status': self.status
        }


class CourseEnrollmentRequest(db.Model):
    __tablename__ = 'course_enrollment_requests'

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    status = db.Column(db.String(20), default='pending')
    requested_at = db.Column(db.DateTime, default=utcnow)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    remarks = db.Column(db.String(200), nullable=True)

    __table_args__ = (db.UniqueConstraint('student_id', 'course_id', name='unique_enrollment_request'),)

    def to_dict(self):
        student = User.query.get(self.student_id)
        reviewer = User.query.get(self.reviewed_by) if self.reviewed_by else None

        return {
            'id': self.id,
            'student_id': self.student_id,
            'student_name': student.fullname if student else 'Unknown',
            'student_email': student.email if student else 'Unknown',
            'course_id': self.course_id,
            'status': self.status,
            'requested_at': self.requested_at.isoformat() if self.requested_at else None,
            'reviewed_at': self.reviewed_at.isoformat() if self.reviewed_at else None,
            'reviewed_by': self.reviewed_by,
            'reviewer_name': reviewer.fullname if reviewer else None,
            'remarks': self.remarks
        }


class AttendanceSession(db.Model):
    __tablename__ = 'attendance_sessions'

    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    session_date = db.Column(db.Date, nullable=False, default=today_local)
    session_time = db.Column(db.Time, nullable=False, default=lambda: now_local().time())
    topic = db.Column(db.String(200))
    status = db.Column(db.String(20), default='active')
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    session_token = db.Column(db.String(50), unique=True, nullable=False)
    # The offering (course + lecturer + semester) this session belongs to.
    # course_id is kept as-is so every old query and report keeps working.
    course_offering_id = db.Column(db.Integer, db.ForeignKey('course_offerings.id'), nullable=True)

    # Two simultaneous "start session" clicks used to create two active
    # sessions; this partial unique index makes the second one fail cleanly.
    __table_args__ = (
        db.Index('uq_one_active_session_per_offering', 'course_offering_id', unique=True,
                 postgresql_where=text("status = 'active'"),
                 sqlite_where=text("status = 'active'")),
        db.Index('idx_sessions_offering_status', 'course_offering_id', 'status'),
    )

    records = db.relationship('CourseAttendanceRecord', backref='session', lazy=True, cascade='all, delete-orphan')
    offering = db.relationship('CourseOffering', backref=db.backref('sessions', lazy=True), foreign_keys=[course_offering_id])

    def to_dict(self):
        return {
            'id': self.id,
            'course_id': self.course_id,
            'course_offering_id': self.course_offering_id,
            'session_date': self.session_date.isoformat() if self.session_date else None,
            'session_time': self.session_time.strftime('%H:%M:%S') if self.session_time else None,
            'topic': self.topic,
            'status': self.status,
            'created_by': self.created_by,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'session_token': self.session_token
        }

    def get_present_count(self):
        try:
            return CourseAttendanceRecord.query.filter_by(session_id=self.id).count()
        except Exception:
            return 0

    def get_total_enrolled(self):
        """Only counts approved, face-enrolled students of this session's offering."""
        return self.offering.get_enrolled_count() if self.offering else 0


class CourseAttendanceRecord(db.Model):
    __tablename__ = 'course_attendance_records'

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('attendance_sessions.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    marked_at = db.Column(db.DateTime, default=utcnow)
    face_confidence = db.Column(db.Float)
    status = db.Column(db.String(20), default='present')
    remarks = db.Column(db.String(200))

    __table_args__ = (
        db.UniqueConstraint('session_id', 'student_id', name='unique_course_attendance'),
        db.Index('idx_car_student', 'student_id'),
    )

    def to_dict(self):
        student = User.query.get(self.student_id)
        return {
            'id': self.id,
            'session_id': self.session_id,
            'student_id': self.student_id,
            'student_name': student.fullname if student else 'Unknown',
            'marked_at': self.marked_at.isoformat() if self.marked_at else None,
            'face_confidence': self.face_confidence,
            'status': self.status,
            'remarks': self.remarks
        }


class CourseEnrollmentToken(db.Model):
    __tablename__ = 'course_enrollment_tokens'

    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    token_code = db.Column(db.String(64), unique=True, nullable=False)
    # Every NEW link belongs to exactly one course offering. Old links (created
    # before offerings existed) are linked to their migrated offering.
    course_offering_id = db.Column(db.Integer, db.ForeignKey('course_offerings.id'), nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    revoked_by = db.Column(db.Integer, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    max_uses = db.Column(db.Integer, default=50)
    used_count = db.Column(db.Integer, default=0)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    is_active = db.Column(db.Boolean, default=True)

    __table_args__ = (db.Index('idx_token_offering', 'course_offering_id'),)

    def is_valid(self):
        if not self.is_active or self.revoked_at is not None:
            return False
        if self.expires_at and utcnow() > self.expires_at:
            return False
        if self.max_uses != -1 and self.used_count >= self.max_uses:
            return False
        return True

    def get_enrollment_link(self):
        return f"/courses/enroll/{self.token_code}"

    def to_dict(self):
        return {
            'id': self.id,
            'course_id': self.course_id,
            'token_code': self.token_code,
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'max_uses': self.max_uses,
            'used_count': self.used_count,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'is_active': self.is_active,
            'course_offering_id': self.course_offering_id,
            'revoked_at': self.revoked_at.isoformat() if self.revoked_at else None,
            'enrollment_link': self.get_enrollment_link()
        }


class SemesterArchive(db.Model):
    """LEGACY snapshot of a semester taken by the old destructive "restart".

    Kept read-only so those archives can still be viewed and exported. It is
    NOT the academic calendar: see AcademicSession / Semester below.

    (Original description:) One teaching period.

    Exactly one row has ``ended_at`` NULL: the semester in progress. When the
    admin restarts, that row is closed and its data is stored (compressed,
    see services/semester.py) in ``payload`` so it can be viewed, exported or
    restored later. ``started_at``..``ended_at`` is the period the data covers.
    The payload deliberately holds NO face templates or photos.
    """
    __tablename__ = 'semester_archives'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    started_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)
    ended_by = db.Column(db.Integer, nullable=True)        # user id, no FK (survives deletion)
    summary = db.Column(db.Text)                            # small JSON: counts for the list page
    payload = db.Column(db.Text)                            # base64(zlib(JSON snapshot))
    restored_at = db.Column(db.DateTime, nullable=True)

    @property
    def is_current(self):
        return self.ended_at is None


class AcademicSession(db.Model):
    """An academic year such as 2026/2027."""
    __tablename__ = 'academic_sessions'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(30), unique=True, nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='upcoming')   # upcoming|active|closed|archived
    created_at = db.Column(db.DateTime, default=utcnow)
    created_by = db.Column(db.Integer, nullable=True)       # no FK: survives account deletion
    closed_at = db.Column(db.DateTime, nullable=True)
    archived_at = db.Column(db.DateTime, nullable=True)

    semesters = db.relationship('Semester', backref='academic_session', lazy=True,
                                order_by='Semester.start_date')

    __table_args__ = (db.Index('idx_academic_sessions_status', 'status'),)

    @property
    def is_archived(self):
        return self.status == 'archived'


class Semester(db.Model):
    """First or Second Semester of an academic session."""
    __tablename__ = 'semesters'

    id = db.Column(db.Integer, primary_key=True)
    academic_session_id = db.Column(db.Integer, db.ForeignKey('academic_sessions.id'), nullable=False)
    semester_name = db.Column(db.String(40), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='upcoming')   # upcoming|active|closed|archived
    # Administrator switch for the registration period of this semester.
    registration_open = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    closed_at = db.Column(db.DateTime, nullable=True)
    archived_at = db.Column(db.DateTime, nullable=True)

    offerings = db.relationship('CourseOffering', backref='semester', lazy=True)

    __table_args__ = (
        db.UniqueConstraint('academic_session_id', 'semester_name', name='unique_semester_per_session'),
        db.Index('idx_semesters_status', 'status'),
    )

    @property
    def label(self):
        return f'{self.academic_session.name} - {self.semester_name}'

    @property
    def is_active(self):
        return self.status == 'active'

    @property
    def is_read_only(self):
        return self.status in ('closed', 'archived')


class CourseAssignment(db.Model):
    """The administrator allows a lecturer to teach an official course."""
    __tablename__ = 'course_assignments'

    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    lecturer_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    assigned_at = db.Column(db.DateTime, default=utcnow)
    assigned_by = db.Column(db.Integer, nullable=True)

    lecturer = db.relationship('User', foreign_keys=[lecturer_id])

    __table_args__ = (
        db.UniqueConstraint('course_id', 'lecturer_id', name='unique_course_assignment'),
        db.Index('idx_assignment_lecturer', 'lecturer_id'),
    )


class CourseOffering(db.Model):
    """One official course taught by one lecturer in one semester.

    Registration links, registrations, attendance sessions and attendance all
    hang off an offering, so every semester keeps its own history.
    """
    __tablename__ = 'course_offerings'

    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    lecturer_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semesters.id'), nullable=False)
    # Optional registration window (UTC). NULL = no limit on that side.
    registration_open = db.Column(db.DateTime, nullable=True)
    registration_close = db.Column(db.DateTime, nullable=True)
    requires_approval = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(20), nullable=False, default='open')       # open|concluded|closed|archived
    # An administrator can allow late registration on a closed (not archived) offering.
    registration_exception_until = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    concluded_at = db.Column(db.DateTime, nullable=True)
    concluded_by = db.Column(db.Integer, nullable=True)

    lecturer = db.relationship('User', foreign_keys=[lecturer_id])
    registrations = db.relationship('StudentCourseRegistration', backref='offering', lazy=True)
    tokens = db.relationship('CourseEnrollmentToken', backref='offering', lazy=True,
                             foreign_keys='CourseEnrollmentToken.course_offering_id')

    __table_args__ = (
        db.UniqueConstraint('course_id', 'lecturer_id', 'semester_id', name='unique_offering'),
        db.Index('idx_offering_semester', 'semester_id'),
        db.Index('idx_offering_lecturer', 'lecturer_id'),
        db.Index('idx_offering_course', 'course_id'),
    )

    @property
    def label(self):
        return f'{self.course.course_code} - {self.semester.label}'

    @property
    def course_code(self):
        return self.course.course_code

    @property
    def course_name(self):
        return self.course.course_name

    @property
    def is_teaching_open(self):
        """Attendance can be taken and registrations managed."""
        return self.status == 'open' and self.semester.status == 'active'

    @property
    def is_read_only(self):
        return not self.is_teaching_open

    def get_enrolled_count(self):
        """Approved registrations of students who completed face enrollment."""
        from .utils import count_students_by_user_ids  # deferred: avoids circular import
        ids = [r[0] for r in db.session.query(StudentCourseRegistration.student_id).filter_by(
            course_offering_id=self.id, approval_status='approved').all()]
        return count_students_by_user_ids(ids)

    def get_pending_count(self):
        return StudentCourseRegistration.query.filter_by(
            course_offering_id=self.id, approval_status='pending').count()


class LecturerCode(db.Model):
    """The ONE code a lecturer gives their class in a semester.

    Entering it registers the student (as a regular registration) for every course the
    lecturer teaches in that semester. Per-course codes (course_enrollment_tokens) are
    only for carryover registrations.
    """
    __tablename__ = 'lecturer_codes'

    id = db.Column(db.Integer, primary_key=True)
    lecturer_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semesters.id'), nullable=False)
    code = db.Column(db.String(16), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    revoked_at = db.Column(db.DateTime, nullable=True)
    used_count = db.Column(db.Integer, nullable=False, default=0)

    lecturer = db.relationship('User', foreign_keys=[lecturer_id])
    semester = db.relationship('Semester', foreign_keys=[semester_id])

    __table_args__ = (db.Index('idx_lecturer_code_owner', 'lecturer_id', 'semester_id'),)

    @property
    def is_valid(self):
        return self.revoked_at is None


class StudentCourseRegistration(db.Model):
    """A student's registration for one course offering.

    The student's academic level lives on Student.level, NOT here, so
    carryover / resit / deferred registrations never touch it.
    """
    __tablename__ = 'student_course_registrations'

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    course_offering_id = db.Column(db.Integer, db.ForeignKey('course_offerings.id'), nullable=False)
    registration_type = db.Column(db.String(20), nullable=False, default='regular')
    approval_status = db.Column(db.String(20), nullable=False, default='approved')
    registered_at = db.Column(db.DateTime, default=utcnow)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by = db.Column(db.Integer, nullable=True)
    remarks = db.Column(db.String(200), nullable=True)
    token_id = db.Column(db.Integer, nullable=True)             # the link used (no FK: links may be removed)
    legacy_enrollment_id = db.Column(db.Integer, nullable=True)  # row of course_enrollments this was migrated from

    __table_args__ = (
        db.UniqueConstraint('student_id', 'course_offering_id', name='unique_student_offering'),
        db.Index('idx_reg_offering_status', 'course_offering_id', 'approval_status'),
        db.Index('idx_reg_student', 'student_id'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'student_id': self.student_id,
            'course_offering_id': self.course_offering_id,
            'registration_type': self.registration_type,
            'approval_status': self.approval_status,
            'registered_at': self.registered_at.isoformat() if self.registered_at else None,
            'remarks': self.remarks,
        }


class AppState(db.Model):
    """Tiny key/value counters shared by every worker process.

    ``faces_version`` / ``roster_version`` are bumped whenever face data or
    course rosters change. Each worker compares them with its in-memory cache
    and reloads when they differ, so a deleted or newly enrolled student takes
    effect everywhere (not only in the worker that handled the request).
    """
    __tablename__ = 'app_state'
    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.Integer, nullable=False, default=0)


class AuditLog(db.Model):
    """Append-only trail of sensitive actions (manual attendance changes,
    deletions, role changes, ...). user_id deliberately has no foreign key so
    history survives deleting the account that performed the action."""
    __tablename__ = 'audit_log'
    __table_args__ = (db.Index('idx_audit_created', 'created_at'),)

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    user_id = db.Column(db.Integer, nullable=True)
    action = db.Column(db.String(60), nullable=False)
    target_type = db.Column(db.String(40))
    target_id = db.Column(db.String(60))
    details = db.Column(db.Text)