"""Attendance records: a quiet archive, closed by default, organised by semester.

Index: one collapsed block per semester. Course page: every student with name,
registration number, sessions attended / missed and percentage. Search: find a
student by name or registration number and see all their attendance.
"""
from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from ..decorators import login_required, teacher_or_admin_required
from ..extensions import db
from ..models import CourseOffering
from ..services import academic, records

records_bp = Blueprint('records', __name__, url_prefix='/records')


@records_bp.route('/')
@login_required
@teacher_or_admin_required
def index():
    groups = records.semesters_with_offerings(g.current_user)
    counts = records.offering_counts([o.id for _, offs in groups for o in offs])
    query = (request.args.get('q') or '').strip()
    results = records.search_students(g.current_user, query) if query else None
    return render_template('records/index.html', groups=groups, counts=counts, q=query, results=results)


@records_bp.route('/course/<int:offering_id>')
@login_required
@teacher_or_admin_required
def course(offering_id):
    offering = db.get_or_404(CourseOffering, offering_id)
    if not academic.can_manage_offering(g.current_user, offering):
        flash('You can only view records of your own courses.', 'danger')
        return redirect(url_for('records.index'))
    rows, total = records.offering_rows(offering)
    return render_template('records/course.html', offering=offering, rows=rows, total_sessions=total)


@records_bp.route('/student/<int:user_id>')
@login_required
@teacher_or_admin_required
def student(user_id):
    data = records.student_history(g.current_user, user_id)
    if data is None:
        flash('No records found for that student.', 'warning')
        return redirect(url_for('records.index'))
    return render_template('records/student.html', **data)
