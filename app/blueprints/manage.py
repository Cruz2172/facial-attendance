"""Admin data management: students, teachers, courses and semesters.

Students and teachers have separate pages and separate actions, so one list can
never be changed by accident from the other. Every destructive action is a POST
(CSRF protected), admin only, written to the audit log, and bulk actions also
need the admin to type a confirmation word that the server checks.
"""
import json

from flask import (
    Blueprint, Response, current_app, flash, redirect, render_template, request,
    session, url_for,
)
from sqlalchemy.orm import defer

from ..audit import audit
from ..decorators import admin_required, login_required
from ..extensions import db
from ..models import (
    Course, CourseEnrollment, AttendanceSession, Semester, Student, User,
)
from ..services import semester as semester_service
from ..services.enrollment import delete_face_image
from ..utils import _chunked, invalidate_course_roster_cache, invalidate_face_cache

manage_bp = Blueprint('manage', __name__, url_prefix='/admin')


def _confirmed(word):
    """Bulk actions: the admin must have typed the word (case-insensitive)."""
    return (request.form.get('confirm') or '').strip().upper() == word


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
# Students (separate page)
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
                    CourseEnrollment.student_id, db.func.count(CourseEnrollment.id)
            ).filter(CourseEnrollment.student_id.in_(batch),
                     CourseEnrollment.status == 'active'
                     ).group_by(CourseEnrollment.student_id).all():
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


@manage_bp.route('/students/delete-all', methods=['POST'])
@login_required
@admin_required
def delete_all_students():
    if not _confirmed('DELETE'):
        return _fail('Nothing was deleted: type DELETE to confirm.', 'manage.students_page')
    try:
        removed, images = semester_service.delete_students()
        audit('students.delete_all', 'user', None, f'count={removed}')
        db.session.commit()
        _after_commit(images)
        flash(f'{removed} student account(s) deleted, with their enrolments, attendance and face data.',
              'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting all students')
        flash('Error deleting students. Nothing was changed.', 'danger')
    return redirect(url_for('manage.students_page'))


@manage_bp.route('/students/<int:user_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_one_student(user_id):
    user = User.query.get_or_404(user_id)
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


# ─────────────────────────────────────────────────────────────
# Teachers (separate page)
# ─────────────────────────────────────────────────────────────

@manage_bp.route('/teachers')
@login_required
@admin_required
def teachers_page():
    try:
        teachers = User.query.filter_by(role='teacher').order_by(User.fullname).all()
        teacher_ids = [t.id for t in teachers]

        courses = []
        for batch in _chunked(teacher_ids):
            courses.extend(Course.query.filter(Course.teacher_id.in_(batch)).all())
        course_ids = [c.id for c in courses]

        student_counts, session_counts = {}, {}
        for batch in _chunked(course_ids):
            for cid, n in db.session.query(
                    CourseEnrollment.course_id, db.func.count(CourseEnrollment.id)
            ).filter(CourseEnrollment.course_id.in_(batch),
                     CourseEnrollment.status == 'active'
                     ).group_by(CourseEnrollment.course_id).all():
                student_counts[cid] = n
            for cid, n in db.session.query(
                    AttendanceSession.course_id, db.func.count(AttendanceSession.id)
            ).filter(AttendanceSession.course_id.in_(batch)
                     ).group_by(AttendanceSession.course_id).all():
                session_counts[cid] = n

        closer_ids = {c.concluded_by for c in courses if c.concluded_by}
        closers = {u.id: u.fullname for u in User.query.filter(User.id.in_(closer_ids)).all()} \
            if closer_ids else {}

        by_teacher = {}
        for c in courses:
            by_teacher.setdefault(c.teacher_id, []).append({
                'course': c,
                'students': student_counts.get(c.id, 0),
                'sessions': session_counts.get(c.id, 0),
                'concluded_by': closers.get(c.concluded_by) if c.concluded_by else None,
            })

        rows = []
        for t in teachers:
            mine = sorted(by_teacher.get(t.id, []), key=lambda r: r['course'].course_code)
            rows.append({
                'user': t, 'courses': mine,
                'concluded': sum(1 for r in mine if r['course'].concluded_at),
            })
        return render_template('manage/teachers.html', rows=rows,
                               total_courses=len(courses),
                               total_concluded=sum(r['concluded'] for r in rows))
    except Exception:
        current_app.logger.exception('Error loading teachers page')
        flash('Error loading teachers.', 'danger')
        return redirect(url_for('admin.admin_dashboard'))


@manage_bp.route('/teachers/delete-all', methods=['POST'])
@login_required
@admin_required
def delete_all_teachers():
    if not _confirmed('DELETE'):
        return _fail('Nothing was deleted: type DELETE to confirm.', 'manage.teachers_page')
    try:
        removed, courses_removed, images = semester_service.delete_teachers()
        audit('teachers.delete_all', 'user', None,
              f'teachers={removed} courses={courses_removed}')
        db.session.commit()
        _after_commit(images)
        flash(f'{removed} teacher account(s) and their {courses_removed} course(s) deleted.',
              'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting all teachers')
        flash('Error deleting teachers. Nothing was changed.', 'danger')
    return redirect(url_for('manage.teachers_page'))


@manage_bp.route('/teachers/<int:user_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_one_teacher(user_id):
    user = User.query.get_or_404(user_id)
    if user.role != 'teacher':
        return _fail('That account is not a teacher.', 'manage.teachers_page')
    try:
        name = user.fullname
        _, courses_removed, images = semester_service.delete_teachers([user.id])
        audit('teacher.delete', 'user', user_id, f'name={name} courses={courses_removed}')
        db.session.commit()
        _after_commit(images)
        flash(f'Teacher "{name}" and their {courses_removed} course(s) deleted.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting teacher')
        flash('Error deleting the teacher. Nothing was changed.', 'danger')
    return redirect(url_for('manage.teachers_page'))


# ─────────────────────────────────────────────────────────────
# Courses (the list itself is courses.list_courses for admins)
# ─────────────────────────────────────────────────────────────

@manage_bp.route('/courses/delete-all', methods=['POST'])
@login_required
@admin_required
def delete_all_courses():
    if not _confirmed('DELETE'):
        return _fail('Nothing was deleted: type DELETE to confirm.', 'courses.list_courses')
    try:
        removed = semester_service.delete_all_courses()
        audit('courses.delete_all', 'course', None, f'count={removed}')
        db.session.commit()
        _after_commit()
        flash(f'{removed} course(s) deleted, with their sessions, rosters and attendance.',
              'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting all courses')
        flash('Error deleting courses. Nothing was changed.', 'danger')
    return redirect(url_for('courses.list_courses'))


@manage_bp.route('/courses/<int:course_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_one_course(course_id):
    course = Course.query.get_or_404(course_id)
    try:
        label = f'{course.course_code} - {course.course_name}'
        semester_service.delete_courses_by_ids([course.id])
        audit('course.delete', 'course', course_id, label)
        db.session.commit()
        _after_commit()
        flash(f'Course "{label}" deleted.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error deleting course')
        flash('Error deleting the course. Nothing was changed.', 'danger')
    return redirect(url_for('courses.list_courses'))


@manage_bp.route('/courses/<int:course_id>/reopen', methods=['POST'])
@login_required
@admin_required
def reopen_course(course_id):
    """Undo a teacher's "End Semester" (e.g. pressed by mistake)."""
    course = Course.query.get_or_404(course_id)
    try:
        course.concluded_at = None
        course.concluded_by = None
        course.is_active = True
        audit('course.reopen', 'course', course_id, course.course_code)
        db.session.commit()
        invalidate_course_roster_cache()
        flash(f'{course.course_code} reopened.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error reopening course')
        flash('Error reopening the course.', 'danger')
    return redirect(request.referrer or url_for('courses.list_courses'))


# ─────────────────────────────────────────────────────────────
# Semesters: status, restart, archive, retrieve
# ─────────────────────────────────────────────────────────────

@manage_bp.route('/semesters')
@login_required
@admin_required
def semesters_page():
    try:
        current = semester_service.get_current_semester()
        db.session.commit()      # the first visit creates the "current" row

        counts = semester_service.current_counts()
        waiting = Course.query.filter(Course.concluded_at.is_(None)).order_by(
            Course.course_code).all()
        waiting_rows = [{'code': c.course_code, 'name': c.course_name,
                         'teacher': c.get_teacher_name()} for c in waiting]

        archives = []
        for sem in (Semester.query.options(defer(Semester.payload))
                    .filter(Semester.ended_at.isnot(None))
                    .order_by(Semester.ended_at.desc()).all()):
            try:
                summary = json.loads(sem.summary) if sem.summary else {}
            except ValueError:
                summary = {}
            archives.append({'semester': sem, 'summary': summary})

        return render_template('manage/semesters.html', current=current, counts=counts,
                               waiting=waiting_rows, archives=archives)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error loading semesters page')
        flash('Error loading the semester page.', 'danger')
        return redirect(url_for('admin.admin_dashboard'))


@manage_bp.route('/semesters/restart', methods=['POST'])
@login_required
@admin_required
def restart_semester():
    if not _confirmed('RESTART'):
        return _fail('Nothing was changed: type RESTART to confirm.', 'manage.semesters_page')
    try:
        keep_courses = request.form.get('keep_courses') == 'on'
        delete_students = request.form.get('delete_students') == 'on'
        archived, fresh, images = semester_service.archive_and_restart(
            archive_name=request.form.get('archive_name', ''),
            new_name=request.form.get('new_name', ''),
            user_id=session['user_id'],
            keep_courses=keep_courses,
            delete_student_accounts=delete_students,
        )
        audit('semester.restart', 'semester', archived.id,
              f'archived="{archived.name}" new="{fresh.name}" keep_courses={keep_courses} '
              f'delete_students={delete_students}')
        archived_name, fresh_name = archived.name, fresh.name
        db.session.commit()
        _after_commit(images)
        flash(f'"{archived_name}" was saved to the archive and "{fresh_name}" has started. '
              f'You can retrieve the old semester below at any time.', 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error restarting semester')
        flash('Error restarting the semester. Nothing was changed.', 'danger')
    return redirect(url_for('manage.semesters_page'))


def _archived_or_404(semester_id):
    sem = Semester.query.get_or_404(semester_id)
    if sem.ended_at is None or not sem.payload:
        return None
    return sem


@manage_bp.route('/semesters/<int:semester_id>')
@login_required
@admin_required
def view_semester(semester_id):
    sem = _archived_or_404(semester_id)
    if sem is None:
        return _fail('That semester is not archived.', 'manage.semesters_page')
    try:
        report = semester_service.build_archive_report(
            semester_service.unpack_snapshot(sem.payload))
        return render_template('manage/semester_view.html', semester=sem, report=report)
    except Exception:
        current_app.logger.exception('Error reading archive')
        return _fail('Could not read this archive.', 'manage.semesters_page')


@manage_bp.route('/semesters/<int:semester_id>/export.csv')
@login_required
@admin_required
def export_semester(semester_id):
    sem = _archived_or_404(semester_id)
    if sem is None:
        return _fail('That semester is not archived.', 'manage.semesters_page')
    try:
        report = semester_service.build_archive_report(
            semester_service.unpack_snapshot(sem.payload))
        data = semester_service.archive_report_csv(sem, report)
        safe = ''.join(ch if ch.isalnum() else '_' for ch in sem.name)[:60] or 'semester'
        return Response(data, mimetype='text/csv', headers={
            'Content-Disposition': f'attachment; filename="{safe}_attendance.csv"'})
    except Exception:
        current_app.logger.exception('Error exporting archive')
        return _fail('Could not export this archive.', 'manage.semesters_page')


@manage_bp.route('/semesters/<int:semester_id>/restore', methods=['POST'])
@login_required
@admin_required
def restore_semester(semester_id):
    sem = _archived_or_404(semester_id)
    if sem is None:
        return _fail('That semester is not archived.', 'manage.semesters_page')
    if not _confirmed('RESTORE'):
        return _fail('Nothing was changed: type RESTORE to confirm.', 'manage.semesters_page')
    try:
        name = sem.name
        result = semester_service.restore_semester(sem, session['user_id'])
        audit('semester.restore', 'semester', semester_id, f'name="{name}" {result}')
        db.session.commit()
        _after_commit()
        message = (f'"{name}" is the running semester again: {result["courses"]} course(s), '
                   f'{result["sessions"]} session(s), {result["records"]} attendance record(s).')
        if result['archived_previous']:
            message += f' The semester that was running ("{result["archived_previous"]}") was archived first.'
        if result['recreated_accounts']:
            message += (f' {result["recreated_accounts"]} deleted account(s) were re-created without '
                        f'face data; those students must enrol their face again.')
        flash(message, 'success')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error restoring semester')
        flash('Error restoring the semester. Nothing was changed.', 'danger')
    return redirect(url_for('manage.semesters_page'))
