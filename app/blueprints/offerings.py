"""Lecturer course management: assigned courses -> semester offerings -> links.

The administrator creates courses and assigns them (see academic.py). Here a
lecturer turns an assigned course into an offering for a semester, tunes its
registration settings and generates / revokes the registration links students
open. Students then register through the existing student page
(courses.enroll_via_link).
"""
from datetime import datetime, timezone

from flask import (
    Blueprint, current_app, flash, g, redirect, render_template, request, url_for,
)

from ..decorators import login_required, teacher_or_admin_required
from ..extensions import db
from ..models import CourseEnrollmentToken, CourseOffering
from ..services import academic
from ..services.academic import AcademicError
from ..timeutil import get_tz, to_local

offerings_bp = Blueprint('offerings', __name__)


def _parse_local_datetime(value):
    """<input type=datetime-local> (app timezone) -> naive UTC, or None."""
    value = (value or '').strip()
    if not value:
        return None
    try:
        local = datetime.strptime(value, '%Y-%m-%dT%H:%M')
    except ValueError:
        raise AcademicError('Dates must be in the form shown by the date picker.')
    return local.replace(tzinfo=get_tz()).astimezone(timezone.utc).replace(tzinfo=None)


def _local_input(value):
    local = to_local(value)
    return local.strftime('%Y-%m-%dT%H:%M') if local else ''


def _my_offering_or_redirect(offering_id):
    offering = db.get_or_404(CourseOffering, offering_id)
    if not academic.can_manage_offering(g.current_user, offering):
        flash('You can only manage your own course offerings.', 'danger')
        return None, redirect(url_for('offerings.my_offerings'))
    return offering, None


@offerings_bp.route('/teacher/offerings')
@login_required
@teacher_or_admin_required
def my_offerings():
    user = g.current_user
    offerings = academic.offerings_for(user)
    active = academic.get_active_semester()
    current = [o for o in offerings if active and o.semester_id == active.id]
    other = [o for o in offerings if not (active and o.semester_id == active.id)]
    earlier = academic.earlier_courses_not_offered(user.id, active) if active and user.role == 'teacher' else []
    class_code = None
    if active and user.role == 'teacher' and any(o.is_teaching_open for o in current):
        class_code = academic.ensure_lecturer_code(user, active)       # the ONE code for the whole class
    codes = {}
    for o in current:
        if o.is_teaching_open and o.lecturer_id == user.id:
            codes[o.id] = academic.ensure_course_code(user, o)      # every running course always has a code
    db.session.commit()
    return render_template('courses/teacher_courses.html', active_semester=active,
                           current=current, other=other, earlier=earlier, codes=codes,
                           class_code=class_code,
                           class_course_count=sum(1 for o in current if o.status == 'open'))


@offerings_bp.route('/teacher/offerings/repeat-all', methods=['POST'])
@login_required
@teacher_or_admin_required
def repeat_all():
    """"Bring my earlier courses back" for the running semester, in one click."""
    user = g.current_user
    semester = academic.get_active_semester()
    try:
        if not semester:
            raise AcademicError('There is no running semester yet. The administrator starts it first.')
        made = academic.repeat_offerings(user, semester)
        db.session.commit()
        flash(f'{len(made)} course(s) are back for {semester.label}.' if made
              else 'All your earlier courses are already in this semester.', 'success' if made else 'info')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('offerings.my_offerings'))


@offerings_bp.route('/teacher/offerings/new', methods=['GET', 'POST'])
@login_required
@teacher_or_admin_required
def new_offering():
    """A lecturer creates the course they are teaching this semester: a brand-new
    course, or one they taught before ("teach it again")."""
    user = g.current_user
    semester = academic.get_active_semester()
    if user.role != 'teacher':
        flash('Courses are created by lecturers.', 'info')
        return redirect(url_for('academic.overview'))

    previous = [c for c in academic.courses_taught_by(user.id)] if semester else []
    taught_now = {o.course_id for o in academic.offerings_for(user, semester.id)} if semester else set()
    previous = [c for c in previous if c.id not in taught_now]

    if request.method == 'POST':
        try:
            if not semester:
                raise AcademicError('There is no running semester yet. The administrator starts it first.')
            offering = academic.offer_course(
                user, semester, course_id=request.form.get('course_id', type=int),
                code=request.form.get('course_code'), title=request.form.get('course_name'),
                academic_level=request.form.get('academic_level'),
                credit_units=request.form.get('credit_units'), department=request.form.get('department'),
                requires_approval=request.form.get('requires_approval') == 'on')
            db.session.commit()
            flash(f'{offering.course.course_code} is ready for {semester.label}. '
                  f'Generate a course code below and give it to your students.', 'success')
            return redirect(url_for('courses.view_offering', offering_id=offering.id))
        except AcademicError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Error creating offering')
            flash('Could not create the course. Please try again.', 'danger')

    return render_template('courses/new_offering.html', semester=semester, previous=previous)


@offerings_bp.route('/offerings/<int:offering_id>/settings', methods=['GET', 'POST'])
@login_required
@teacher_or_admin_required
def offering_settings(offering_id):
    offering, bounce = _my_offering_or_redirect(offering_id)
    if bounce:
        return bounce
    if request.method == 'POST':
        try:
            academic.update_offering_settings(
                g.current_user, offering,
                _parse_local_datetime(request.form.get('registration_open')),
                _parse_local_datetime(request.form.get('registration_close')),
                request.form.get('requires_approval') == 'on')
            db.session.commit()
            flash('Registration settings saved.', 'success')
            return redirect(url_for('courses.view_offering', offering_id=offering.id))
        except AcademicError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Error saving offering settings')
            flash('Could not save the settings.', 'danger')
    return render_template('courses/offering_settings.html', offering=offering,
                           open_value=_local_input(offering.registration_open),
                           close_value=_local_input(offering.registration_close))


@offerings_bp.route('/offerings/<int:offering_id>/links', methods=['POST'])
@login_required
@teacher_or_admin_required
def create_link(offering_id):
    offering, bounce = _my_offering_or_redirect(offering_id)
    if bounce:
        return bounce
    try:
        token = academic.create_registration_link(
            g.current_user, offering,
            max_uses=request.form.get('max_uses', 50), expires_in_days=request.form.get('expires_days', 7))
        db.session.commit()
        link = url_for('courses.enroll_via_link', token_code=token.token_code, _external=True)
        flash(f'Registration link created for {offering.course.course_code}.', 'success')
        return render_template('teacher/token_generated.html', token=token, course=offering.course,
                               offering=offering, enrollment_link=link)
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error creating registration link')
        flash('Could not create the link. Please try again.', 'danger')
    return redirect(url_for('courses.view_offering', offering_id=offering.id))


@offerings_bp.route('/teacher/class-code/new', methods=['POST'])
@login_required
@teacher_or_admin_required
def new_class_code():
    """Replace the lecturer's single class code with a fresh one."""
    semester = academic.get_active_semester()
    try:
        if not semester:
            raise AcademicError('There is no running semester yet.')
        row = academic.rotate_lecturer_code(g.current_user, semester)
        db.session.commit()
        flash(f'New class code: {row.code}. The previous code no longer works '
              f'(students already registered stay registered).', 'success')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('offerings.my_offerings'))


@offerings_bp.route('/offerings/<int:offering_id>/code/new', methods=['POST'])
@login_required
@teacher_or_admin_required
def new_code(offering_id):
    """One click: replace this course's code with a fresh one."""
    offering, bounce = _my_offering_or_redirect(offering_id)
    if bounce:
        return bounce
    try:
        token = academic.rotate_course_code(g.current_user, offering)
        db.session.commit()
        flash(f'New code for {offering.course.course_code}: {token.token_code}. The previous code no longer works.', 'success')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error creating course code')
        flash('Could not create the code. Please try again.', 'danger')
    return redirect(request.referrer or url_for('courses.view_offering', offering_id=offering.id))


@offerings_bp.route('/offerings/<int:offering_id>/links/<int:token_id>/revoke', methods=['POST'])
@login_required
@teacher_or_admin_required
def revoke_link(offering_id, token_id):
    offering, bounce = _my_offering_or_redirect(offering_id)
    if bounce:
        return bounce
    token = db.get_or_404(CourseEnrollmentToken, token_id)
    if token.course_offering_id != offering.id:
        flash('That link does not belong to this course offering.', 'danger')
        return redirect(url_for('courses.view_offering', offering_id=offering.id))
    try:
        academic.revoke_registration_link(g.current_user, token)
        db.session.commit()
        flash('The registration link was revoked and can no longer be used.', 'success')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error revoking link')
        flash('Could not revoke the link.', 'danger')
    return redirect(url_for('courses.view_offering', offering_id=offering.id))
