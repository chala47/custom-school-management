from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase


class TestEthionyxAttendance(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Course = cls.env["op.course"]
        cls.Batch = cls.env["op.batch"]
        cls.Student = cls.env["op.student"]
        cls.Enrollment = cls.env["op.student.course"]
        cls.Register = cls.env["op.attendance.register"]
        cls.Sheet = cls.env["op.attendance.sheet"]
        cls.Line = cls.env["op.attendance.line"]
        today = fields.Date.today()

        cls.course = cls.Course.create({"name": "Attendance Grade", "code": "EATT1"})
        cls.batch = cls.Batch.create({
            "name": "Attendance Section",
            "code": "EATTSEC",
            "course_id": cls.course.id,
            "start_date": today - timedelta(days=30),
            "end_date": today + timedelta(days=300),
        })
        cls.year = cls.env["op.academic.year"].create({
            "name": "Attendance Academic Year",
            "start_date": today - timedelta(days=30),
            "end_date": today + timedelta(days=300),
        })
        cls.student = cls.Student.create({
            "first_name": "Attendee", "last_name": "Student", "gender": "f",
        })
        cls.Enrollment.create({
            "student_id": cls.student.id,
            "course_id": cls.course.id,
            "batch_id": cls.batch.id,
            "academic_years_id": cls.year.id,
            "state": "running",
        })
        cls.register = cls.Register.create({
            "name": "Daily Attendance",
            "code": "EATTREG",
            "course_id": cls.course.id,
            "batch_id": cls.batch.id,
        })

    def _create_sheet(self, attendance_date=None, **overrides):
        values = {
            "register_id": self.register.id,
            "attendance_date": attendance_date or fields.Date.today(),
            "academic_year_id": self.year.id,
            "ethionyx_managed": True,
        }
        values.update(overrides)
        return self.Sheet.create(values)

    def test_load_mark_all_submit_and_audit(self):
        sheet = self._create_sheet()
        sheet.action_load_enrolled_students()
        self.assertEqual(sheet.attendance_line.mapped("student_id"), self.student)
        self.assertFalse(sheet.attendance_line.attendance_status)

        sheet.action_mark_all_present()
        self.assertEqual(sheet.attendance_line.attendance_status, "present")
        sheet.attendance_done()
        self.assertEqual(sheet.state, "done")
        self.assertEqual(sheet.submitted_by_user_id, self.env.user)
        self.assertTrue(sheet.submitted_at)
        self.assertEqual(sheet.attendance_line.marked_by_user_id, self.env.user)
        self.assertTrue(sheet.attendance_line.marked_at)

    def test_non_enrolled_student_cannot_be_marked(self):
        sheet = self._create_sheet()
        other_student = self.Student.create({
            "first_name": "Not", "last_name": "Enrolled", "gender": "m",
        })
        with self.assertRaises(ValidationError):
            self.Line.create({
                "attendance_id": sheet.id,
                "student_id": other_student.id,
                "ethionyx_managed": True,
            })

    def test_duplicate_student_section_date_is_rejected(self):
        sheet = self._create_sheet()
        sheet.action_load_enrolled_students()
        with self.assertRaises(ValidationError):
            self.Line.create({
                "attendance_id": sheet.id,
                "student_id": self.student.id,
            })

    def test_incomplete_roster_cannot_be_submitted(self):
        sheet = self._create_sheet()
        with self.assertRaises(ValidationError):
            sheet.attendance_done()

    def test_supervisor_can_access_only_assigned_section(self):
        partner_user_group = self.env.ref("base.group_user")
        faculty_group = self.env.ref("openeducat_core.group_op_faculty")
        supervisor = self.env["res.users"].with_context(
            no_reset_password=True
        ).create({
            "name": "Section Supervisor",
            "login": "ethionyx_attendance_supervisor",
            "email": "attendance.supervisor@example.test",
            "group_ids": [(6, 0, [partner_user_group.id, faculty_group.id])],
        })
        faculty = self.env["op.faculty"].create({
            "partner_id": supervisor.partner_id.id,
            "first_name": "Section",
            "last_name": "Supervisor",
            "birth_date": fields.Date.today() - timedelta(days=30 * 365),
            "gender": "female",
        })
        self.batch.supervisor_id = faculty
        sheet = self._create_sheet()
        self.assertEqual(sheet.with_user(supervisor).read(["name"])[0]["name"], sheet.name)

        other_teacher = self.env["res.users"].with_context(
            no_reset_password=True
        ).create({
            "name": "Other Teacher",
            "login": "ethionyx_other_attendance_teacher",
            "email": "attendance.other@example.test",
            "group_ids": [(6, 0, [partner_user_group.id, faculty_group.id])],
        })
        with self.assertRaises(AccessError):
            sheet.with_user(other_teacher).read(["name"])

    def test_administrator_reopens_submitted_attendance_with_reason(self):
        sheet = self._create_sheet()
        sheet.action_load_enrolled_students()
        sheet.action_mark_all_present()
        sheet.attendance_done()
        sheet.action_reopen_for_correction("Corrected after register review")
        self.assertEqual(sheet.state, "draft")
        sheet.attendance_line.write({"attendance_status": "late"})
        self.assertEqual(sheet.attendance_line.attendance_status, "late")
