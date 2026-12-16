from odoo import _, api, fields, models
from odoo.exceptions import AccessError


ADMIN_GROUPS = (
    "openeducat_core.group_op_back_office_admin",
    "openeducat_exam.group_op_exam_admin",
)


def _is_school_admin(env):
    return env.su or any(env.user.has_group(group) for group in ADMIN_GROUPS)


def _teacher_enrollment_domain(assignment):
    domain = [
        ("course_id", "=", assignment.course_id.id),
        ("batch_id", "=", assignment.batch_id.id),
        ("academic_years_id", "=", assignment.academic_year_id.id),
        ("state", "=", "running"),
        ("student_id.active", "=", True),
    ]
    if assignment.subject_id:
        domain += ["|", ("subject_ids", "=", False), ("subject_ids", "in", assignment.subject_id.ids)]
    return domain


def _student_ids_for_teacher_users(env, user_ids):
    Assignment = env["ethionyx.school.teacher.assignment"].sudo()
    Enrollment = env["op.student.course"].sudo()
    students = set()
    for assignment in Assignment.search([
        ("active", "=", True), ("faculty_id.partner_id.user_ids", "in", user_ids)
    ]):
        students.update(Enrollment.search(_teacher_enrollment_domain(assignment)).mapped("student_id").ids)

    # Section supervisors also need read access to their currently enrolled
    # pupils for the existing attendance workflow.
    supervised_batches = env["op.batch"].sudo().search([
        ("supervisor_id.partner_id.user_ids", "in", user_ids),
    ])
    if supervised_batches:
        students.update(Enrollment.search([
            ("batch_id", "in", supervised_batches.ids), ("state", "=", "running"),
            ("student_id.active", "=", True),
        ]).mapped("student_id").ids)
    return sorted(students)


def _enrollment_ids_for_teacher_users(env, user_ids):
    Assignment = env["ethionyx.school.teacher.assignment"].sudo()
    Enrollment = env["op.student.course"].sudo()
    enrollment_ids = set()
    for assignment in Assignment.search([
        ("active", "=", True), ("faculty_id.partner_id.user_ids", "in", user_ids)
    ]):
        enrollment_ids.update(Enrollment.search(_teacher_enrollment_domain(assignment)).ids)

    supervised_batches = env["op.batch"].sudo().search([
        ("supervisor_id.partner_id.user_ids", "in", user_ids),
    ])
    if supervised_batches:
        enrollment_ids.update(Enrollment.search([
            ("batch_id", "in", supervised_batches.ids), ("state", "=", "running"),
            ("student_id.active", "=", True),
        ]).ids)
    return sorted(enrollment_ids)


class EthionyxTeacherAssignmentPortal(models.Model):
    _inherit = "ethionyx.school.teacher.assignment"

    student_enrollment_ids = fields.Many2many(
        "op.student.course", compute="_compute_portal_students", string="Enrolled Students", readonly=True)
    student_count = fields.Integer(compute="_compute_portal_students", string="Enrolled Students")
    assignment_status = fields.Selection(
        [("active", "Active"), ("inactive", "Inactive")], compute="_compute_assignment_status", string="Assignment Status")
    supervisor_id = fields.Many2one(related="batch_id.supervisor_id", string="Section Supervisor", readonly=True)

    def _check_teacher_portal_access(self):
        if _is_school_admin(self.env):
            return
        faculty_ids = self.env["op.faculty"].sudo().search([
            ("partner_id.user_ids", "in", [self.env.uid])
        ]).ids
        if not faculty_ids or any(row.faculty_id.id not in faculty_ids for row in self):
            raise AccessError(_("You can only open classes assigned to your teacher account."))

    @api.depends("course_id", "batch_id", "subject_id", "academic_year_id", "active")
    def _compute_portal_students(self):
        Enrollment = self.env["op.student.course"].sudo()
        for assignment in self:
            rows = Enrollment.search(_teacher_enrollment_domain(assignment))
            assignment.student_enrollment_ids = rows
            assignment.student_count = len(rows.mapped("student_id"))

    @api.depends("active")
    def _compute_assignment_status(self):
        for assignment in self:
            assignment.assignment_status = "active" if assignment.active else "inactive"

    def action_open_teacher_class(self):
        self.ensure_one()
        self._check_teacher_portal_access()
        return {
            "type": "ir.actions.act_window",
            "name": _("Class Details"),
            "res_model": self._name,
            "view_mode": "form",
            "views": [(self.env.ref("ethionyx_school_academic.view_teacher_portal_class_form").id, "form")],
            "res_id": self.id,
            "target": "current",
        }


class OpStudentTeacherPortal(models.Model):
    _inherit = "op.student"

    ethionyx_teacher_portal_user_ids = fields.Many2many(
        "res.users", compute="_compute_teacher_portal_user_ids",
        search="_search_teacher_portal_user_ids", string="Authorized Teachers", readonly=True)
    teacher_guardian_contacts = fields.Text(
        string="Linked Parent / Guardian Contacts", compute="_compute_teacher_guardian_contacts",
        compute_sudo=True, readonly=True,
        groups="openeducat_core.group_op_faculty,openeducat_core.group_op_back_office_admin,openeducat_exam.group_op_exam_admin")
    teacher_term_result_ids = fields.One2many(
        "ethionyx.school.term.result", "student_id", string="Academic Performance", readonly=True,
        groups="openeducat_core.group_op_faculty,openeducat_core.group_op_back_office_admin,openeducat_exam.group_op_exam_admin")

    @api.depends("course_detail_ids.state", "course_detail_ids.course_id", "course_detail_ids.batch_id",
                 "course_detail_ids.academic_years_id", "course_detail_ids.subject_ids", "active")
    def _compute_teacher_portal_user_ids(self):
        Assignment = self.env["ethionyx.school.teacher.assignment"].sudo()
        for student in self:
            user_ids = set()
            enrollments = student.course_detail_ids.filtered(lambda row: row.state == "running")
            for enrollment in enrollments:
                assignments = Assignment.search([
                    ("active", "=", True),
                    ("course_id", "=", enrollment.course_id.id),
                    ("batch_id", "=", enrollment.batch_id.id),
                    ("academic_year_id", "=", enrollment.academic_years_id.id),
                ])
                assignments = assignments.filtered(
                    lambda row: not enrollment.subject_ids or row.subject_id in enrollment.subject_ids)
                user_ids.update(assignments.mapped("faculty_id.partner_id.user_ids").ids)
                user_ids.update(enrollment.batch_id.supervisor_id.partner_id.user_ids.ids)
            student.ethionyx_teacher_portal_user_ids = [(6, 0, sorted(user_ids))]

    @api.depends("parent_ids", "parent_ids.active", "parent_ids.name", "parent_ids.relationship_id",
                 "parent_ids.mobile", "parent_ids.email")
    def _compute_teacher_guardian_contacts(self):
        for student in self:
            # Parent/guardian records are shown only when explicitly linked to
            # this student. Compute under sudo but expose only contact details
            # useful for school communication, never the full parent record.
            parents = student.sudo().parent_ids.filtered(
                lambda parent: parent.active and student.id in parent.student_ids.ids
            )
            contacts = []
            for parent in parents:
                name = parent.name.display_name or parent.display_name
                relationship = parent.relationship_id.display_name
                phone = parent.mobile or parent.name.phone
                email = parent.email or parent.name.email
                parts = [name]
                if relationship:
                    parts.append(relationship)
                if phone:
                    parts.append(phone)
                if email:
                    parts.append(email)
                contacts.append(" · ".join(parts))
            student.teacher_guardian_contacts = "\n".join(contacts)

    @api.depends("course_detail_ids.state", "course_detail_ids.course_id", "course_detail_ids.batch_id",
                 "course_detail_ids.academic_years_id", "course_detail_ids.subject_ids")
    def _compute_teacher_class_summary(self):
        Assignment = self.env["ethionyx.school.teacher.assignment"].sudo()
        for student in self:
            labels = set()
            for enrollment in student.course_detail_ids.filtered(lambda row: row.state == "running"):
                assignment_domain = [
                    ("active", "=", True), ("course_id", "=", enrollment.course_id.id),
                    ("batch_id", "=", enrollment.batch_id.id),
                    ("academic_year_id", "=", enrollment.academic_years_id.id),
                ]
                if not _is_school_admin(self.env):
                    assignment_domain.append(("faculty_id.partner_id.user_ids", "in", [self.env.uid]))
                assignments = Assignment.search(assignment_domain)
                assignments = assignments.filtered(
                    lambda row: not enrollment.subject_ids or row.subject_id in enrollment.subject_ids)
                labels.update(" / ".join(filter(None, [
                    enrollment.course_id.display_name, enrollment.batch_id.display_name,
                    enrollment.academic_years_id.display_name,
                ])) for _assignment in assignments)
                if (self.env.uid in enrollment.batch_id.supervisor_id.partner_id.user_ids.ids
                        and not assignments):
                        labels.add(" / ".join(filter(None, [
                            enrollment.course_id.display_name, enrollment.batch_id.display_name,
                            enrollment.academic_years_id.display_name,
                        ])))
            student.teacher_class_summary = ", ".join(sorted(labels))

    teacher_class_summary = fields.Char(
        string="Assigned Grade / Section", compute="_compute_teacher_class_summary", readonly=True,
        groups="openeducat_core.group_op_faculty,openeducat_core.group_op_back_office_admin,openeducat_exam.group_op_exam_admin")

    @api.model
    def _search_teacher_portal_user_ids(self, operator, value):
        # Record-rule evaluation may pass Odoo's OrderedSet for an ``in``
        # operand. Normalize it before embedding it in another search domain.
        user_ids = [value] if isinstance(value, int) else list(value or [])
        if operator not in ("in", "=", "not in", "!="):
            raise NotImplementedError(_("Unsupported teacher access search operator: %s", operator))
        allowed_ids = _student_ids_for_teacher_users(self.env, user_ids)
        return [("id", "not in" if operator in ("not in", "!=") else "in", allowed_ids)]


class OpStudentCourseTeacherPortal(models.Model):
    _inherit = "op.student.course"

    ethionyx_admission_number = fields.Char(related="student_id.gr_no", readonly=True)
    ethionyx_teacher_portal_user_ids = fields.Many2many(
        "res.users", compute="_compute_teacher_portal_user_ids",
        search="_search_teacher_portal_user_ids", string="Authorized Teachers", readonly=True)

    @api.depends("course_id", "batch_id", "academic_years_id", "subject_ids", "state", "student_id.active")
    def _compute_teacher_portal_user_ids(self):
        Assignment = self.env["ethionyx.school.teacher.assignment"].sudo()
        for enrollment in self:
            users = self.env["res.users"]
            if enrollment.state == "running" and enrollment.student_id.active:
                assignments = Assignment.search([
                    ("course_id", "=", enrollment.course_id.id),
                    ("batch_id", "=", enrollment.batch_id.id),
                    ("academic_year_id", "=", enrollment.academic_years_id.id),
                ])
                assignments = assignments.filtered(
                    lambda row: not enrollment.subject_ids or row.subject_id in enrollment.subject_ids)
                users |= assignments.mapped("faculty_id.partner_id.user_ids")
                users |= enrollment.batch_id.supervisor_id.partner_id.user_ids
            enrollment.ethionyx_teacher_portal_user_ids = users

    @api.model
    def _search_teacher_portal_user_ids(self, operator, value):
        # Record-rule evaluation may pass Odoo's OrderedSet for an ``in``
        # operand. Normalize it before embedding it in another search domain.
        user_ids = [value] if isinstance(value, int) else list(value or [])
        if operator not in ("in", "=", "not in", "!="):
            raise NotImplementedError(_("Unsupported teacher access search operator: %s", operator))
        allowed_ids = _enrollment_ids_for_teacher_users(self.env, user_ids)
        return [("id", "not in" if operator in ("not in", "!=") else "in", allowed_ids)]

    def action_open_teacher_student(self):
        self.ensure_one()
        self.check_access("read")
        if self.state != "running" or not self.student_id.active:
            raise AccessError(_("Only currently enrolled students can be opened from the Teacher Portal."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Student Details"),
            "res_model": "op.student",
            "view_mode": "form",
            "views": [(self.env.ref("ethionyx_school_academic.view_teacher_portal_student_form").id, "form")],
            "res_id": self.student_id.id,
            "target": "current",
            "context": {"create": False, "edit": False, "delete": False},
        }


class EthionyxTeacherDashboard(models.TransientModel):
    _name = "ethionyx.school.teacher.dashboard"
    _description = "Teacher Dashboard"
    _rec_name = "name"

    name = fields.Char(
        string="Page Title", default=lambda self: _("Teacher Dashboard"), readonly=True
    )
    assigned_class_count = fields.Integer(compute="_compute_dashboard", string="Assigned Classes")
    unique_student_count = fields.Integer(compute="_compute_dashboard", string="Unique Students")
    assigned_subject_count = fields.Integer(compute="_compute_dashboard", string="Assigned Subjects")
    pending_mark_count = fields.Integer(compute="_compute_dashboard", string="Pending Mark Submissions")

    def _get_assignments(self):
        Assignment = self.env["ethionyx.school.teacher.assignment"]
        if _is_school_admin(self.env):
            return Assignment.search([("active", "=", True)])
        faculty_ids = self.env["op.faculty"].sudo().search([
            ("partner_id.user_ids", "in", [self.env.uid])
        ]).ids
        if not faculty_ids:
            raise AccessError(_("Your Odoo user is not linked to a teacher record."))
        return Assignment.search([("faculty_id", "in", faculty_ids), ("active", "=", True)])

    @api.depends_context("uid")
    def _compute_dashboard(self):
        for dashboard in self:
            assignments = dashboard._get_assignments()
            student_ids = set()
            for assignment in assignments:
                student_ids.update(assignment.student_enrollment_ids.mapped("student_id").ids)
            dashboard.assigned_class_count = len({
                (row.course_id.id, row.batch_id.id, row.subject_id.id, row.academic_year_id.id)
                for row in assignments
            })
            dashboard.unique_student_count = len(student_ids)
            dashboard.assigned_subject_count = len(assignments.mapped("subject_id"))

            exam_domain = [
                ("ethionyx_managed", "=", True), ("ethionyx_status", "=", "in_progress"),
                ("ethionyx_mark_review_state", "in", ["draft", "rejected"]),
            ]
            if not _is_school_admin(self.env):
                exam_domain.append(("responsible_id", "in", assignments.mapped("faculty_id").ids))
            dashboard.pending_mark_count = self.env["op.exam"].sudo().search_count(exam_domain)

    @api.model
    def action_open_dashboard(self):
        if not _is_school_admin(self.env):
            self._get_assignments()
        dashboard = self.create({})
        return {
            "type": "ir.actions.act_window",
            "name": _("Teacher Dashboard"),
            "res_model": self._name,
            "view_mode": "form",
            "views": [(self.env.ref("ethionyx_school_academic.view_teacher_portal_dashboard_form").id, "form")],
            "res_id": dashboard.id,
            "target": "current",
        }

    def action_open_my_classes(self):
        self.ensure_one()
        self._get_assignments()
        # Avoid reading ir.actions.act_window as the teacher: that model is
        # intentionally restricted to administrators in this installation.
        # The returned action still uses the normal assignment record rules.
        return {
            "type": "ir.actions.act_window",
            "name": _("My Classes"),
            "res_model": "ethionyx.school.teacher.assignment",
            "view_mode": "list,form",
            "views": [
                (self.env.ref("ethionyx_school_academic.view_teacher_portal_class_list").id, "list"),
                (self.env.ref("ethionyx_school_academic.view_teacher_portal_class_form").id, "form"),
            ],
            "target": "current",
        }
