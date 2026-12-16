import uuid

from odoo.tests import TransactionCase

from ..controllers.student_portal import _linked_students


class TestEthionyxStudentPortalIdentity(TransactionCase):

    def _create_portal_user(self):
        portal_group = self.env.ref("base.group_portal")
        return self.env["res.users"].with_context(
            no_reset_password=True
        ).create({
            "name": "Student Portal Test",
            "login": "student-portal-%s" % uuid.uuid4().hex,
            "group_ids": [(6, 0, [portal_group.id])],
        })

    def _create_student(self, user):
        student = self.env["op.student"].create({
            "first_name": "Portal",
            "last_name": "Student",
            "gender": "f",
            "user_id": user.id,
        })
        user.partner_id.is_student = True
        return student

    def test_student_lookup_uses_only_the_logged_in_user(self):
        user = self._create_portal_user()
        student = self._create_student(user)
        other_user = self._create_portal_user()

        self.assertEqual(_linked_students(self.env, user), student)
        self.assertFalse(_linked_students(self.env, other_user))

    def test_multiple_student_links_are_not_silently_selected(self):
        user = self._create_portal_user()
        self._create_student(user)
        self._create_student(user)

        self.assertEqual(len(_linked_students(self.env, user)), 2)

    def test_portal_rpc_reads_are_scoped_to_the_linked_student(self):
        user = self._create_portal_user()
        other_user = self._create_portal_user()
        student = self._create_student(user)
        other_student = self._create_student(other_user)
        course = self.env["op.course"].create({
            "name": "Student Portal Scope Grade",
            "code": "SPS-%s" % uuid.uuid4().hex[:8].upper(),
        })
        enrollment = self.env["op.student.course"].create({
            "student_id": student.id,
            "course_id": course.id,
        })
        other_enrollment = self.env["op.student.course"].create({
            "student_id": other_student.id,
            "course_id": course.id,
        })

        self.assertEqual(
            self.env["op.student"].with_user(user).search([]),
            student,
        )
        self.assertEqual(
            self.env["op.student.course"].with_user(user).search([]),
            enrollment,
        )
        self.assertNotIn(
            other_enrollment,
            self.env["op.student.course"].with_user(user).search([]),
        )
