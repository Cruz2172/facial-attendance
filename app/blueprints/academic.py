"""Administrator: academic sessions, semesters, official course catalogue,
lecturer assignments, semester close/archive, historical corrections, audit log.

Every change is a POST (CSRF protected), admin only, validated by
services/academic.py and written to the audit log in the same transaction.
Nothing here deletes registrations, attendance or students.
"""
from datetime import date, datetime

from flask import (
    Blueprint, current_app, flash, g, redirect, render_template, request, url_for,
)

from ..decorators import admin_required, login_required
from ..extensions import db
from ..models import (
    AcademicSession, AuditLog, AttendanceSession, Course, CourseOffering, Semester,
    SEMESTER_NAMES, StudentCourseRegistration, User, REGISTRATION_TYPES, APPROVAL_STATUSES,
)
from ..services import academic
from ..services.academic import AcademicError
from ..utils import query_users_by_ids

academic_bp = Blueprint('academic', __name__, url_prefix='/admin/academic')


def _date(value, label):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        raise AcademicError(f'{label} must be a valid date.')


def _run(work, ok_message, endpoint, **values):
    """Run ``work()`` in one transaction and flash the outcome."""
    try:
        result = work()
        db.session.commit()
        flash(ok_message(result) if callable(ok_message) else ok_message, 'success')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Academic admin action failed')
        flash('Something went wrong. Nothing was changed.', 'danger')
    return redirect(url_for(endpoint, **values))


# ─────────────────────────────────────────────────────────────
# Overview: sessions and semesters
# ─────────────────────────────────────────────────────────────

@academic_bp.route('/')
@login_required
@admin_required
def overview():
    sessions = AcademicSession.query.order_by(AcademicSession.start_date.desc()).all()
    counts = {}
    for sem_id, n in db.session.query(CourseOffering.semester_id, db.func.count(CourseOffering.id)
                                      ).group_by(CourseOffering.semester_id).all():
        counts[sem_id] = n
    active_session = academic.get_active_session()
    active_semester = academic.get_active_semester()
    invite = academic.active_semester_link()
    last = Semester.query.order_by(Semester.end_date.desc()).first()
    suggested = 'Second Semester' if (last and last.semester_name == 'First Semester') else 'First Semester'
    return render_template('academic/overview.html', sessions=sessions, offering_counts=counts,
                           semester_names=SEMESTER_NAMES, suggested_semester=suggested,
                           suggested_session=academic.suggest_session_name(date.today()),
                           active_session=active_session, active_semester=active_semester,
                           student_link=(url_for('auth.register', code=invite.code, _external=True)
                                         if invite else None),
                           legacy=[s for s in sessions if s.name == 'Legacy Records' and s.status == 'active'])


@academic_bp.route('/semesters/start', methods=['POST'])
@login_required
@admin_required
def start_semester():
    """The one action each semester: start it (session handled automatically) + get its student link."""
    return _run(lambda: academic.start_new_semester(
        request.form.get('semester_name'), _date(request.form.get('start_date'), 'Start date'),
        _date(request.form.get('end_date'), 'End date'), request.form.get('session_name'), g.current_user.id),
        lambda r: f'{r[0].label} has started. Share the student link below.', 'academic.overview')


@academic_bp.route('/semesters/<int:semester_id>/link', methods=['POST'])
@login_required
@admin_required
def semester_link(semester_id):
    sem = db.get_or_404(Semester, semester_id)
    return _run(lambda: academic.generate_semester_link(sem, g.current_user.id),
                'New student link generated. The previous link no longer works.', 'academic.overview')


@academic_bp.route('/sessions/create', methods=['POST'])
@login_required
@admin_required
def create_session():
    return _run(lambda: academic.create_academic_session(
        request.form.get('name'), _date(request.form.get('start_date'), 'Start date'),
        _date(request.form.get('end_date'), 'End date'), g.current_user.id),
        lambda s: f'Academic session {s.name} created.', 'academic.overview')


def _session_action(session_id, fn, message):
    obj = db.get_or_404(AcademicSession, session_id)
    return _run(lambda: fn(obj), message, 'academic.overview')


@academic_bp.route('/sessions/<int:session_id>/update', methods=['POST'])
@login_required
@admin_required
def update_session(session_id):
    obj = db.get_or_404(AcademicSession, session_id)
    return _run(lambda: academic.update_academic_session(
        obj, request.form.get('name'), _date(request.form.get('start_date'), 'Start date'),
        _date(request.form.get('end_date'), 'End date')), 'Academic session updated.', 'academic.overview')


@academic_bp.route('/sessions/<int:session_id>/activate', methods=['POST'])
@login_required
@admin_required
def activate_session(session_id):
    return _session_action(session_id, academic.activate_academic_session, 'Academic session activated.')


@academic_bp.route('/sessions/<int:session_id>/deactivate', methods=['POST'])
@login_required
@admin_required
def deactivate_session(session_id):
    return _session_action(session_id, academic.deactivate_academic_session, 'Academic session deactivated.')


@academic_bp.route('/sessions/<int:session_id>/close', methods=['POST'])
@login_required
@admin_required
def close_session(session_id):
    return _session_action(
        session_id, academic.close_academic_session,
        'Academic session closed. All registrations and attendance are kept and remain viewable.')


@academic_bp.route('/sessions/<int:session_id>/reopen', methods=['POST'])
@login_required
@admin_required
def reopen_session(session_id):
    return _session_action(session_id, academic.reopen_academic_session, 'Academic session reopened.')


@academic_bp.route('/sessions/<int:session_id>/archive', methods=['POST'])
@login_required
@admin_required
def archive_session(session_id):
    return _session_action(session_id, academic.archive_academic_session,
                           'Academic session archived. Its records are now protected.')


@academic_bp.route('/sessions/<int:session_id>/semesters/create', methods=['POST'])
@login_required
@admin_required
def create_semester(session_id):
    ses = db.get_or_404(AcademicSession, session_id)
    return _run(lambda: academic.create_semester(
        ses, request.form.get('semester_name'), _date(request.form.get('start_date'), 'Start date'),
        _date(request.form.get('end_date'), 'End date')),
        lambda s: f'{s.semester_name} created for {ses.name}.', 'academic.overview')


def _semester_action(semester_id, fn, message):
    obj = db.get_or_404(Semester, semester_id)
    return _run(lambda: fn(obj), message, 'academic.overview')


@academic_bp.route('/semesters/<int:semester_id>/update', methods=['POST'])
@login_required
@admin_required
def update_semester(semester_id):
    obj = db.get_or_404(Semester, semester_id)
    return _run(lambda: academic.update_semester(
        obj, _date(request.form.get('start_date'), 'Start date'), _date(request.form.get('end_date'), 'End date')),
        'Semester dates updated.', 'academic.overview')


@academic_bp.route('/semesters/<int:semester_id>/activate', methods=['POST'])
@login_required
@admin_required
def activate_semester(semester_id):
    return _semester_action(semester_id, academic.activate_semester,
                            'Semester activated and registration opened.')


@academic_bp.route('/semesters/<int:semester_id>/registration', methods=['POST'])
@login_required
@admin_required
def semester_registration(semester_id):
    is_open = request.form.get('open') == '1'
    return _semester_action(semester_id, lambda o: academic.set_semester_registration(o, is_open),
                            'Registration opened.' if is_open else 'Registration closed.')


@academic_bp.route('/semesters/<int:semester_id>/close', methods=['POST'])
@login_required
@admin_required
def close_semester(semester_id):
    return _semester_action(
        semester_id, academic.close_semester,
        'Semester closed. Registrations, attendance sessions and attendance records are all kept; '
        'no student level was changed. You can now activate the next semester.')


@academic_bp.route('/semesters/<int:semester_id>/reopen', methods=['POST'])
@login_required
@admin_required
def reopen_semester(semester_id):
    return _semester_action(semester_id, academic.reopen_semester, 'Semester reopened.')


@academic_bp.route('/semesters/<int:semester_id>/archive', methods=['POST'])
@login_required
@admin_required
def archive_semester(semester_id):
    return _semester_action(semester_id, academic.archive_semester,
                            'Semester archived. Its records are now protected.')


@academic_bp.route('/semesters/<int:semester_id>')
@login_required
@admin_required
def semester_detail(semester_id):
    sem = db.get_or_404(Semester, semester_id)
    offerings = CourseOffering.query.filter_by(semester_id=sem.id).all()
    offerings.sort(key=lambda o: o.course.course_code)
    ids = [o.id for o in offerings]
    reg_counts, pending_counts, session_counts = {}, {}, {}
    if ids:
        for oid, status, n in db.session.query(
                StudentCourseRegistration.course_offering_id, StudentCourseRegistration.approval_status,
                db.func.count(StudentCourseRegistration.id)
        ).filter(StudentCourseRegistration.course_offering_id.in_(ids)
                 ).group_by(StudentCourseRegistration.course_offering_id,
                            StudentCourseRegistration.approval_status).all():
            if status == 'approved':
                reg_counts[oid] = n
            elif status == 'pending':
                pending_counts[oid] = n
        for oid, n in db.session.query(AttendanceSession.course_offering_id, db.func.count(AttendanceSession.id)
                                       ).filter(AttendanceSession.course_offering_id.in_(ids)
                                                ).group_by(AttendanceSession.course_offering_id).all():
            session_counts[oid] = n
    closers = {u.id: u.fullname for u in query_users_by_ids(
        [o.concluded_by for o in offerings if o.concluded_by])}
    return render_template('academic/semester_detail.html', semester=sem, offerings=offerings,
                           reg_counts=reg_counts, pending_counts=pending_counts,
                           session_counts=session_counts, closers=closers)


# ─────────────────────────────────────────────────────────────
# Offerings (administrator side)
# ─────────────────────────────────────────────────────────────

@academic_bp.route('/offerings/<int:offering_id>/reopen', methods=['POST'])
@login_required
@admin_required
def reopen_offering(offering_id):
    offering = db.get_or_404(CourseOffering, offering_id)
    return _run(lambda: academic.reopen_offering(offering), f'{offering.course.course_code} reopened.',
                'academic.semester_detail', semester_id=offering.semester_id)


@academic_bp.route('/offerings/<int:offering_id>/exception', methods=['POST'])
@login_required
@admin_required
def registration_exception(offering_id):
    offering = db.get_or_404(CourseOffering, offering_id)
    return _run(lambda: academic.grant_registration_exception(offering, request.form.get('days', 7)),
                f'Late registration allowed for {offering.course.course_code}.',
                'academic.semester_detail', semester_id=offering.semester_id)


@academic_bp.route('/offerings/<int:offering_id>/registrations')
@login_required
@admin_required
def offering_registrations(offering_id):
    offering = db.get_or_404(CourseOffering, offering_id)
    regs = StudentCourseRegistration.query.filter_by(course_offering_id=offering.id).order_by(
        StudentCourseRegistration.registered_at).all()
    users = {u.id: u for u in query_users_by_ids([r.student_id for r in regs])}
    return render_template('academic/offering_registrations.html', offering=offering, registrations=regs,
                           users=users, registration_types=REGISTRATION_TYPES,
                           approval_statuses=APPROVAL_STATUSES)


@academic_bp.route('/registrations/<int:reg_id>/correct', methods=['POST'])
@login_required
@admin_required
def correct_registration(reg_id):
    reg = db.get_or_404(StudentCourseRegistration, reg_id)
    return _run(lambda: academic.correct_registration(
        g.current_user, reg, request.form.get('registration_type'), request.form.get('approval_status'),
        request.form.get('reason')),
        'Registration corrected and written to the audit log.',
        'academic.offering_registrations', offering_id=reg.course_offering_id)


# ─────────────────────────────────────────────────────────────
# Official course catalogue + assignments
# ─────────────────────────────────────────────────────────────

@academic_bp.route('/catalogue')
@login_required
@admin_required
def catalogue():
    """Every course lecturers have created, with who teaches it. Admin can retire or tidy."""
    q = (request.args.get('q') or '').strip()
    query = Course.query
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Course.course_code.ilike(like), Course.course_name.ilike(like),
                                    Course.department.ilike(like)))
    courses = query.order_by(Course.course_code).all()
    ids = [c.id for c in courses]
    lecturers, offered = {}, {}
    if ids:
        for cid, name in db.session.query(CourseOffering.course_id, User.fullname).join(
                User, User.id == CourseOffering.lecturer_id).filter(CourseOffering.course_id.in_(ids)
                                                                    ).distinct().all():
            lecturers.setdefault(cid, []).append(name)
        for cid, n in db.session.query(CourseOffering.course_id, db.func.count(CourseOffering.id)
                                       ).filter(CourseOffering.course_id.in_(ids)
                                                ).group_by(CourseOffering.course_id).all():
            offered[cid] = n
    return render_template('academic/catalogue.html', courses=courses, lecturers=lecturers,
                           offered=offered, q=q)


@academic_bp.route('/catalogue/<int:course_id>/update', methods=['POST'])
@login_required
@admin_required
def update_course(course_id):
    course = db.get_or_404(Course, course_id)
    return _run(lambda: academic.update_catalogue_course(
        g.current_user, course, request.form.get('course_name'), request.form.get('credit_units'),
        request.form.get('academic_level'), request.form.get('department'), request.form.get('status')),
        f'{course.course_code} updated.', 'academic.catalogue')


@academic_bp.route('/catalogue/<int:course_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_course(course_id):
    course = db.get_or_404(Course, course_id)
    return _run(lambda: academic.delete_catalogue_course(course), lambda label: f'{label} deleted.',
                'academic.catalogue')


# ─────────────────────────────────────────────────────────────
# Audit log
# ─────────────────────────────────────────────────────────────

@academic_bp.route('/audit')
@login_required
@admin_required
def audit_log():
    prefix = (request.args.get('action') or '').strip()
    page = max(request.args.get('page', 1, type=int), 1)
    q = AuditLog.query
    if prefix:
        q = q.filter(AuditLog.action.like(f'{prefix}%'))
    total = q.count()
    rows = q.order_by(AuditLog.id.desc()).offset((page - 1) * 50).limit(50).all()
    users = {u.id: u.fullname for u in query_users_by_ids([r.user_id for r in rows if r.user_id])}
    return render_template('academic/audit.html', rows=rows, users=users, page=page, prefix=prefix,
                           pages=max((total + 49) // 50, 1))
