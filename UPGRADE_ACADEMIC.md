# Academic sessions, semesters and course-offering upgrade

## How it works now (read this first)

**Administrator** (Admin -> Academic Calendar)
1. When a semester is over, press **End this semester** (nothing is deleted).
2. Fill the **Start a new semester** form (semester, dates, academic year). The session is handled automatically.
3. The page shows the semester's **student link**. Share it; press **Generate a new link** any time (the old link stops working).

**Lecturer** (My Courses -> Create a course)
1. Create the courses you teach this semester (code, title, level...), or press "Bring all back" for earlier ones.
2. My Courses shows **one class code** at the top (created automatically). Send it to your students: entering it registers a student for **all** your courses this semester, as regular courses. It works only once per student; a course you add later is picked up the next time (already-registered courses are never duplicated). *Generate a new code* replaces it (old one stops working; registered students stay registered).
3. Each course card also shows a **carryover code** for that one course. Give it only to a student who must carry that course over.
4. Approve students if you turned approval on; start attendance sessions and scan faces.

**Student**
1. Opens the semester link: new students create an account and enroll their face; existing students just log in.
2. **Add courses**: type the lecturer's class code and press Register. You are registered for all of that lecturer's courses at once. Add the next lecturer's code the same way. A code cannot be used twice.
3. **Carryover** (separate menu): meet the lecturer of the outstanding course, get the code of *that course*, and enter it there. The course is added as a carryover. A course you are already registered for cannot be registered again.

**Records** (Records menu, lecturers and admin)
Attendance is kept in a quiet archive: one collapsed block per semester -> course -> every student with **name, registration number, attended, missed and percentage**. Search any **name or registration number** to open that student's full history (every course, every session, present/absent). Lecturers only see their own courses; the admin sees everything. Ending a semester never removes any of it.

The sections below describe the data model and migration in detail. Where they mention
administrators assigning courses to lecturers, that is superseded by the workflow above:
lecturers now create their own courses (assignments are recorded automatically).

---------------------------------------------------------------------------


This upgrade adds academic sessions, semesters, an official course catalogue,
lecturer assignments, semester-specific course offerings and flexible
registrations (regular / carryover / resit / deferred) **without rebuilding the
app**. Students still register through the lecturer's link and the existing
student page.

---------------------------------------------------------------------------

## 1. How the system worked before (inspection report)

| Area | What existed |
|---|---|
| Courses | One `courses` row per lecturer-created course (`teacher_id` NOT NULL, unique `course_code`). A "course" was effectively "this lecturer's course right now". |
| Enrollment | `course_enrollments` (student, course, `active`), unique on (student, course) so a student could **never** take the same course twice. `course_enrollment_requests` for approval. |
| Links | Two kinds. (a) `invite_codes`: a teacher-wide `/register?code=` link that created the account **and silently enrolled the student in all the teacher's courses**. (b) `course_enrollment_tokens`: per-course 8-character codes at `/courses/enroll/<code>`. |
| Attendance | `attendance_sessions` (per course, one active per course) -> `course_attendance_records`. Roster = active enrollments of the course. |
| "Semester" | A table `semesters` holding a **destructive snapshot**: "Restart" archived everything then **wiped** courses, rosters, sessions and attendance; "Restore" re-created them. No academic calendar existed. |
| Bulk deletes | "Delete all students / teachers / courses". |
| Student level | Already independent: `students.level`. |

Problems for your goals: no semester concept, a student could not retake a course,
links could enrol a student in the wrong semester, the restart wiped history.

---------------------------------------------------------------------------

## 2. Architecture

### Retained (untouched data)
`users`, `students`, `attendance` (legacy), `invite_codes`, `courses`,
`course_enrollments`, `course_enrollment_requests`, `course_enrollment_tokens`,
`attendance_sessions`, `course_attendance_records`, `audit_log`, `app_state`.

### Modified (nullable columns added only)
| Table | Change | Why |
|---|---|---|
| `courses` | + `credit_units`, `academic_level`, `department`, `status` | A `courses` row **is** the official catalogue entry. `teacher_id` stays as the "first owner"; who may teach it is decided by assignments. |
| `users` | + `can_create_courses` (default false) | Lecturers cannot add official courses unless an admin allows it. |
| `course_enrollment_tokens` | + `course_offering_id`, `revoked_at`, `revoked_by`; `token_code` widened to 64 | Every link belongs to **one offering**. New links are 24-character random tokens; old 8-character links keep working. |
| `attendance_sessions` | + `course_offering_id`; the "one active session" unique index moves from per-course to per-offering | Attendance belongs to an offering (and so to a lecturer, semester and session). |

### Renamed (rows untouched)
`semesters` (old snapshot table) -> **`semester_archives`**. The name `semesters` is now the real calendar table. Old archives remain viewable/exportable (Admin -> Legacy Archives) but can no longer be "restored".

### New tables
| Table | Purpose |
|---|---|
| `academic_sessions` | 2026/2027 etc.: dates and status (`upcoming / active / closed / archived`). |
| `semesters` | First/Second Semester of a session: dates, status, `registration_open` switch. |
| `course_assignments` | Admin allows lecturer X to teach course Y. |
| `course_offerings` | Course + lecturer + semester, optional registration window, `requires_approval`, status (`open / concluded / closed / archived`), admin late-registration exception. |
| `student_course_registrations` | Student + offering, `registration_type`, `approval_status`, `registered_at`. Unique (student, offering): one registration per offering, but the same course in a **new** semester is a new offering, so retakes work. |

`course_enrollments` is **not** reused for this on purpose: its (student, course) unique constraint would block retakes and SQLite cannot drop a constraint without rebuilding (and re-creating) the table, which you forbade. It stays as read-only history; every row is copied across with `legacy_enrollment_id` for traceability.

### Registration flow
```
Admin: session -> semester -> official course -> assign lecturer
Lecturer: offer course in a semester (offering) -> generate link
Student: opens /courses/enroll/<token>  (same page as before)
   -> not logged in?  log in, then returned to the link
   -> page shows the exact offering (course, semester, lecturer)
   -> chooses Regular / Carryover / Resit / Deferred -> Register
   -> row saved against student account + offering
Lecturer: sees the student (or approves/rejects if approval is on)
```
Rules enforced in `app/services/academic.py`: logged-in **student with face enrollment** required (a link never proves identity); link must be active, unexpired, unrevoked, under its use limit; the semester must be active with registration open; the offering must be open and inside its window; duplicate registration blocked (also by a database constraint); registrations whose course level does not fit the student's level (regular must match; carryover/resit/deferred must not be above) go to the lecturer for approval instead of being refused. **A student's level is never changed by any of this.**

### Semester lifecycle
* **Close semester**: registration stops, offerings become read-only (`closed`), any open attendance session is closed. Nothing is deleted; levels are untouched. Admin can grant a time-limited late-registration exception or reopen it.
* **Archive**: semester, session and offerings become protected. Only an audited admin correction (reason required) can change a record.
* **Activate next semester**: lecturers create new offerings; old ones stay as they are.
* Only one session and one semester can be active (set `ALLOW_CONCURRENT_ACADEMIC_PERIODS=true` to allow overlap).

### What was removed
Restart semester, restore semester, delete-all students/teachers/courses. A lecturer who has taught offerings cannot be deleted (deactivate instead). Students no longer browse a catalogue; `/courses/browse` redirects to the code-entry page. The teacher-wide invite link now only creates the account and face enrollment; course registration always uses the per-offering link, so nobody lands in the wrong semester.

---------------------------------------------------------------------------

## 3. Safe migration (Windows PowerShell)

The migration never drops or rewrites data and is safe to run twice. Existing
courses become catalogue entries, each with an assignment and one offering in a
placeholder session called **Legacy Records** (active, so your current links and
open attendance sessions keep working). Rename it to the real session afterwards
(Admin -> Academic Calendar -> More -> Rename).

```powershell
cd C:\path\to\facial-attendance
.\venv\Scripts\Activate.ps1

# 1. BACK UP FIRST
python run.py backup-db
#   SQLite: copies the file next to it (…db.<timestamp>.bak)
#   PostgreSQL: prints the exact pg_dump command; run it, e.g.
#   pg_dump -U <user> -h localhost -p 5432 -F c -f backup-before-academic.dump <dbname>

# 2. Upgrade the database
python run.py init-db

# 3. Verify nothing was lost (exit code 0 = everything accounted for)
python run.py verify-academic
```

Manual verification queries (run in psql / sqlite3):

```sql
-- every old enrollment (+ pending/rejected request) became a registration
SELECT (SELECT COUNT(*) FROM course_enrollments)            AS old_enrollments,
       (SELECT COUNT(*) FROM student_course_registrations
         WHERE legacy_enrollment_id IS NOT NULL)            AS migrated;
-- no attendance session or link without an offering (both must be 0)
SELECT COUNT(*) FROM attendance_sessions WHERE course_offering_id IS NULL;
SELECT COUNT(*) FROM course_enrollment_tokens WHERE course_offering_id IS NULL;
-- history intact
SELECT COUNT(*) FROM course_attendance_records;
SELECT COUNT(*) FROM semester_archives;
```

Rollback: restore the backup from step 1 (the old code cannot run against the
upgraded schema because `semesters` changed meaning).

---------------------------------------------------------------------------

## 4. Running the tests (Windows PowerShell)

```powershell
cd C:\path\to\facial-attendance
.\venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt

# Use an in-memory database so the tests never touch your real data
$env:DATABASE_URL = "sqlite://"
python -m pytest tests -q
Remove-Item Env:DATABASE_URL
```

Covered (`tests/test_academic.py`, `tests/test_semester_admin.py`): session and
semester creation and validation, single-active rule, catalogue and assignment,
lecturer permissions and ownership, the full link -> login -> register flow,
duplicate registration, carryover/resit/multiple registrations, expired /
revoked / used-up / invalid links, identity checks, approval, registration
windows, attendance per offering (wrong offering, duplicates, unapproved
students), semester closure keeping every row and level, late-registration
exception, a new semester with a retaken course, archive protection and audited
corrections, and an upgrade of a **real pre-upgrade database**
(`tests/fixtures/legacy_pre_academic.sqlite`, built with your original code).

---------------------------------------------------------------------------

## 5. Where things are

| Task | Where |
|---|---|
| Start/end semesters, student link | Admin -> Academic Calendar (`/admin/academic/`) |
| All courses (retire/tidy) | Admin -> All Courses |
| Attendance archive and student search | Records (`/records/`) |
| Late registration, reopen concluded offering | Semester page -> offerings table |
| Correct a historical registration | Semester page -> Registrations (reason required) |
| Audit log | Admin -> Audit Log |
| Change a student's level | Admin -> Students (the only way it changes) |
| Create a course, course codes, approvals | Lecturer -> My Courses |
| Code: rules | `app/services/academic.py` |
| Code: migration | `app/services/academic_migration.py` |
| Code: records archive | `app/services/records.py`, `app/blueprints/records.py` |
