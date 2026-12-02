import secrets

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, session,
    jsonify, current_app, g, abort
)
from sqlalchemy.exc import IntegrityError

from ..audit import audit
from ..extensions import db, limiter, user_or_ip
from ..decorators import login_required, teacher_or_admin_required
from ..face_core import (
    FaceBusy, FaceInputError, decode_data_url, detect_faces, encode_face,
    get_gate, select_primary_face,
)
from ..models import (
    User, Course, CourseOffering, InviteCode, StudentCourseRegistration, AttendanceSession,
    CourseAttendanceRecord,
)
from ..services import academic
from ..services.academic import AcademicError, NeedsFaceEnrollment
from ..utils import (
    query_students_by_user_ids, query_users_by_ids, get_active_session_for_today,
    build_course_attendance_rows
)
from ..face_cache import get_roster_ids
from ..face_matching import identify_student_for_course
from ..timeutil import utcnow, now_local, to_local

courses_bp = Blueprint('courses', __name__)


def _offering_or_404(offering_id):
    return db.get_or_404(CourseOffering, offering_id)


def _manageable_offering_or_redirect(offering_id):
    """(offering, None) when the current user may manage it, else (None, redirect)."""
    offering = _offering_or_404(offering_id)
    if not academic.can_manage_offering(g.current_user, offering):
        flash('You can only manage your own course offerings.', 'danger')
        return None, redirect(url_for('courses.list_courses'))
    return offering, None


# ─────────────────────────────────────────────
# Lists
# ─────────────────────────────────────────────

@courses_bp.route('/courses')
@login_required
def list_courses():
    try:
        user = g.current_user
        if user.role == 'teacher':
            return redirect(url_for('offerings.my_offerings'))
        if user.role == 'student':
            return redirect(url_for('student.student_courses'))
        if user.role == 'admin':
            return redirect(url_for('academic.catalogue'))
        flash('Invalid user role.', 'danger')
        return redirect(url_for('main.dashboard'))
    except Exception:
        current_app.logger.exception("Error in list_courses")
        flash('An error occurred while loading your courses. Please try again.', 'danger')
        return redirect(url_for('main.dashboard'))


@courses_bp.route('/courses/create', methods=['GET', 'POST'])
@login_required
@teacher_or_admin_required
def create_course():
    """Kept for old links/bookmarks: lecturers create their course on the offerings page."""
    return redirect(url_for('offerings.new_offering'))


@courses_bp.route('/courses/<int:course_id>')
@login_required
def view_course(course_id):
    """Old per-course URL: send people to the offering they actually work with."""
    course = db.get_or_404(Course, course_id)
    user = g.current_user
    if user.role == 'student':
        reg = (StudentCourseRegistration.query.join(CourseOffering).filter(
            StudentCourseRegistration.student_id == user.id, CourseOffering.course_id == course_id)
            .order_by(CourseOffering.id.desc()).first())
        if reg:
            return redirect(url_for('student.student_course_detail', offering_id=reg.course_offering_id))
        flash('You are not registered for this course.', 'warning')
        return redirect(url_for('student.student_courses'))
    q = CourseOffering.query.filter_by(course_id=course.id)
    if user.role == 'teacher':
        q = q.filter_by(lecturer_id=user.id)
    offering = q.order_by(CourseOffering.id.desc()).first()
    if offering is None:
        flash(f'There is no offering of {course.course_code} yet.', 'info')
        if user.role == 'teacher' and academic.is_assigned(user.id, course.id):
            return redirect(url_for('offerings.new_offering', course_id=course.id))
        return redirect(url_for('courses.list_courses'))
    return redirect(url_for('courses.view_offering', offering_id=offering.id))


@courses_bp.route('/offerings/<int:offering_id>')
@login_required
def view_offering(offering_id):
    try:
        offering = _offering_or_404(offering_id)
        user = g.current_user
        if user.role == 'student':
            return redirect(url_for('student.student_course_detail', offering_id=offering.id))
        if not academic.can_manage_offering(user, offering):
            flash('You can only view your own course offerings.', 'danger')
            return redirect(url_for('courses.list_courses'))

        regs = StudentCourseRegistration.query.filter_by(course_offering_id=offering.id).all()
        approved = [r for r in regs if r.approval_status == 'approved']
        pending = [r for r in regs if r.approval_status == 'pending']
        reg_by_user = {r.student_id: r for r in approved}
        profiles = {s.user_id: s for s in query_students_by_user_ids(list(reg_by_user))}
        users_by_id = {u.id: u for u in query_users_by_ids(list(reg_by_user) + [r.student_id for r in pending])}

        sessions = AttendanceSession.query.filter_by(course_offering_id=offering.id).order_by(
            AttendanceSession.session_date.desc()).all()
        total_sessions = len(sessions)
        session_ids = [x.id for x in sessions]
        attended_counts = {}
        if session_ids:
            for uid, n in db.session.query(
                    CourseAttendanceRecord.student_id, db.func.count(CourseAttendanceRecord.id)
            ).filter(CourseAttendanceRecord.session_id.in_(session_ids)
                     ).group_by(CourseAttendanceRecord.student_id).all():
                attended_counts[uid] = n

        enrolled_students, student_attendance = [], {}
        for uid, reg in reg_by_user.items():
            if uid not in profiles or uid not in users_by_id:
                continue
            enrolled_students.append(users_by_id[uid])
            attended = attended_counts.get(uid, 0)
            student_attendance[uid] = {
                'attended': attended, 'total': total_sessions,
                'percentage': round((attended / total_sessions) * 100, 2) if total_sessions else 0}
        enrolled_students.sort(key=lambda u: (u.fullname or '').lower())

        links = sorted(offering.tokens, key=lambda t: t.created_at or utcnow(), reverse=True)
        current_code = next((t for t in links if t.is_valid()), None)
        if current_code is None and offering.is_teaching_open and user.id == offering.lecturer_id:
            # Courses created before codes were automatic: give the lecturer their first code now.
            current_code = academic.ensure_course_code(user, offering)
            db.session.commit()
        return render_template('courses/view_courses.html',
                               course=offering.course, offering=offering,
                               enrolled_students=enrolled_students, student_attendance=student_attendance,
                               registrations=reg_by_user, profiles=profiles,
                               sessions=sessions, pending_registrations=pending, users_by_id=users_by_id,
                               links=links, current_code=current_code, now_utc=utcnow())
    except Exception:
        current_app.logger.exception("Error viewing offering")
        flash('Error loading course.', 'danger')
        return redirect(url_for('courses.list_courses'))


@courses_bp.route('/offerings/<int:offering_id>/start-session', methods=['GET', 'POST'])
@login_required
@teacher_or_admin_required
def start_attendance_session(offering_id):
    offering = _offering_or_404(offering_id)
    course = offering.course

    try:
        if not academic.can_manage_offering(g.current_user, offering):
            flash('You can only start sessions for your own courses.', 'danger')
            return redirect(url_for('courses.list_courses'))

        if not offering.is_teaching_open:
            flash(f'{offering.label} is closed, so no new attendance sessions can be started. '
                  f'Ask an administrator to reopen it if that was a mistake.', 'warning')
            return redirect(url_for('courses.view_offering', offering_id=offering.id))

        active = get_active_session_for_today(offering.id)
        if active:
            flash(f'There is already an active session for this course (started at {active.session_time}).', 'warning')
            return redirect(url_for('courses.view_session', session_id=active.id))

        if request.method == 'POST':
            topic = ((request.form.get('topic') or '').strip() or 'Regular Class')[:200]
            session_token = ''.join(secrets.choice('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789') for _ in range(6))

            local_now = now_local()
            new_session = AttendanceSession(
                course_id=course.id,
                course_offering_id=offering.id,
                session_date=local_now.date(),
                session_time=local_now.time(),
                topic=topic,
                status='active',
                created_by=session['user_id'],
                created_at=utcnow(),
                session_token=session_token
            )

            db.session.add(new_session)
            audit('session.start', 'offering', offering.id, f'topic={topic}')
            db.session.commit()

            flash(f'Attendance session started for {course.course_code}! Token: {session_token}', 'success')
            return redirect(url_for('courses.view_session', session_id=new_session.id))

    except IntegrityError:
        # Another request started a session for this offering a moment ago
        # (database allows only one active session per offering).
        db.session.rollback()
        existing = AttendanceSession.query.filter_by(course_offering_id=offering_id, status='active').first()
        if existing:
            flash('A session for this course is already active.', 'warning')
            return redirect(url_for('courses.view_session', session_id=existing.id))
        flash('Could not start the session. Please try again.', 'danger')

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error starting session")
        flash('Error starting session. Please try again.', 'danger')

    return render_template('courses/start_session.html', course=course, offering=offering)


@courses_bp.route('/courses/session/<int:session_id>')
@login_required
def view_session(session_id):
    try:
        session_obj = db.get_or_404(AttendanceSession, session_id)
        offering = session_obj.offering
        if offering is None:
            flash('This session is not linked to a course offering.', 'danger')
            return redirect(url_for('courses.list_courses'))
        course = offering.course
        user = g.current_user

        if user.role == 'student':
            if not academic.is_registered_and_approved(user.id, offering.id):
                flash('Access denied.', 'danger')
                return redirect(url_for('courses.list_courses'))
        elif not academic.can_manage_offering(user, offering):
            flash('Access denied.', 'danger')
            return redirect(url_for('courses.list_courses'))

        records = CourseAttendanceRecord.query.filter_by(session_id=session_id).all()
        attended_ids = {r.student_id for r in records}

        registered_user_ids = academic.approved_student_ids(offering.id)
        face_enrolled_ids = {s.user_id for s in query_students_by_user_ids(registered_user_ids)}
        face_registered_ids = [uid for uid in registered_user_ids if uid in face_enrolled_ids]
        users_by_id = {u.id: u for u in query_users_by_ids(face_registered_ids)}
        enrolled_users = [users_by_id[uid] for uid in face_registered_ids if uid in users_by_id]

        total_enrolled = len(enrolled_users)
        present_count = len(records)
        absent_count = max(total_enrolled - present_count, 0)
        record_users = {u.id: u for u in query_users_by_ids([r.student_id for r in records])}

        return render_template('courses/view_session.html',
                             attendance_session=session_obj,
                             course=course, offering=offering,
                             records=records,
                             record_users=record_users,
                             enrolled_users=enrolled_users,
                             attended_ids=attended_ids,
                             total_enrolled=total_enrolled,
                             present_count=present_count,
                             absent_count=absent_count)

    except Exception:
        current_app.logger.exception("Error viewing session")
        flash('Error loading session.', 'danger')
        return redirect(url_for('courses.list_courses'))


@courses_bp.route('/courses/session/<int:session_id>/end', methods=['POST'])
@login_required
@teacher_or_admin_required
def end_attendance_session(session_id):
    session_obj = db.get_or_404(AttendanceSession, session_id)
    offering = session_obj.offering
    if offering is None:
        abort(404)

    try:
        if not academic.can_manage_offering(g.current_user, offering):
            flash('Access denied.', 'danger')
            return redirect(url_for('courses.list_courses'))

        session_obj.status = 'closed'
        audit('session.end', 'session', session_id)
        db.session.commit()

        present_count = CourseAttendanceRecord.query.filter_by(session_id=session_id).count()
        total_enrolled = session_obj.get_total_enrolled()

        flash(f'Session ended. {present_count}/{total_enrolled} students marked present.', 'info')

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error ending session")
        flash('Error ending session. Please try again.', 'danger')

    return redirect(url_for('courses.view_offering', offering_id=offering.id))


@courses_bp.route('/offerings/<int:offering_id>/end-semester', methods=['POST'])
@login_required
@teacher_or_admin_required
def end_course_semester(offering_id):
    """The lecturer confirms they have concluded this course with the students.

    Closes any session still open and makes the offering read-only (history is
    kept). The administrator sees who concluded it and when, and can reopen it."""
    offering = _offering_or_404(offering_id)
    try:
        academic.conclude_offering(g.current_user, offering)
        db.session.commit()
        flash(f'{offering.course.course_code} is concluded for this semester. The administrator can now see it.',
              'success')
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error concluding offering')
        flash('Could not end the semester for this course. Please try again.', 'danger')
    return redirect(url_for('courses.view_offering', offering_id=offering.id))


def _already_marked_response(student_name, marked_at):
    return jsonify({
        'success': True,
        'already_marked': True,
        'student_name': student_name,
        'message': f'{student_name} was already marked present for this session.',
        'time': to_local(marked_at).strftime('%H:%M:%S') if marked_at else '',
    })


@courses_bp.route('/courses/session/<int:session_id>/mark', methods=['POST'])
@limiter.limit(lambda: current_app.config['SCAN_RATE_LIMIT'], key_func=user_or_ip)
@login_required
@teacher_or_admin_required
def mark_course_attendance(session_id):
    """Runs on the teacher/admin's device at the front of the room. Each
    camera scan is matched against ALL registered faces (strict threshold +
    ambiguity margin), then checked against this course's roster."""
    cfg = current_app.config
    try:
        data = request.get_json(silent=True)
        if not data or not isinstance(data.get('image'), str):
            return jsonify({'success': False, 'message': 'No image data received'})

        session_obj = db.session.get(AttendanceSession, session_id)
        if not session_obj:
            return jsonify({'success': False, 'message': 'Invalid session'})

        offering = session_obj.offering
        if offering is None:
            return jsonify({'success': False, 'message': 'This session is not linked to a course offering'})

        user = g.current_user
        if not academic.can_manage_offering(user, offering):
            return jsonify({'success': False, 'message': 'You do not have permission to run attendance for this course'})

        if not offering.is_teaching_open:
            return jsonify({'success': False, 'closed': True,
                            'message': 'This course offering is closed for the semester'})

        # Also closes a session left open since a previous day.
        active = get_active_session_for_today(offering.id)
        if session_obj.status != 'active' or not active or active.id != session_obj.id:
            return jsonify({'success': False, 'closed': True, 'message': 'This attendance session is closed'})

        # Cheap checks BEFORE the expensive face work.
        if not get_roster_ids(offering.id):
            if not academic.approved_student_ids(offering.id):
                return jsonify({'success': False, 'message': 'No students are registered for this course.'})
            return jsonify({'success': False, 'message': 'No registered students in this course have completed face enrollment yet.'})

        try:
            _, img_rgb = decode_data_url(
                data['image'],
                max_pixels=cfg['FACE_MAX_IMAGE_PIXELS'],
                max_dim=cfg['FACE_DETECT_MAX_DIM'],
            )
        except FaceInputError as exc:
            return jsonify({'success': False, 'message': str(exc)})

        try:
            with get_gate(cfg['FACE_MAX_CONCURRENT']).slot(timeout=cfg['FACE_QUEUE_TIMEOUT']):
                boxes = detect_faces(img_rgb)
                box, face_status = select_primary_face(
                    boxes, cfg['FACE_MIN_SIZE_PX'], cfg['FACE_PRIMARY_RATIO'])
                encoding = encode_face(img_rgb, box, cfg['FACE_SCAN_JITTERS']) if box is not None else None
        except FaceBusy:
            return jsonify({'success': False, 'busy': True,
                            'message': 'Server is busy - retrying...'}), 503
        except FaceInputError as exc:
            return jsonify({'success': False, 'message': str(exc)})

        if face_status == 'no_face':
            return jsonify({'success': False, 'idle': True, 'message': 'No face in frame.'})
        if face_status == 'too_small':
            return jsonify({'success': False, 'idle': True,
                            'message': 'Face is too far away - please step closer to the camera.'})
        if face_status == 'multiple':
            return jsonify({'success': False, 'message': 'Multiple faces in frame - one student at a time, please.'})

        matched, status, best_distance = identify_student_for_course(encoding, offering.id)

        if status == 'unknown':
            return jsonify({'success': False, 'message': 'Face not recognized as a registered student.'})

        if status == 'not_enrolled':
            return jsonify({'success': False, 'message': 'This person is not registered (or not approved) for this course.'})

        if status == 'ambiguous':
            return jsonify({
                'success': False,
                'ambiguous': True,
                'message': (
                    'This face is too similar to more than one registered '
                    'student to mark attendance automatically. Please '
                    'move closer with better lighting, or use "Mark present" '
                    'next to the student on the session page.'
                )
            })

        confidence = max(0, min(100, (1 - best_distance) * 100))

        existing = CourseAttendanceRecord.query.filter_by(
            session_id=session_id, student_id=matched.user_id
        ).first()
        if existing:
            return _already_marked_response(matched.fullname, existing.marked_at)

        record = CourseAttendanceRecord(
            session_id=session_id,
            student_id=matched.user_id,
            face_confidence=confidence,
            status='present',
            marked_at=utcnow()
        )
        db.session.add(record)
        try:
            db.session.commit()
        except IntegrityError:
            # Two scans of the same student raced; the other one won.
            db.session.rollback()
            existing = CourseAttendanceRecord.query.filter_by(
                session_id=session_id, student_id=matched.user_id
            ).first()
            return _already_marked_response(matched.fullname, existing.marked_at if existing else None)

        return jsonify({
            'success': True,
            'already_marked': False,
            'student_name': matched.fullname,
            'student_id': matched.user_id,
            'confidence': round(confidence, 2),
            'time': now_local().strftime('%H:%M:%S'),
            'message': f'✅ {matched.fullname} marked present.'
        })

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error marking course attendance")
        return jsonify({'success': False, 'message': 'Error marking attendance. Please try again.'})


def _manage_session_or_abort(session_id):
    """Load a session + its offering and make sure the current user may manage it."""
    session_obj = db.session.get(AttendanceSession, session_id)
    if not session_obj or session_obj.offering is None:
        abort(404)
    if not academic.can_manage_offering(g.current_user, session_obj.offering):
        abort(403)
    return session_obj, session_obj.offering


def _attendance_correction_blocked(offering):
    """Closed offerings are read-only; only an administrator, with a reason, may correct them."""
    reason = (request.form.get('reason') or '').strip()
    return academic.attendance_write_block_reason(offering, g.current_user, reason)


@courses_bp.route('/courses/session/<int:session_id>/manual-mark', methods=['POST'])
@login_required
@teacher_or_admin_required
def manual_mark_attendance(session_id):
    """Teacher override for students the camera cannot recognise (poor light,
    glasses, look-alikes, no face enrolled yet...). Always recorded with the
    teacher's name and reason, and written to the audit log."""
    session_obj, offering = _manage_session_or_abort(session_id)
    blocked = _attendance_correction_blocked(offering)
    if blocked:
        flash(blocked, 'danger')
        return redirect(url_for('courses.view_session', session_id=session_id))

    try:
        student_user_id = request.form.get('student_user_id', type=int)
        reason = (request.form.get('reason') or '').strip()[:100]

        if not student_user_id or not academic.is_registered_and_approved(student_user_id, offering.id):
            flash('That student is not registered for this course.', 'danger')
            return redirect(url_for('courses.view_session', session_id=session_id))

        student_user = db.session.get(User, student_user_id)
        name = student_user.fullname if student_user else f'user {student_user_id}'

        existing = CourseAttendanceRecord.query.filter_by(
            session_id=session_id, student_id=student_user_id).first()
        if existing:
            flash(f'{name} is already marked present.', 'info')
            return redirect(url_for('courses.view_session', session_id=session_id))

        remarks = f"Manual - {g.current_user.fullname}" + (f": {reason}" if reason else '')
        db.session.add(CourseAttendanceRecord(
            session_id=session_id,
            student_id=student_user_id,
            face_confidence=None,
            status='present',
            remarks=remarks[:200],
            marked_at=utcnow(),
        ))
        audit('attendance.manual_mark', 'session', session_id,
              f'student_user_id={student_user_id} reason={reason or "-"}')
        db.session.commit()
        flash(f'{name} marked present manually.', 'success')

    except IntegrityError:
        db.session.rollback()
        flash('That student was just marked present.', 'info')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error marking attendance manually')
        flash('Could not mark attendance. Please try again.', 'danger')

    return redirect(url_for('courses.view_session', session_id=session_id))


@courses_bp.route('/courses/session/<int:session_id>/manual-unmark', methods=['POST'])
@login_required
@teacher_or_admin_required
def manual_unmark_attendance(session_id):
    """Remove a mistaken attendance record (e.g. wrong person was scanned)."""
    session_obj, offering = _manage_session_or_abort(session_id)
    blocked = _attendance_correction_blocked(offering)
    if blocked:
        flash(blocked, 'danger')
        return redirect(url_for('courses.view_session', session_id=session_id))

    try:
        student_user_id = request.form.get('student_user_id', type=int)
        record = None
        if student_user_id:
            record = CourseAttendanceRecord.query.filter_by(
                session_id=session_id, student_id=student_user_id).first()
        if not record:
            flash('No attendance record found for that student.', 'warning')
            return redirect(url_for('courses.view_session', session_id=session_id))

        audit('attendance.unmark', 'session', session_id,
              f'student_user_id={student_user_id} previous_remarks={record.remarks or "-"} '
              f'confidence={record.face_confidence} reason={(request.form.get("reason") or "-")[:100]}')
        db.session.delete(record)
        db.session.commit()
        flash('Attendance record removed.', 'success')

    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error removing attendance record')
        flash('Could not remove the record. Please try again.', 'danger')

    return redirect(url_for('courses.view_session', session_id=session_id))


# ─────────────────────────────────────────────
# Student registration (the page students land on from a lecturer's link)
# ─────────────────────────────────────────────

def _after_registration():
    return redirect(url_for('courses.enroll_with_token'))


def _register_with_lecturer_code(user, lc, code):
    """Register the student for ALL of a lecturer's courses. Returns a redirect."""
    try:
        result = academic.register_via_lecturer_code(user, lc)
    except NeedsFaceEnrollment as exc:
        session['after_enroll'] = url_for('courses.enroll_via_link', token_code=code)
        flash(str(exc), 'warning')
        return redirect(url_for('student.enroll'))
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return _after_registration()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error registering with a lecturer code')
        flash('Error registering. Please try again.', 'danger')
        return _after_registration()

    created, existing, blocked = result['created'], result['existing'], result['blocked']
    lecturer = lc.lecturer.fullname
    if created:
        names = ', '.join(r.offering.course.course_code for r in created)
        waiting = [r for r in created if r.approval_status == 'pending']
        msg = f'Registered for {len(created)} course(s) with {lecturer}: {names}.'
        if waiting:
            msg += (f' {len(waiting)} of them wait for the lecturer\'s approval: '
                    + ', '.join(r.offering.course.course_code for r in waiting) + '.')
        flash(msg, 'success')
    elif existing:
        flash(f'You have already registered for all of {lecturer}\'s courses. A code cannot be used twice. '
              f'For an outstanding course, use the Carryover menu.', 'info')
    for offering, why in blocked:
        flash(f'{offering.course.course_code} was not added: {why}', 'warning')
    return _after_registration()


def _register_carryover(user, token, code):
    """Register the student for ONE course as a carryover. Returns a redirect."""
    back = redirect(url_for('courses.carryover'))
    try:
        reg, created = academic.register_via_link(user, token, 'carryover')
        course = reg.offering.course
        if not created:
            flash(f'You have already registered for {course.course_code} ({reg.registration_type}, '
                  f'{reg.approval_status}). A course cannot be registered twice.', 'info')
        elif reg.approval_status == 'pending':
            flash(f'Carryover {course.course_code} received. It is waiting for your lecturer\'s approval.', 'success')
        else:
            flash(f'Carryover registered: {course.course_code} - {course.course_name}.', 'success')
        return back
    except NeedsFaceEnrollment as exc:
        session['after_enroll'] = url_for('courses.enroll_via_link', token_code=code)
        flash(str(exc), 'warning')
        return redirect(url_for('student.enroll'))
    except AcademicError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error registering carryover')
        flash('Error registering for the course. Please try again.', 'danger')
    return back


def _explain_wrong_code(code, expected):
    """A helpful message when the typed code is the wrong KIND of code (or unknown)."""
    if academic.find_lecturer_code(code):
        if expected == 'carryover':
            return ("That is a lecturer's class code. Enter it under Add courses. "
                    "Here you need the code of the ONE course you are carrying over.")
    elif academic.find_link(code):
        if expected == 'lecturer':
            return ("That is a single-course code. It is only for carryover courses: "
                    "enter it in the Carryover menu.")
    if InviteCode.query.filter_by(code=code.strip()).first() is not None:
        return ('That is a sign-up code (it creates accounts), not a course code. '
                "Ask your lecturer for their registration code.")
    return 'That code is not valid. Check it and try again.'


@courses_bp.route('/courses/enroll/<token_code>', methods=['GET', 'POST'])
@limiter.limit(lambda: current_app.config['REGISTRATION_RATE_LIMIT'], key_func=user_or_ip, methods=['POST'])
def enroll_via_link(token_code):
    """Opens from a shared link. A lecturer's class code lists every course it adds; a
    single-course code adds that course as a carryover. Log in first, then confirm."""
    if not session.get('user_id'):
        session['after_login'] = url_for('courses.enroll_via_link', token_code=token_code)
        flash('Please log in with your student account to register.', 'info')
        return redirect(url_for('auth.login'))

    user = db.session.get(User, session['user_id'])
    if not user or user.role != 'student':
        flash('Only students can register for courses.', 'danger')
        return redirect(url_for('main.dashboard'))

    lc = academic.find_lecturer_code(token_code)
    if lc is not None:
        if request.method == 'POST':
            return _register_with_lecturer_code(user, lc, token_code)
        offerings = academic.lecturer_offerings(lc)
        have = {r.course_offering_id: r for r in StudentCourseRegistration.query.filter_by(student_id=user.id).all()}
        return render_template('courses/enroll_course.html', kind='lecturer', lc=lc, offerings=offerings,
                               have=have, block_reason=academic.lecturer_code_block_reason(lc),
                               token_code=token_code, link=None, offering=None, course=None)

    token = academic.find_link(token_code)
    if token is not None:
        if request.method == 'POST':
            return _register_carryover(user, token, token_code)
        reason = academic.link_block_reason(token)
        offering = token.offering
        if reason is None and offering is not None:
            reason = academic.registration_block_reason(offering)
        existing = StudentCourseRegistration.query.filter_by(
            student_id=user.id, course_offering_id=offering.id).first() if offering else None
        return render_template('courses/enroll_course.html', kind='carryover', link=token, offering=offering,
                               course=offering.course if offering else None, block_reason=reason,
                               existing=existing, token_code=token_code)

    return render_template('courses/enroll_course.html', kind='invalid', link=None, offering=None, course=None,
                           block_reason=_explain_wrong_code(token_code, 'lecturer'), token_code=token_code)


def _student_only():
    if session.get('user_role') != 'student':
        flash('Only students can register for courses.', 'danger')
        return redirect(url_for('main.dashboard'))
    return None


@courses_bp.route('/courses/enroll', methods=['GET', 'POST'])
@limiter.limit(lambda: current_app.config['REGISTRATION_RATE_LIMIT'], key_func=user_or_ip, methods=['POST'])
@login_required
def enroll_with_token():
    """Add courses: the student types the ONE code their lecturer gave the class and is
    registered for all of that lecturer's courses."""
    denied = _student_only()
    if denied:
        return denied
    if request.method == 'POST':
        code = (request.form.get('token_code') or '').strip()
        if not code:
            flash('Please enter your lecturer\'s code.', 'danger')
        else:
            lc = academic.find_lecturer_code(code)
            if lc is None:
                flash(_explain_wrong_code(code, 'lecturer'), 'danger')
            else:
                return _register_with_lecturer_code(db.session.get(User, session['user_id']), lc, code)

    semester = academic.get_active_semester()
    mine = StudentCourseRegistration.query.filter_by(student_id=session['user_id']).all()
    mine = [r for r in mine if semester and r.offering.semester_id == semester.id]
    mine.sort(key=lambda r: r.offering.course.course_code)
    return render_template('courses/enroll_course.html', kind='entry', link=None, offering=None, course=None,
                           my_regs=mine, semester=semester)


@courses_bp.route('/courses/carryover', methods=['GET', 'POST'])
@limiter.limit(lambda: current_app.config['REGISTRATION_RATE_LIMIT'], key_func=user_or_ip, methods=['POST'])
@login_required
def carryover():
    """Carryover courses: the student meets the lecturer, gets the code of THAT course and
    registers it here."""
    denied = _student_only()
    if denied:
        return denied
    if request.method == 'POST':
        code = (request.form.get('token_code') or '').strip()
        if not code:
            flash('Please enter the course code from your lecturer.', 'danger')
        else:
            token = academic.find_link(code)
            if token is None:
                flash(_explain_wrong_code(code, 'carryover'), 'danger')
            else:
                return _register_carryover(db.session.get(User, session['user_id']), token, code)

    mine = [r for r in StudentCourseRegistration.query.filter_by(student_id=session['user_id'],
                                                                registration_type='carryover').all()]
    mine.sort(key=lambda r: (r.offering.semester.start_date, r.id), reverse=True)
    return render_template('courses/carryover.html', my_regs=mine, semester=academic.get_active_semester())


@courses_bp.route('/attendance-report')
@login_required
@teacher_or_admin_required
def attendance_report():
    """Every enrolled, face-registered student's attendance rate,
    grouped by course. Admins see every course; teachers see only their
    own. Optional ?course=<id> filters to a single course."""
    try:
        user = g.current_user

        all_offerings = academic.offerings_for(user)
        all_offerings.sort(key=lambda o: (o.course.course_code, -o.id))

        selected_course_id = request.args.get('course', type=int)     # an OFFERING id (name kept for old links)
        offerings_to_show = all_offerings
        if selected_course_id:
            offerings_to_show = [o for o in all_offerings if o.id == selected_course_id]
        elif academic.get_active_semester():
            # By default show the running semester; pick another offering to see history.
            active = academic.get_active_semester()
            offerings_to_show = [o for o in all_offerings if o.semester_id == active.id]

        report = []
        for offering in offerings_to_show:
            student_rows, total_sessions = build_course_attendance_rows(offering)
            report.append({
                'course': offering.course,
                'offering': offering,
                'total_sessions': total_sessions,
                'students': student_rows
            })

        return render_template('attendance_report.html',
                             report=report,
                             all_courses=all_offerings,
                             selected_course_id=selected_course_id)

    except Exception:
        current_app.logger.exception("Error loading attendance report")
        flash('Error loading attendance report.', 'danger')
        return redirect(url_for('main.dashboard'))


@courses_bp.route('/attendance-report/print/<int:offering_id>')
@login_required
@teacher_or_admin_required
def print_attendance_report(offering_id):
    """Clean, printable per-offering attendance report."""
    try:
        offering = db.get_or_404(CourseOffering, offering_id)
        course = offering.course

        if not academic.can_manage_offering(g.current_user, offering):
            flash('You can only print attendance reports for your own courses.', 'danger')
            return redirect(url_for('courses.attendance_report'))

        student_rows, total_sessions = build_course_attendance_rows(offering)

        return render_template('attendance_report_print.html',
                             course=course, offering=offering,
                             student_rows=student_rows,
                             total_sessions=total_sessions,
                             generated_at=now_local())

    except Exception:
        current_app.logger.exception("Error loading printable attendance report")
        flash('Error loading printable attendance report.', 'danger')
        return redirect(url_for('courses.attendance_report'))