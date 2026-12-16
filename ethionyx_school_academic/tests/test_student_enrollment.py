from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase


class TestEthionyxStudentEnrollment(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Course = cls.env["op.course"]
        cls.Batch = cls.env["op.batch"]
        cls.Subject = cls.env["op.subject"]
        cls.AcademicYear = cls.env["op.academic.year"]
        cls.Student = cls.env["op.student"]
        cls.Enrollment = cls.env["op.student.course"]

        today = fields.Date.today()
        cls.course = cls.Course.create({"name": "Grade 7", "code": "E7"})
        cls.other_course = cls.Course.create({"name": "Grade 8", "code": "E8"})
        cls.batch = cls.Batch.create({
            "name": "7A",
            "code": "E7A",
            "course_id": cls.course.id,
            "start_date": today,
            "end_date": today + timedelta(days=365),
        })
        cls.other_batch = cls.Batch.create({
            "name": "8A",
            "code": "E8A",
            "course_id": cls.other_course.id,
            "start_date": today,
            "end_date": today + timedelta(days=365),
        })
        cls.subject = cls.Subject.create({"name": "Math", "code": "EMATH"})
        cls.other_subject = cls.Subject.create({"name": "Art", "code": "EART"})
        cls.course.subject_ids = [(4, cls.subject.id)]
        cls.other_course.subject_ids = [(4, cls.other_subject.id)]
        cls.year_one = cls.AcademicYear.create({
            "name": "Year One",
            "start_date": today,
            "end_date": today + timedelta(days=365),
        })
        cls.year_two = cls.AcademicYear.create({
            "name": "Year Two",
            "start_date": today + timedelta(days=366),
            "end_date": today + timedelta(days=731),
        })
        cls.student = cls.Student.create({
            "first_name": "Ada", "last_name": "Learner", "gender": "f",
        })

    def _enrollment_vals(self, **overrides):
        values = {
            "student_id": self.student.id,
            "course_id": self.course.id,
            "batch_id": self.batch.id,
            "academic_years_id": self.year_one.id,
            "ethionyx_managed": True,
        }
        values.update(overrides)
        return values

    def test_same_student_can_enroll_in_same_section_in_next_year(self):
        first = self.Enrollment.create(self._enrollment_vals())
        second = self.Enrollment.create(self._enrollment_vals(
            academic_years_id=self.year_two.id,
        ))
        self.assertEqual(first.student_id, second.student_id)

    def test_duplicate_active_enrollment_in_same_year_is_rejected(self):
        self.Enrollment.create(self._enrollment_vals())
        with self.assertRaises(ValidationError):
            self.Enrollment.create(self._enrollment_vals())

    def test_section_must_belong_to_selected_grade(self):
        with self.assertRaises(ValidationError):
            self.Enrollment.create(self._enrollment_vals(batch_id=self.other_batch.id))

    def test_ethionyx_enrollment_requires_academic_year(self):
        with self.assertRaises(ValidationError):
            self.Enrollment.create(self._enrollment_vals(academic_years_id=False))

    def test_subjects_must_belong_to_grade(self):
        with self.assertRaises(ValidationError):
            self.Enrollment.create(self._enrollment_vals(
                subject_ids=[(6, 0, [self.other_subject.id])],
            ))

    def test_legacy_enrollment_can_still_omit_student_section_and_year(self):
        legacy = self.Enrollment.create({
            "course_id": self.course.id,
            "ethionyx_managed": False,
        })
        self.assertFalse(legacy.academic_years_id)

    def test_registration_wizard_creates_student_and_initial_enrollment(self):
        wizard = self.env["ethionyx.school.student.registration"].create({
            "first_name": "Grace",
            "last_name": "Newstudent",
            "gender": "f",
            "course_id": self.course.id,
            "batch_id": self.batch.id,
            "academic_years_id": self.year_one.id,
            "subject_ids": [(6, 0, [self.subject.id])],
        })
        action = wizard.action_register_student()
        student = self.Student.browse(action["res_id"])
        enrollment = self.Enrollment.search([
            ("student_id", "=", student.id),
            ("ethionyx_managed", "=", True),
        ])
        self.assertEqual(len(enrollment), 1)
        self.assertEqual(enrollment.course_id, self.course)
        self.assertIn(self.subject, enrollment.subject_ids)
