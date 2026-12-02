"""Admin account management (students, lecturers) and read-only legacy archives.

The academic calendar (sessions, semesters, catalogue, offerings) lives in
blueprints/academic.py. Nothing here wipes data in bulk: accounts are removed one
at a time, every removal is a POST (CSRF protected), admin only, written to the
audit log, and a lecturer who has taught offerings can only be deactivated.
"""
import json

from flask import (
    Blueprint, Response, current_app, flash, redirect, render_template, request, url_for,
)
from sqlalchemy.orm import defer

from ..audit import audit
from ..decorators import admin_required, login_required
from ..extensions import db
from ..models import (
    AttendanceSession, CourseAssignment, CourseOffering, SemesterArchive, Student,
    StudentCourseRegistration, User,
)
from ..services import semester as semester_service
from ..services.enrollment import delete_face_image
from ..utils import _chunked, invalidate_course_roster_cache, invalidate_face_cache

manage_bp = Blueprint('manage', __name__, url_prefix='/admin')


def _after_commit(face_images=()):
    """Things that must only happen once the database change is saved."""
    for name in face_images:
        delete_face_image(name)
    invalidate_face_cache()          # faces and rosters
    invalidate_course_roster_cache()


def _fail(message, endpoint, **values):
    flash(message, 'danger')
    return redirect(url_for(endpoint, **values))


# ─────────────────────────────────────────────────────────────
# Students
# ─────────────────────────────────────────────────────────────

@manage_bp.route('/students')
@login_required
@admin_required
def students_page():
    try:
        users = User.query.filter_by(role='student').order_by(User.created_at.desc()).all()
        ids = [u.id for u in users]

        profiles = {}
        course_counts = {}
        for batch in _chunked(ids):
            for s in Student.query.options(defer(Student.face_encoding)).filter(
                    Student.user_id.in_(batch)).all():
                profiles[s.user_id] = s
            for uid, n in db.session.query(
                    StudentCourseRegistration.student_id, db.func.count(StudentCourseRegistration.id)
            ).filter(StudentCourseRegistration.student_id.in_(batch),
                     StudentCourseRegistration.approval_status == 'approved'
                     ).group_by(StudentCourseRegistration.student_id).all():
                course_counts[uid] = n

        rows = []
        for u in users:
            p = profiles.get(u.id)
            rows.append({
                'user': u,
                'student_id': p.student_id if p else None,
                'course': p.course if p else None,
                'level': p.level if p else None,
                'face_enrolled': p is not None,
                'courses': course_counts.get(u.id, 0),
            })
        return render_template('manage/students.html', rows=rows)
    except Exception:
        current_app.logger.exception('Error loading students page')
        flash('Error loading students.', 'danger')
        return redirect(url_for('admin.admin_dashboard'))


@manage_bp.route('/students/<int:user_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_one_student(user_id):
    user = db.get_or_404(User, user_id)
    if user.role != 'student':
        return _fail('That account is not a student.', 'manage.students_page')
    try:
        name = user.fullname
        _, images = semester_service.delete_students([user.id])
        audit('student.delete', 'user', user_id, f'name={name} by_role=admin')
        db.session.commit()
        _after_commit(images)
        flash(f'Student "{name}" deleted.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting student')
        flash('Error deleting the student. Nothing was changed.', 'danger')
    return redirect(url_for('manage.students_page'))


@manage_bp.route('/students/<int:user_id>/level', methods=['POST'])
@login_required
@admin_required
def set_student_level(user_id):
    """The ONLY way a student's academic level changes: an explicit, audited admin
    action. Activating or closing a semester never touches it."""
    student = Student.query.filter_by(user_id=user_id).first_or_404()
    level = (request.form.get('level') or '').strip()
    if len(level) > 20:
        return _fail('Level is too long.', 'manage.students_page')
    try:
        before = student.level
        student.level = level or None
        audit('student.level', 'student', student.student_id, f'{before} -> {student.level}')
        db.session.commit()
        invalidate_face_cache()
        flash(f'{student.fullname} is now recorded as level {student.level or "-"}.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error changing level')
        flash('Could not change the level.', 'danger')
    return redirect(url_for('manage.students_page'))


# ─────────────────────────────────────────────────────────────
# Lecturers
# ─────────────────────────────────────────────────────────────

@manage_bp.route('/teachers')
@login_required
@admin_required
def teachers_page():
    try:
        teachers = User.query.filter_by(role='teacher').order_by(User.fullname).all()
        ids = [t.id for t in teachers]
        offerings = []
        assigned = {}
        for batch in _chunked(ids):
            offerings.extend(CourseOffering.query.filter(CourseOffering.lecturer_id.in_(batch)).all())
            for a in CourseAssignment.query.filter(CourseAssignment.lecturer_id.in_(batch)).all():
                assigned.setdefault(a.lecturer_id, []).append(a.course)
        oids = [o.id for o in offerings]

        student_counts, session_counts = {}, {}
        for batch in _chunked(oids):
            for oid, n in db.session.query(
                    StudentCourseRegistration.course_offering_id, db.func.count(StudentCourseRegistration.id)
            ).filter(StudentCourseRegistration.course_offering_id.in_(batch),
                     StudentCourseRegistration.approval_status == 'approved'
                     ).group_by(StudentCourseRegistration.course_offering_id).all():
                student_counts[oid] = n
            for oid, n in db.session.query(
                    AttendanceSession.course_offering_id, db.func.count(AttendanceSession.id)
            ).filter(AttendanceSession.course_offering_id.in_(batch)
                     ).group_by(AttendanceSession.course_offering_id).all():
                session_counts[oid] = n

        closer_ids = {o.concluded_by for o in offerings if o.concluded_by}
        closers = {u.id: u.fullname for u in User.query.filter(User.id.in_(closer_ids)).all()} \
            if closer_ids else {}

        by_teacher = {}
        for o in offerings:
            by_teacher.setdefault(o.lecturer_id, []).append({
                'offering': o, 'students': student_counts.get(o.id, 0),
                'sessions': session_counts.get(o.id, 0),
                'concluded_by': closers.get(o.concluded_by) if o.concluded_by else None,
            })

        rows = []
        for t in teachers:
            mine = sorted(by_teacher.get(t.id, []), key=lambda r: (r['offering'].semester.start_date,
                                                                  r['offering'].course.course_code), reverse=True)
            rows.append({'user': t, 'offerings': mine,
                         'assigned': sorted(assigned.get(t.id, []), key=lambda c: c.course_code),
                         'concluded': sum(1 for r in mine if r['offering'].status == 'concluded')})
        return render_template('manage/teachers.html', rows=rows, total_offerings=len(offerings),
                               total_concluded=sum(r['concluded'] for r in rows))
    except Exception:
        current_app.logger.exception('Error loading teachers page')
        flash('Error loading teachers.', 'danger')
        return redirect(url_for('admin.admin_dashboard'))


@manage_bp.route('/teachers/<int:user_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_one_teacher(user_id):
    user = db.get_or_404(User, user_id)
    if user.role != 'teacher':
        return _fail('That account is not a teacher.', 'manage.teachers_page')
    if CourseOffering.query.filter_by(lecturer_id=user.id).first() or \
            AttendanceSession.query.filter_by(created_by=user.id).first():
        return _fail(f'{user.fullname} has taught course offerings, so deleting the account would '
                     f'erase teaching history. Deactivate the account instead.', 'manage.teachers_page')
    try:
        name = user.fullname
        _, images = semester_service.delete_teachers([user.id])
        audit('teacher.delete', 'user', user_id, f'name={name}')
        db.session.commit()
        _after_commit(images)
        flash(f'Teacher "{name}" deleted.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting teacher')
        flash('Error deleting the teacher. Nothing was changed.', 'danger')
    return redirect(url_for('manage.teachers_page'))


# ─────────────────────────────────────────────────────────────
# Legacy archives (snapshots made by the old "restart semester"; read-only)
# ─────────────────────────────────────────────────────────────

@manage_bp.route('/semesters')
@login_required
@admin_required
def semesters_page():
    try:
        archives = []
        for sem in (SemesterArchive.query.options(defer(SemesterArchive.payload))
                    .filter(SemesterArchive.ended_at.isnot(None))
                    .order_by(SemesterArchive.ended_at.desc()).all()):
            try:
                summary = json.loads(sem.summary) if sem.summary else {}
            except ValueError:
                summary = {}
            archives.append({'semester': sem, 'summary': summary})
        return render_template('manage/semesters.html', archives=archives)
    except Exception:
        current_app.logger.exception('Error loading legacy archives page')
        flash('Error loading the archives page.', 'danger')
        return redirect(url_for('admin.admin_dashboard'))


def _archived_or_404(semester_id):
    sem = db.get_or_404(SemesterArchive, semester_id)
    if sem.ended_at is None or not sem.payload:
        return None
    return sem


@manage_bp.route('/semesters/<int:semester_id>')
@login_required
@admin_required
def view_semester(semester_id):
    sem = _archived_or_404(semester_id)
    if sem is None:
        return _fail('That archive has no stored data.', 'manage.semesters_page')
    try:
        report = semester_service.build_archive_report(
            semester_service.unpack_snapshot(sem.payload))
        return render_template('manage/semester_view.html', semester=sem, report=report)
    except Exception:
        current_app.logger.exception('Error reading semester archive')
        return _fail('Could not read this archive.', 'manage.semesters_page')


@manage_bp.route('/semesters/<int:semester_id>/export.csv')
@login_required
@admin_required
def export_semester(semester_id):
    sem = _archived_or_404(semester_id)
    if sem is None:
        return _fail('That archive has no stored data.', 'manage.semesters_page')
    try:
        report = semester_service.build_archive_report(
            semester_service.unpack_snapshot(sem.payload))
        data = semester_service.archive_report_csv(sem, report)
        safe = ''.join(ch if ch.isalnum() else '_' for ch in sem.name)[:60] or 'semester'
        return Response(data, mimetype='text/csv', headers={
            'Content-Disposition': f'attachment; filename="{safe}_attendance.csv"'})
    except Exception:
        current_app.logger.exception('Error exporting semester archive')
        return _fail('Could not export this archive.', 'manage.semesters_page')
