from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

from .student_portal_account import (
    _create_student_portal_user,
    _require_student_account_admin,
    _validate_portal_credentials,
)


class OpBatch(models.Model):
    _inherit = "op.batch"

    supervisor_id = fields.Many2one(
        "op.faculty",
        string="Section Supervisor",
        ondelete="set null",
        help="Teacher responsible for section attendance and communication.",
    )


class OpStudentCourse(models.Model):
    _inherit = "op.student.course"

    ethionyx_managed = fields.Boolean(
        string="School Enrollment",
        default=False,
        copy=False,
        index=True,
        help="Marks enrollments created through the school enrollment workflow.",
    )
    allowed_subject_ids = fields.Many2many(
        "op.subject",
        related="course_id.subject_ids",
        string="Available Subjects",
        readonly=True,
    )

    def _auto_init(self):
        result = super()._auto_init()
        # OpenEduCat's unique(student_id, course_id, batch_id) constraint has
        # no academic-year dimension. Replace that exact constraint so repeat
        # enrollment in a later year is possible. Preserve the uniqueness
        # behavior for complete active enrollments with a year, while allowing
        # records that use Core's optional year field to remain unchanged.
        self.env.cr.execute("""
            DO $$
            DECLARE constraint_row RECORD;
            BEGIN
                FOR constraint_row IN
                    SELECT conname
                    FROM pg_constraint
                    WHERE conrelid = 'op_student_course'::regclass
                      AND contype = 'u'
                      AND regexp_replace(
                            pg_get_constraintdef(oid), '[[:space:]]+', ' ', 'g'
                          ) = 'UNIQUE (student_id, course_id, batch_id)'
                LOOP
                    EXECUTE format(
                        'ALTER TABLE op_student_course DROP CONSTRAINT %I',
                        constraint_row.conname
                    );
                END LOOP;
            END $$;
        """)
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
                ethionyx_student_course_active_year_uniq
            ON op_student_course
                (student_id, course_id, batch_id, academic_years_id)
            WHERE state = 'running'
              AND student_id IS NOT NULL
              AND batch_id IS NOT NULL
              AND academic_years_id IS NOT NULL
        """)
        return result

    @api.onchange("course_id")
    def _onchange_ethionyx_course_id(self):
        for record in self:
            if record.batch_id and record.batch_id.course_id != record.course_id:
                record.batch_id = False
            if record.course_id and record.subject_ids:
                record.subject_ids = record.subject_ids.filtered(
                    lambda subject: subject in record.course_id.subject_ids
                )

    @api.constrains(
        "ethionyx_managed", "student_id", "course_id", "batch_id",
        "academic_years_id", "subject_ids", "state",
    )
    def _check_ethionyx_enrollment(self):
        for enrollment in self:
            if not enrollment.ethionyx_managed:
                continue
            if not enrollment.student_id:
                raise ValidationError(_("A managed enrollment requires a student."))
            if not enrollment.course_id:
                raise ValidationError(_("A managed enrollment requires a grade."))
            if not enrollment.batch_id:
                raise ValidationError(_("A managed enrollment requires a section."))
            if not enrollment.academic_years_id:
                raise ValidationError(_("A managed enrollment requires an academic year."))
            if enrollment.batch_id.course_id != enrollment.course_id:
                raise ValidationError(
                    _("The selected section does not belong to the selected grade.")
                )
            invalid_subjects = enrollment.subject_ids - enrollment.course_id.subject_ids
            if invalid_subjects:
                raise ValidationError(
                    _("Enrollment subjects must belong to the selected grade.")
                )
            if enrollment.state == "running":
                duplicate = self.search_count([
                    ("id", "!=", enrollment.id),
                    ("student_id", "=", enrollment.student_id.id),
                    ("course_id", "=", enrollment.course_id.id),
                    ("batch_id", "=", enrollment.batch_id.id),
                    ("academic_years_id", "=", enrollment.academic_years_id.id),
                    ("state", "=", "running"),
                ])
                if duplicate:
                    raise ValidationError(_(
                        "This student already has an active enrollment in this "
                        "grade, section, and academic year."
                    ))


class EthionyxStudentRegistration(models.TransientModel):
    _name = "ethionyx.school.student.registration"
    _description = "Register Student and Create Initial Enrollment"
    _rec_name = "name"

    name = fields.Char(
        string="Page Title", default=lambda self: _("Register Student"), readonly=True
    )
    first_name = fields.Char(string="First Name", required=True)
    middle_name = fields.Char(string="Middle Name")
    last_name = fields.Char(string="Last Name", required=True)
    gender = fields.Selection(
        [("m", "Male"), ("f", "Female"), ("o", "Other")],
        required=True,
        default="m",
    )
    birth_date = fields.Date(string="Date of Birth")
    email = fields.Char()
    phone = fields.Char()
    gr_no = fields.Char(string="Registration Number", size=20)
    create_portal_account = fields.Boolean(
        string="Create Portal Account", default=True
    )
    login_username = fields.Char(string="Login Username")
    portal_password = fields.Char(
        string="Password", store=False, copy=False
    )
    portal_password_confirmation = fields.Char(
        string="Confirm Password", store=False, copy=False
    )
    portal_account_status = fields.Selection(
        [
            ("not_created", "Not Created"),
            ("active", "Active"),
            ("disabled", "Disabled"),
        ],
        string="Account Status",
        compute="_compute_portal_account_status",
    )
    registered_student_id = fields.Many2one(
        "op.student", readonly=True, copy=False
    )
    course_id = fields.Many2one("op.course", string="Grade", required=True)
    batch_id = fields.Many2one(
        "op.batch",
        string="Section",
        required=True,
        domain="[('course_id', '=', course_id)]",
    )
    academic_years_id = fields.Many2one(
        "op.academic.year", string="Academic Year", required=True
    )
    academic_term_id = fields.Many2one("op.academic.term", string="Academic Term")
    roll_number = fields.Char(string="Roll Number")
    allowed_subject_ids = fields.Many2many(
        "op.subject", related="course_id.subject_ids", readonly=True
    )
    subject_ids = fields.Many2many(
        "op.subject",
        string="Subjects",
        domain="[('id', 'in', allowed_subject_ids)]",
    )

    @api.depends(
        "create_portal_account",
        "registered_student_id.ethionyx_portal_account_status",
    )
    def _compute_portal_account_status(self):
        for wizard in self:
            wizard.portal_account_status = (
                wizard.registered_student_id.ethionyx_portal_account_status
                if wizard.registered_student_id else "not_created"
            )

    @api.model_create_multi
    def create(self, vals_list):
        _require_student_account_admin(self.env)
        clean_values = []
        credentials = []
        for incoming in vals_list:
            vals = dict(incoming)
            password = vals.pop("portal_password", False)
            confirmation = vals.pop("portal_password_confirmation", False)
            # Never accept a preselected student from a caller; this wizard
            # creates its own student record as one transaction.
            vals["registered_student_id"] = False
            create_account = vals.get("create_portal_account", True)
            if create_account:
                login, password = _validate_portal_credentials(
                    self.env,
                    vals.get("login_username"),
                    password,
                    confirmation,
                )
                vals["login_username"] = login
            else:
                vals["login_username"] = False
                password = False
            clean_values.append(vals)
            credentials.append((create_account, vals.get("login_username"), password))

        registrations = super().create(clean_values)
        for wizard, (create_account, login, password) in zip(registrations, credentials):
            student = self.env["op.student"].create({
                "first_name": wizard.first_name,
                "middle_name": wizard.middle_name,
                "last_name": wizard.last_name,
                "gender": wizard.gender,
                "birth_date": wizard.birth_date,
                "email": wizard.email,
                "phone": wizard.phone,
                "gr_no": wizard.gr_no,
            })
            self.env["op.student.course"].create({
                "student_id": student.id,
                "course_id": wizard.course_id.id,
                "batch_id": wizard.batch_id.id,
                "academic_years_id": wizard.academic_years_id.id,
                "academic_term_id": wizard.academic_term_id.id,
                "roll_number": wizard.roll_number,
                "subject_ids": [(6, 0, wizard.subject_ids.ids)],
                "ethionyx_managed": True,
            })
            if create_account:
                _create_student_portal_user(self.env, student, login, password)
            wizard.sudo().write({"registered_student_id": student.id})
        return registrations

    @api.onchange("course_id")
    def _onchange_course_id(self):
        if self.batch_id and self.batch_id.course_id != self.course_id:
            self.batch_id = False
        if self.course_id:
            self.subject_ids = self.subject_ids.filtered(
                lambda subject: subject in self.course_id.subject_ids
            )

    @api.constrains("course_id", "batch_id", "subject_ids")
    def _check_registration_academic_data(self):
        for wizard in self:
            if wizard.batch_id and wizard.batch_id.course_id != wizard.course_id:
                raise ValidationError(
                    _("The selected section does not belong to the selected grade.")
                )
            if wizard.course_id and wizard.subject_ids - wizard.course_id.subject_ids:
                raise ValidationError(
                    _("Enrollment subjects must belong to the selected grade.")
                )

    def action_register_student(self):
        self.ensure_one()
        _require_student_account_admin(self.env)
        if not self.registered_student_id:
            raise ValidationError(_("Submit the registration form to register this student."))
        student = self.registered_student_id
        return {
            "type": "ir.actions.act_window",
            "name": _("Student"),
            "res_model": "op.student",
            "view_mode": "form",
            "res_id": student.id,
            "target": "current",
        }


class EthionyxTeacherAssignment(models.Model):
    _name = "ethionyx.school.teacher.assignment"
    _description = "Teacher Subject Assignment"
    _rec_name = "name"
    _order = "academic_year_id, course_id, batch_id"

    name = fields.Char(
        string="Assignment",
        compute="_compute_name",
        store=True,
    )

    course_id = fields.Many2one(
        "op.course",
        string="Grade",
        required=True,
        ondelete="restrict",
    )

    batch_id = fields.Many2one(
        "op.batch",
        string="Section",
        required=True,
        ondelete="restrict",
        domain="[('course_id', '=', course_id)]",
    )

    
    allowed_subject_ids = fields.Many2many(
    "op.subject",
    related="course_id.subject_ids",
    string="Available Subjects",
    readonly=True,
    )
    
    subject_id = fields.Many2one(
    "op.subject",
    string="Subject",
    required=True,
    ondelete="restrict",
    domain="[('id', 'in', allowed_subject_ids)]",
    )

    faculty_id = fields.Many2one(
        "op.faculty",
        string="Teacher",
        required=True,
        ondelete="restrict",
    )

    academic_year_id = fields.Many2one(
        "op.academic.year",
        string="Academic Year",
        required=True,
        ondelete="restrict",
    )

    active = fields.Boolean(default=True)

    @api.depends(
        "course_id",
        "batch_id",
        "subject_id",
        "faculty_id",
        "academic_year_id",
    )
    def _compute_name(self):
        for record in self:
            parts = [
                record.course_id.name,
                record.batch_id.name,
                record.subject_id.name,
                record.faculty_id.display_name,
                record.academic_year_id.name,
            ]
            record.name = " / ".join(part for part in parts if part)

    @api.onchange("course_id")
    def _onchange_course_id(self):
        if self.batch_id and self.batch_id.course_id != self.course_id:
            self.batch_id = False

        if self.subject_id and self.subject_id not in self.course_id.subject_ids:
            self.subject_id = False

    @api.constrains("course_id", "batch_id", "subject_id")
    def _check_academic_relationships(self):
        for record in self:
            if record.batch_id.course_id != record.course_id:
                raise ValidationError(
                    _("The selected section does not belong to this grade.")
                )

            if record.subject_id not in record.course_id.subject_ids:
                raise ValidationError(
                    _("The selected subject is not assigned to this grade.")
                )

    @api.constrains(
        "course_id",
        "batch_id",
        "subject_id",
        "academic_year_id",
        "active",
    )
    def _check_duplicate_assignment(self):
        for record in self:
            if not record.active:
                continue

            domain = [
                ("course_id", "=", record.course_id.id),
                ("batch_id", "=", record.batch_id.id),
                ("subject_id", "=", record.subject_id.id),
                ("academic_year_id", "=", record.academic_year_id.id),
                ("active", "=", True),
                ("id", "!=", record.id),
            ]

            if self.search_count(domain):
                raise ValidationError(
                    _("This subject already has a teacher assigned "
                      "for this section and academic year.")
                )
