import secrets
from datetime import datetime, timedelta

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify, current_app, g

from ..audit import audit
from ..extensions import db
from ..timeutil import utcnow, now_local
from ..decorators import login_required, teacher_or_admin_required
from ..models import (
    User, Student, InviteCode, CourseOffering, StudentCourseRegistration,
)
from ..services import academic
from ..services.academic import AcademicError
from ..utils import (
    query_students_by_user_ids, query_users_by_ids, _chunked,
    count_attendance_records_by_student_and_sessions, get_active_session_for_today,
    invalidate_face_cache
)
from ..models import AttendanceSession, AttendanceRecord
from ..services.enrollment import delete_face_image

teacher_bp = Blueprint('teacher', __name__)


@teacher_bp.route('/teacher/dashboard')
@login_required
def teacher_dashboard():
    try:
        if session.get('user_role') != 'teacher':
            flash('Access denied.', 'danger')
            return redirect(url_for('main.dashboard'))

        user = db.session.get(User, session['user_id'])
        if not user:
            flash('User not found.', 'danger')
            return redirect(url_for('auth.login'))

        active_semester = academic.get_active_semester()
        offerings = [o for o in academic.offerings_for(user)
                     if active_semester and o.semester_id == active_semester.id]
        offering_ids = [o.id for o in offerings]

        total_enrollments = sum(o.get_enrolled_count() for o in offerings)
        pending_requests = sum(o.get_pending_count() for o in offerings)
        active_sessions = sum(1 for o in offerings if o.is_teaching_open and get_active_session_for_today(o.id))

        regs = []
        if offering_ids:
            for batch in _chunked(offering_ids):
                regs.extend(StudentCourseRegistration.query.filter(
                    StudentCourseRegistration.course_offering_id.in_(batch),
                    StudentCourseRegistration.approval_status == 'approved').all())
        user_ids = list({r.student_id for r in regs})
        profiles = {p.user_id: p for p in query_students_by_user_ids(user_ids)}
        offerings_by_student = {}
        for r in regs:
            offerings_by_student.setdefault(r.student_id, []).append(r.course_offering_id)

        sessions_by_offering = {}
        for batch in _chunked(offering_ids):
            for sess in AttendanceSession.query.filter(AttendanceSession.course_offering_id.in_(batch)).all():
                sessions_by_offering.setdefault(sess.course_offering_id, []).append(sess.id)

        students_list = []
        recent_users = sorted(query_users_by_ids(list(profiles)),
                              key=lambda u: u.created_at or datetime.min, reverse=True)[:10]
        for student_user in recent_users:
            profile = profiles.get(student_user.id)
            if not profile:
                continue
            session_ids = [sid for oid in offerings_by_student.get(student_user.id, [])
                           for sid in sessions_by_offering.get(oid, [])]
            attended = count_attendance_records_by_student_and_sessions(student_user.id, session_ids)
            students_list.append({
                'id': profile.id, 'student_id': profile.student_id, 'fullname': profile.fullname,
                'email': profile.email, 'course': profile.course, 'level': profile.level,
                'enrolled_at': profile.enrolled_at, 'face_enrolled': True,
                'attended_sessions': attended, 'total_sessions': len(session_ids),
                'attendance_percentage': round((attended / len(session_ids)) * 100, 2) if session_ids else 0,
            })

        return render_template('teacher/dashboard.html',
                             user=user,
                             offerings=offerings,
                             courses=offerings,
                             total_students=len(profiles),
                             total_enrollments=total_enrollments,
                             pending_requests=pending_requests,
                             active_sessions=active_sessions,
                             recent_students=recent_users,
                             students=students_list,
                             now=now_local())

    except Exception:
        current_app.logger.exception("Error in teacher dashboard")
        flash('Error loading teacher dashboard.', 'danger')
        return redirect(url_for('main.dashboard'))


class _RequestView:
    """Presents a registration the way enrollment_requests.html expects a request."""

    def __init__(self, reg):
        self.id = reg.id
        self.student_id = reg.student_id
        self.course_id = reg.offering.course_id
        self.offering = reg.offering
        self.requested_at = reg.registered_at
        self.reviewed_at = reg.reviewed_at
        self.status = reg.approval_status
        self.remarks = reg.remarks
        self.registration_type = reg.registration_type


@teacher_bp.route('/teacher/enrollment-requests')
@login_required
@teacher_or_admin_required
def manage_enrollment_requests():
    """Registrations of this lecturer's offerings that need (or had) a decision."""
    try:
        user = g.current_user
        offering_ids = [o.id for o in academic.offerings_for(user)]
        regs = []
        for batch in _chunked(offering_ids):
            regs.extend(StudentCourseRegistration.query.filter(
                StudentCourseRegistration.course_offering_id.in_(batch),
                StudentCourseRegistration.approval_status.in_(('pending', 'rejected')) |
                (StudentCourseRegistration.reviewed_by.isnot(None))
            ).order_by(StudentCourseRegistration.registered_at.desc()).all())
        requests = [_RequestView(r) for r in regs]

        pending_requests = [r for r in requests if r.status == 'pending']
        approved_requests = [r for r in requests if r.status == 'approved']
        rejected_requests = [r for r in requests if r.status == 'rejected']

        users = {u.id: u for u in query_users_by_ids(list({r.student_id for r in requests}))}
        courses = {r.course_id: r.offering.course for r in requests}

        return render_template('teacher/enrollment_requests.html',
                             pending_requests=pending_requests,
                             approved_requests=approved_requests,
                             rejected_requests=rejected_requests,
                             total=len(requests), users=users, courses=courses)

    except Exception:
        current_app.logger.exception("Error loading enrollment requests")
        flash('Error loading enrollment requests.', 'danger')
        return redirect(url_for('main.dashboard'))


def _review(request_id, approve):
    reg = db.get_or_404(StudentCourseRegistration, request_id)
    try:
        academic.review_registration(g.current_user, reg, approve,
                                     request.form.get('remarks') if not approve else None)
        db.session.commit()
        student = db.session.get(User, reg.student_id)
        code = reg.offering.course.course_code
        if approve:
            flash(f'Registration approved for {student.fullname} in {code}!', 'success')
        else:
            flash(f'Registration rejected for {student.fullname} in {code}.', 'warning')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error reviewing registration")
        flash('Error saving the decision. Please try again.', 'danger')
    return redirect(url_for('teacher.manage_enrollment_requests'))


@teacher_bp.route('/teacher/enrollment-requests/<int:request_id>/approve', methods=['POST'])
@login_required
@teacher_or_admin_required
def approve_enrollment_request(request_id):
    return _review(request_id, True)


@teacher_bp.route('/teacher/enrollment-requests/<int:request_id>/reject', methods=['POST'])
@login_required
@teacher_or_admin_required
def reject_enrollment_request(request_id):
    return _review(request_id, False)


@teacher_bp.route('/teacher/delete-student/<int:student_id>', methods=['POST'])
@login_required
@teacher_or_admin_required
def teacher_delete_student(student_id):
    """Teacher can delete the face data of students registered in their own
    offerings; admin can delete any student.

    Role check comes first: admins do not own offerings, so the ownership
    branch must not run for them."""
    try:
        student = db.get_or_404(Student, student_id)
        user = g.current_user

        if user.role != 'admin':
            mine = StudentCourseRegistration.query.join(
                CourseOffering, CourseOffering.id == StudentCourseRegistration.course_offering_id
            ).filter(StudentCourseRegistration.student_id == student.user_id,
                     CourseOffering.lecturer_id == user.id).first()
            if not mine:
                flash('You can only delete students registered in your courses.', 'danger')
                return redirect(url_for('teacher.teacher_dashboard'))

            # Face data is shared by every course the student attends; a teacher may
            # only erase it when no OTHER lecturer's offering depends on it.
            others = StudentCourseRegistration.query.join(
                CourseOffering, CourseOffering.id == StudentCourseRegistration.course_offering_id
            ).filter(StudentCourseRegistration.student_id == student.user_id,
                     CourseOffering.lecturer_id != user.id).first()
            if others:
                flash("This student is also registered in another lecturer's course, so only an "
                      "administrator can remove their face data.", 'danger')
                return redirect(url_for('teacher.teacher_dashboard'))

        student_name = student.fullname
        student_id_num = student.student_id
        stored_image = student.face_image

        # Legacy attendance rows reference students.student_id with a foreign key.
        AttendanceRecord.query.filter_by(student_id=student_id_num).delete(synchronize_session=False)
        audit('student.delete', 'student', student_id_num, f'name={student_name} by_role={user.role}')
        db.session.delete(student)
        db.session.commit()
        delete_face_image(stored_image)
        invalidate_face_cache()

        flash(f'✅ Student "{student_name}" (ID: {student_id_num}) has been deleted.', 'success')
        return redirect(url_for('teacher.teacher_dashboard'))

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error deleting student")
        flash('Error deleting student. Please try again.', 'danger')
        return redirect(url_for('teacher.teacher_dashboard'))


@teacher_bp.route('/teacher/generate-student-invite', methods=['GET', 'POST'])
@login_required
@teacher_or_admin_required
def generate_student_invite():
    """One invite link that lets new students create their account and enroll their
    face. It does NOT register them for any course: course registration always goes
    through the per-offering link (see offerings.create_link), so a student can never
    land in the wrong semester."""
    try:
        user = db.session.get(User, session['user_id'])

        teacher_courses = academic.assigned_courses(user.id)

        if not teacher_courses:
            flash('No courses have been assigned to you yet. Ask an administrator to assign your courses.', 'warning')
            return redirect(url_for('courses.list_courses'))

        if request.method == 'POST':
            existing_invite = InviteCode.query.filter_by(
                created_by=user.id,
                is_teacher_invite=True,
                used=False
            ).first()

            if existing_invite and existing_invite.is_valid():
                invite = existing_invite
                invite_code = existing_invite.code
                flash('✅ Using existing valid invite link.', 'info')
            else:
                code = secrets.token_urlsafe(12)
                expires_at = utcnow() + timedelta(days=30)

                invite = InviteCode(
                    code=code,
                    role='student',
                    is_teacher_invite=True,
                    created_by=user.id,
                    max_uses=1000,
                    expires_at=expires_at,
                    created_at=utcnow(),
                    used=False,
                    uses_count=0
                )

                db.session.add(invite)
                db.session.commit()
                invite_code = code

            courses = teacher_courses
            registration_link = f"{request.host_url}register?code={invite_code}"

            flash('✅ Student registration link generated successfully!', 'success')

            return render_template('teacher/teacher_invite.html',
                                 teacher=user,
                                 courses=courses,
                                 registration_link=registration_link,
                                 invite_code=invite_code,
                                 invite=invite)

        return render_template('teacher/generate_teacher_invite.html',
                             teacher=user,
                             courses=teacher_courses)

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error generating teacher invite")
        flash('Error generating invite. Please try again.', 'danger')
        return redirect(url_for('main.dashboard'))


@teacher_bp.route('/teacher/invite-status')
@login_required
@teacher_or_admin_required
def teacher_invite_status():
    try:
        user = User.query.get(session['user_id'])

        invite = InviteCode.query.filter_by(
            created_by=user.id,
            is_teacher_invite=True
        ).first()

        if not invite:
            return jsonify({
                'has_invite': False,
                'message': 'No invite link found. Generate one first.'
            })

        return jsonify({
            'has_invite': True,
            'code': invite.code,
            'uses_count': invite.uses_count,
            'max_uses': invite.max_uses,
            'expires_at': invite.expires_at.isoformat() if invite.expires_at else None,
            'is_valid': invite.is_valid(),
            'created_at': invite.created_at.isoformat() if invite.created_at else None,
            'link': f"{request.host_url}register?code={invite.code}"
        })

    except Exception:
        current_app.logger.exception("Error checking invite status")
        return jsonify({'error': 'Error checking invite status'}), 500


@teacher_bp.route('/teacher/generate-token', methods=['POST'])
@login_required
@teacher_or_admin_required
def generate_course_token_teacher():
    """Kept for old bookmarks/forms: creates a link for the chosen OFFERING."""
    offering_id = request.form.get('offering_id', type=int)
    if not offering_id:
        flash('Choose the course offering to create a registration link for.', 'danger')
        return redirect(url_for('teacher.manage_links'))
    return redirect(url_for('offerings.create_link', offering_id=offering_id), code=307)


@teacher_bp.route('/teacher/manage-links', methods=['GET'])
@login_required
@teacher_or_admin_required
def manage_links():
    """Every registration link of the lecturer's offerings, grouped by validity."""
    try:
        offerings = academic.offerings_for(g.current_user)
        active_links, expired_links = [], []
        for offering in offerings:
            for token in offering.tokens:
                entry = {
                    'id': token.id, 'token_code': token.token_code, 'course': offering.course,
                    'offering': offering, 'max_uses': token.max_uses, 'used_count': token.used_count,
                    'created_at': token.created_at, 'expires_at': token.expires_at,
                    'revoked': token.revoked_at is not None,
                    'ratio': (token.used_count / token.max_uses) if token.max_uses and token.max_uses > 0 else 0,
                    'link': url_for('courses.enroll_via_link', token_code=token.token_code, _external=True),
                }
                (active_links if token.is_valid() and offering.is_teaching_open else expired_links).append(entry)
        open_offerings = [o for o in offerings if o.is_teaching_open]
        return render_template('teacher/manage_links.html', teacher_courses=open_offerings,
                               open_offerings=open_offerings,
                               active_links=active_links, expired_links=expired_links)
    except Exception:
        current_app.logger.exception("Error managing links")
        flash('Error loading registration links.', 'danger')
        return redirect(url_for('teacher.teacher_dashboard'))
