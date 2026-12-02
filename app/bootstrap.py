"""Database bootstrap, run ONCE per deployment (not on every worker start).

    python run.py init-db            # or:  flask --app wsgi init-db

Everything here is idempotent, so it is safe to run on every deploy.
"""
import secrets
import traceback

import click
from sqlalchemy import inspect, text
from werkzeug.security import generate_password_hash

from .extensions import db
from .face_cache import ensure_state_rows
from .models import User, Student, Course, CourseOffering
from .services import academic_migration
from .timeutil import utcnow

# CREATE ... IF NOT EXISTS works on both PostgreSQL and SQLite and, unlike
# db.create_all(), also adds indexes to tables that already exist.
_INDEX_STATEMENTS = [
    # The one-active-session-per-offering unique index is created by
    # services.academic_migration (it needs the offering column to exist first).
    ("session lookup by course",
     "CREATE INDEX IF NOT EXISTS idx_sessions_course_status "
     "ON attendance_sessions (course_id, status)"),
    ("session lookup by offering",
     "CREATE INDEX IF NOT EXISTS idx_sessions_offering_status "
     "ON attendance_sessions (course_offering_id, status)"),
    ("attendance lookup by student",
     "CREATE INDEX IF NOT EXISTS idx_car_student "
     "ON course_attendance_records (student_id)"),
    ("audit log by date",
     "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log (created_at)"),
    ("registrations by offering",
     "CREATE INDEX IF NOT EXISTS idx_reg_offering_status "
     "ON student_course_registrations (course_offering_id, approval_status)"),
    ("registrations by student",
     "CREATE INDEX IF NOT EXISTS idx_reg_student ON student_course_registrations (student_id)"),
    ("offerings by semester",
     "CREATE INDEX IF NOT EXISTS idx_offering_semester ON course_offerings (semester_id)"),
    ("offerings by lecturer",
     "CREATE INDEX IF NOT EXISTS idx_offering_lecturer ON course_offerings (lecturer_id)"),
    ("links by offering",
     "CREATE INDEX IF NOT EXISTS idx_token_offering ON course_enrollment_tokens (course_offering_id)"),
]


def _create_indexes(log):
    for label, statement in _INDEX_STATEMENTS:
        try:
            db.session.execute(text(statement))
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            log(f"  ! Could not create index'{label}': {exc}")


def init_database(app, log=print):
    """Create tables, indexes, counters and the admin account."""
    with app.app_context():
        try:
            log('=' * 50)
            academic_migration.rename_legacy_semesters_table(log)   # must precede create_all()
            db.create_all()
            log('Tables ready: ' + ', '.join(sorted(db.metadata.tables.keys())))

            academic_migration.add_missing_columns(log)
            academic_migration.widen_token_column(log)
            academic_migration.replace_per_course_active_session_index(log)
            _create_indexes(log)
            ensure_state_rows()

            admin_email = (app.config['ADMIN_EMAIL'] or '').strip().lower()
            admin = User.query.filter(db.func.lower(User.email) == admin_email).first()

            if not admin:
                admin_password = app.config['ADMIN_PASSWORD']
                generated = False
                if not admin_password:
                    admin_password = secrets.token_urlsafe(12)
                    generated = True

                admin = User(
                    fullname='Admin',
                    email=admin_email,
                    password=generate_password_hash(admin_password),
                    role='admin',
                    is_approved=True,
                    created_at=utcnow(),
                )
                db.session.add(admin)
                db.session.commit()

                log(f'Admin user created: {admin_email}')
                if generated:
                    log(f'Generated password (SAVE THIS NOW): {admin_password}')
                else:
                    log('Password set from ADMIN_PASSWORD environment variable.')
            else:
                log(f'Admin user already exists: {admin_email}')

            if app.config['SEED_DEMO_DATA']:
                _seed_demo(app, admin, log)
            else:
                log('Demo data seeding skipped (set SEED_DEMO_DATA=true to enable)')

            academic_migration.migrate_legacy_data(log)
            for problem in academic_migration.verify(log):
                log(f'  ! {problem}')

            log('=' * 50)
            log(f'Students: {Student.query.count()}  Users: {User.query.count()}  '
                f'Courses: {Course.query.count()}  Offerings: {CourseOffering.query.count()}')
            log('=' * 50)
            return True
        except Exception as exc:
            log(f'Database initialization error: {exc}')
            traceback.print_exc()
            db.session.rollback()
            return False


def _seed_demo(app, admin, log):
    teacher = User.query.filter_by(role='teacher').first()
    if not teacher:
        teacher_password = secrets.token_urlsafe(12)
        teacher = User(
            fullname='Sample Teacher',
            email='teacher@school.com',
            password=generate_password_hash(teacher_password),
            role='teacher',
            is_approved=True,
            created_at=utcnow(),
        )
        db.session.add(teacher)
        db.session.commit()
        log(f'Sample teacher created: teacher@school.com / {teacher_password}')

    if Course.query.count() == 0:
        db.session.add(Course(
            course_code='CS101',
            course_name='Introduction to Computer Science',
            description='This is a sample course created by the system.',
            schedule='Monday and Wednesday 10:00 AM - 11:30 AM',
            teacher_id=(teacher or admin).id,
            is_active=True,
            created_at=utcnow(),
        ))
        db.session.commit()
        log('Sample course created: CS101')


def backup_database(app, log=print):
    """SQLite: copy the file. PostgreSQL: print the exact pg_dump command to run."""
    import os
    import shutil
    from sqlalchemy.engine.url import make_url
    url = make_url(app.config['SQLALCHEMY_DATABASE_URI'])
    stamp = utcnow().strftime('%Y%m%d-%H%M%S')
    if url.get_backend_name() == 'sqlite':
        if not url.database or url.database == ':memory:':
            log('In-memory database: nothing to back up.')
            return None
        target = f'{url.database}.{stamp}.bak'
        shutil.copy2(url.database, target)
        log(f'Backup written: {os.path.abspath(target)}')
        return target
    log('PostgreSQL detected. Take a backup with pg_dump BEFORE upgrading, for example:')
    log(f'  pg_dump -U {url.username or "<user>"} -h {url.host or "localhost"} -p {url.port or 5432} '
        f'-F c -f backup-{stamp}.dump {url.database}')
    return None


def register_cli(app):
    @app.cli.command('backup-db')
    def backup_db_command():
        """Back up the database (SQLite) or print the pg_dump command (PostgreSQL)."""
        backup_database(app, log=click.echo)

    @app.cli.command('verify-academic')
    def verify_academic_command():
        """Read-only check that the academic upgrade lost nothing."""
        with app.app_context():
            problems = academic_migration.verify(click.echo)
            for p in problems:
                click.echo(f'PROBLEM: {p}')
            if problems:
                raise SystemExit(1)
            click.echo('OK: every enrollment, attendance session and link is accounted for.')

    @app.cli.command('init-db')
    def init_db_command():
        """Create/upgrade tables and the admin account (idempotent)."""
        ok = init_database(app, log=click.echo)
        if not ok:
            raise SystemExit(1)
