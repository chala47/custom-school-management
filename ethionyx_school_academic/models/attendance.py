from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import html_escape


ADMIN_GROUP = "openeducat_core.group_op_back_office_admin"


def _check_section_attendance_access(env, batch):
    if env.user.has_group(ADMIN_GROUP):
        return
    if not batch or env.user.id not in batch.supervisor_id.partner_id.user_ids.ids:
        raise AccessError(_("Only the assigned section supervisor can manage this attendance."))


class OpBatchAttendance(models.Model):
    _inherit = "op.batch"

    def action_ethionyx_take_attendance(self):
        self.ensure_one()
        _check_section_attendance_access(self.env, self)
        view = self.env.ref(
            "ethionyx_school_academic.view_ethionyx_attendance_start_form"
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Take Daily Attendance"),
            "res_model": "ethionyx.school.attendance.start",
            "view_mode": "form",
            "views": [(view.id, "form")],
            "target": "new",
            "context": {"default_batch_id": self.id},
        }


class OpAttendanceSheet(models.Model):
    _inherit = "op.attendance.sheet"

    academic_year_id = fields.Many2one(
        "op.academic.year", string="Academic Year", tracking=True, index=True
    )
    ethionyx_managed = fields.Boolean(
        string="Section Attendance", default=False, copy=False, index=True
    )
    marked_by_user_id = fields.Many2one(
        "res.users", string="Created By", readonly=True, tracking=True, copy=False
    )
    marked_at = fields.Datetime(
        string="Created At", readonly=True, tracking=True, copy=False
    )
    submitted_by_user_id = fields.Many2one(
        "res.users", string="Submitted By", readonly=True, tracking=True, copy=False
    )
    submitted_at = fields.Datetime(
        string="Submitted At", readonly=True, tracking=True, copy=False
    )

    def _auto_init(self):
        result = super()._auto_init()
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
                ethionyx_attendance_sheet_section_date_uniq
            ON op_attendance_sheet (batch_id, attendance_date)
            WHERE ethionyx_managed IS TRUE
              AND batch_id IS NOT NULL
              AND attendance_date IS NOT NULL
        """)
        return result

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for incoming in vals_list:
            vals = dict(incoming)
            if not self.env.user.has_group(ADMIN_GROUP) and not vals.get("session_id"):
                # A teacher-created daily sheet must use the year-aware school
                # workflow. Session attendance remains under the native flow.
                vals["ethionyx_managed"] = True
            if vals.get("ethionyx_managed"):
                register = self.env["op.attendance.register"].sudo().browse(
                    vals.get("register_id")
                ).exists()
                _check_section_attendance_access(self.env, register.batch_id)
                vals.update({
                    "marked_by_user_id": self.env.user.id,
                    "marked_at": fields.Datetime.now(),
                    "submitted_by_user_id": False,
                    "submitted_at": False,
                })
                if not vals.get("faculty_id"):
                    faculty = self.env["op.faculty"].sudo().search(
                        [("partner_id.user_ids", "in", [self.env.uid])], limit=1
                    )
                    vals["faculty_id"] = faculty.id
            prepared.append(vals)
        return super().create(prepared)

    def copy(self, default=None):
        if self.filtered("ethionyx_managed"):
            raise UserError(_("Daily attendance sheets cannot be duplicated."))
        return super().copy(default)

    def write(self, vals):
        managed = self.filtered("ethionyx_managed")
        protected = {
            "marked_by_user_id", "marked_at", "submitted_by_user_id", "submitted_at"
        }
        if managed and protected.intersection(vals):
            raise AccessError(_("Attendance audit fields are maintained by the system."))
        for sheet in managed:
            _check_section_attendance_access(self.env, sheet.batch_id)
            if vals.get("ethionyx_managed") is False:
                raise AccessError(_("Managed attendance cannot be converted to a legacy record."))
            if vals.get("state") == "cancel":
                raise AccessError(_("Managed attendance cannot be cancelled."))
            if sheet.state == "done" and not self.env.context.get(
                "ethionyx_reopen_correction"
            ):
                raise AccessError(_(
                    "Submitted attendance is locked. An administrator must reopen it "
                    "through the correction workflow."
                ))
            target_register_id = vals.get("register_id")
            if target_register_id:
                register = self.env["op.attendance.register"].sudo().browse(
                    target_register_id
                )
                _check_section_attendance_access(self.env, register.batch_id)

        updates = dict(vals)
        if any(sheet.ethionyx_managed for sheet in self) and updates.get("state") == "done":
            for sheet in managed:
                sheet._ethionyx_validate_before_submit()
            updates.update({
                "submitted_by_user_id": self.env.user.id,
                "submitted_at": fields.Datetime.now(),
            })
        return super().write(updates)

    def unlink(self):
        for sheet in self.filtered("ethionyx_managed"):
            _check_section_attendance_access(self.env, sheet.batch_id)
            if sheet.state == "done":
                raise AccessError(_("Submitted attendance cannot be deleted."))
        return super().unlink()

    @api.constrains(
        "ethionyx_managed", "register_id", "academic_year_id", "attendance_date"
    )
    def _check_ethionyx_sheet_values(self):
        for sheet in self.filtered("ethionyx_managed"):
            if not sheet.register_id or not sheet.academic_year_id:
                raise ValidationError(_(
                    "Attendance requires a section register and academic year."
                ))
            if sheet.register_id.course_id != sheet.register_id.batch_id.course_id:
                raise ValidationError(_(
                    "The attendance register section does not belong to its grade."
                ))
            if not (
                sheet.academic_year_id.start_date
                <= sheet.attendance_date
                <= sheet.academic_year_id.end_date
            ):
                raise ValidationError(_(
                    "The attendance date must fall within the selected academic year."
                ))

    def _ethionyx_enrolled_student_ids(self):
        self.ensure_one()
        enrollments = self.env["op.student.course"].sudo().search([
            ("course_id", "=", self.course_id.id),
            ("batch_id", "=", self.batch_id.id),
            ("academic_years_id", "=", self.academic_year_id.id),
            ("state", "=", "running"),
            ("student_id.active", "=", True),
        ])
        return list(dict.fromkeys(enrollments.mapped("student_id").ids))

    def action_load_enrolled_students(self):
        for sheet in self:
            if not sheet.ethionyx_managed:
                continue
            _check_section_attendance_access(self.env, sheet.batch_id)
            if sheet.state not in ("draft", "start"):
                raise UserError(_("Only draft attendance can load students."))
            student_ids = sheet._ethionyx_enrolled_student_ids()
            if not student_ids:
                raise UserError(_(
                    "No active students are enrolled in this section for the selected year."
                ))
            existing_ids = set(sheet.attendance_line.mapped("student_id").ids)
            new_ids = [student_id for student_id in student_ids if student_id not in existing_ids]
            if new_ids:
                self.env["op.attendance.line"].create([
                    {
                        "attendance_id": sheet.id,
                        "student_id": student_id,
                        "ethionyx_managed": True,
                    }
                    for student_id in new_ids
                ])
            sheet.message_post(body=_(
                "Loaded %(loaded)s currently enrolled students; %(existing)s attendance "
                "rows were already present.",
                loaded=len(new_ids), existing=len(existing_ids),
            ))
        return True

    def action_mark_all_present(self):
        for sheet in self:
            if not sheet.ethionyx_managed:
                continue
            _check_section_attendance_access(self.env, sheet.batch_id)
            if sheet.state not in ("draft", "start"):
                raise UserError(_("Only draft attendance can be changed."))
            if not sheet.attendance_line:
                raise UserError(_("Load the enrolled students before marking attendance."))
            sheet.attendance_line.with_context(
                mail_notrack=True, ethionyx_bulk_status=True
            ).write({"attendance_status": "present"})
            sheet.message_post(body=_(
                "%(count)s students were marked Present by %(user)s at %(time)s.",
                count=len(sheet.attendance_line),
                user=self.env.user.display_name,
                time=fields.Datetime.to_string(fields.Datetime.now()),
            ))
        return True

    def _ethionyx_validate_before_submit(self):
        self.ensure_one()
        if not self.ethionyx_managed:
            return
        _check_section_attendance_access(self.env, self.batch_id)
        enrolled_ids = set(self._ethionyx_enrolled_student_ids())
        marked_ids = set(self.attendance_line.mapped("student_id").ids)
        if not enrolled_ids:
            raise ValidationError(_(
                "There are no active students enrolled in this section for this year."
            ))
        if enrolled_ids != marked_ids:
            raise ValidationError(_(
                "Load the full current roster before submitting. Attendance must include "
                "exactly the currently enrolled students."
            ))
        if any(line.attendance_status not in ("present", "absent", "late")
               for line in self.attendance_line):
            raise ValidationError(_(
                "Choose Present, Absent, or Late for every student before submitting."
            ))

    def attendance_done(self):
        to_submit = self.filtered(
            lambda sheet: not sheet.ethionyx_managed or sheet.state != "done"
        )
        managed_to_submit = to_submit.filtered("ethionyx_managed")
        for sheet in managed_to_submit:
            _check_section_attendance_access(self.env, sheet.batch_id)
            sheet._ethionyx_validate_before_submit()
        result = super(OpAttendanceSheet, to_submit).attendance_done()
        for sheet in managed_to_submit:
            sheet.message_post(body=_(
                "Attendance for %(section)s on %(date)s was submitted by %(user)s at %(time)s.",
                section=sheet.batch_id.display_name,
                date=fields.Date.to_string(sheet.attendance_date),
                user=self.env.user.display_name,
                time=fields.Datetime.to_string(sheet.submitted_at),
            ))
        return result

    def attendance_start(self):
        for sheet in self.filtered("ethionyx_managed"):
            _check_section_attendance_access(self.env, sheet.batch_id)
        return super().attendance_start()

    def attendance_cancel(self):
        if self.filtered("ethionyx_managed"):
            raise AccessError(_(
                "Attendance cannot be cancelled; correct or retain its audited record."
            ))
        return super().attendance_cancel()

    def attendance_draft(self):
        if self.filtered(lambda row: row.ethionyx_managed and row.state == "done"):
            raise AccessError(_(
                "Use the administrator correction workflow to reopen submitted attendance."
            ))
        for sheet in self.filtered("ethionyx_managed"):
            _check_section_attendance_access(self.env, sheet.batch_id)
        return super().attendance_draft()

    def action_open_correction_wizard(self):
        if not self.env.user.has_group(ADMIN_GROUP):
            raise AccessError(_("Only school administrators can correct submitted attendance."))
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Correct Submitted Attendance"),
            "res_model": "ethionyx.school.attendance.correction",
            "view_mode": "form",
            "views": [(self.env.ref(
                "ethionyx_school_academic.view_ethionyx_attendance_correction_form"
            ).id, "form")],
            "target": "new",
            "context": {"default_sheet_id": self.id},
        }

    def action_reopen_for_correction(self, reason):
        if not self.env.user.has_group(ADMIN_GROUP):
            raise AccessError(_("Only school administrators can correct submitted attendance."))
        if not reason or not reason.strip():
            raise ValidationError(_("Enter a correction reason to reopen attendance."))
        for sheet in self:
            if not sheet.ethionyx_managed or sheet.state != "done":
                raise UserError(_("Only submitted attendance can be reopened."))
            sheet.with_context(ethionyx_reopen_correction=True).write({"state": "draft"})
            sheet.message_post(body=_(
                "Attendance was reopened for correction by %(user)s. Reason: %(reason)s",
                user=self.env.user.display_name,
                reason=html_escape(reason),
            ))
        return True


class OpAttendanceLine(models.Model):
    _inherit = "op.attendance.line"

    ethionyx_managed = fields.Boolean(
        string="Section Attendance", default=False, copy=False, index=True
    )
    attendance_status = fields.Selection(
        [("present", "Present"), ("absent", "Absent"), ("late", "Late")],
        string="Attendance Status",
        compute="_compute_ethionyx_attendance_status",
        inverse="_inverse_ethionyx_attendance_status",
        store=True,
        tracking=True,
    )
    admission_number = fields.Char(
        string="Admission Number", related="student_id.gr_no", readonly=True
    )
    section_roll_number = fields.Char(
        string="Roll Number", compute="_compute_section_roll_number"
    )
    marked_by_user_id = fields.Many2one(
        "res.users", string="Last Marked By", readonly=True, tracking=True, copy=False
    )
    marked_at = fields.Datetime(
        string="Last Marked At", readonly=True, tracking=True, copy=False
    )

    def _auto_init(self):
        result = super()._auto_init()
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
                ethionyx_attendance_student_section_date_uniq
            ON op_attendance_line (student_id, batch_id, attendance_date)
            WHERE ethionyx_managed IS TRUE
              AND active IS TRUE
              AND student_id IS NOT NULL
              AND batch_id IS NOT NULL
              AND attendance_date IS NOT NULL
        """)
        return result

    @api.depends("present", "absent", "excused", "late")
    def _compute_ethionyx_attendance_status(self):
        for line in self:
            if line.present:
                line.attendance_status = "present"
            elif line.late:
                line.attendance_status = "late"
            elif line.absent or line.excused:
                line.attendance_status = "absent"
            else:
                line.attendance_status = False

    def _inverse_ethionyx_attendance_status(self):
        for line in self:
            line.present = line.attendance_status == "present"
            line.absent = line.attendance_status == "absent"
            line.late = line.attendance_status == "late"
            line.excused = False

    @api.depends(
        "student_id", "student_id.gr_no", "student_id.course_detail_ids.roll_number",
        "attendance_id.batch_id", "attendance_id.academic_year_id",
    )
    def _compute_section_roll_number(self):
        for line in self:
            enrollment = line.student_id.course_detail_ids.filtered(
                lambda row: row.batch_id == line.batch_id
                and row.academic_years_id == line.attendance_id.academic_year_id
                and row.state == "running"
            )[:1]
            line.section_roll_number = enrollment.roll_number if enrollment else False

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        pending = defaultdict(set)
        marked_at = fields.Datetime.now()
        attendance_ids = {
            vals.get("attendance_id") for vals in vals_list if vals.get("attendance_id")
        }
        sheets_by_id = {
            sheet.id: sheet
            for sheet in self.env["op.attendance.sheet"].browse(attendance_ids).exists()
        }
        checked_sheet_ids = set()
        for incoming in vals_list:
            vals = dict(incoming)
            sheet = sheets_by_id.get(vals.get("attendance_id"))
            if sheet and sheet.ethionyx_managed:
                if sheet.id not in checked_sheet_ids:
                    _check_section_attendance_access(self.env, sheet.batch_id)
                    checked_sheet_ids.add(sheet.id)
                if sheet.state in ("done", "cancel"):
                    raise AccessError(_("Attendance lines cannot be added to a submitted sheet."))
                vals["ethionyx_managed"] = True
                vals["marked_by_user_id"] = self.env.user.id
                vals["marked_at"] = marked_at
                cohort = (sheet.batch_id.id, sheet.attendance_date)
                student_id = vals.get("student_id")
                if student_id and student_id in pending[cohort]:
                    raise ValidationError(_("A student can only be marked once per section and date."))
                if student_id:
                    pending[cohort].add(student_id)
            prepared.append(vals)
        for (batch_id, attendance_date), student_ids in pending.items():
            duplicate = self.search([
                ("ethionyx_managed", "=", True),
                ("active", "=", True),
                ("student_id", "in", list(student_ids)),
                ("batch_id", "=", batch_id),
                ("attendance_date", "=", attendance_date),
            ], limit=1)
            if duplicate:
                raise ValidationError(_("A student can only be marked once per section and date."))
        lines = super().create(prepared)
        lines._check_ethionyx_roster_membership()
        return lines

    def write(self, vals):
        managed = self.filtered(lambda line: line.ethionyx_managed or line.attendance_id.ethionyx_managed)
        if managed and vals.get("ethionyx_managed") is False:
            raise AccessError(_("Managed attendance cannot be converted to a legacy record."))
        if managed and {"marked_by_user_id", "marked_at"}.intersection(vals):
            raise AccessError(_("Attendance audit fields are maintained by the system."))
        if managed and "attendance_id" in vals:
            raise AccessError(_("Attendance rows cannot be moved between sheets."))
        target_sheet = self.env["op.attendance.sheet"].browse(
            vals.get("attendance_id")
        ).exists() if vals.get("attendance_id") else self.env["op.attendance.sheet"]
        if target_sheet and target_sheet.ethionyx_managed:
            _check_section_attendance_access(self.env, target_sheet.batch_id)
            raise AccessError(_("Add students through the current enrollment roster."))
        for batch in managed.mapped("batch_id"):
            _check_section_attendance_access(self.env, batch)
        for line in managed:
            if line.state in ("done", "cancel"):
                raise AccessError(_(
                    "Submitted attendance lines are locked. Reopen the sheet through "
                    "the administrator correction workflow."
                ))
        changes_status = bool(
            {"attendance_status", "present", "absent", "excused", "late"} & set(vals)
        )
        updates = dict(vals)
        if changes_status and managed:
            updates.update({
                "ethionyx_managed": True,
                "marked_by_user_id": self.env.user.id,
                "marked_at": fields.Datetime.now(),
            })
        old_status = {line.id: line.attendance_status for line in managed} if changes_status else {}
        result = super().write(updates)
        managed._check_ethionyx_roster_membership()
        if changes_status and managed and not self.env.context.get("ethionyx_bulk_status"):
            for line in managed:
                if old_status.get(line.id) != line.attendance_status:
                    line.attendance_id.message_post(body=_(
                        "%(student)s: %(old)s changed to %(new)s by %(user)s at %(time)s.",
                        student=line.student_id.display_name,
                        old=old_status.get(line.id) or _("Not set"),
                        new=line.attendance_status or _("Not set"),
                        user=self.env.user.display_name,
                        time=fields.Datetime.to_string(fields.Datetime.now()),
                    ))
        return result

    def unlink(self):
        managed = self.filtered(lambda row: row.ethionyx_managed or row.attendance_id.ethionyx_managed)
        for batch in managed.mapped("batch_id"):
            _check_section_attendance_access(self.env, batch)
        for line in managed:
            if line.state == "done":
                raise AccessError(_("Submitted attendance lines cannot be deleted."))
        return super().unlink()

    def copy(self, default=None):
        if any(line.ethionyx_managed or line.attendance_id.ethionyx_managed for line in self):
            raise UserError(_("Daily attendance rows cannot be duplicated."))
        return super().copy(default)

    def _check_ethionyx_roster_membership(self):
        sheets = self.filtered(lambda line: line.ethionyx_managed or line.attendance_id.ethionyx_managed).mapped("attendance_id")
        for sheet in sheets:
            lines = self.filtered(lambda line: line.attendance_id == sheet)
            enrolled_ids = set(self.env["op.student.course"].sudo().search([
                ("student_id", "in", lines.mapped("student_id").ids),
                ("course_id", "=", sheet.course_id.id),
                ("batch_id", "=", sheet.batch_id.id),
                ("academic_years_id", "=", sheet.academic_year_id.id),
                ("state", "=", "running"),
                ("student_id.active", "=", True),
            ]).mapped("student_id").ids)
            for line in lines:
                if line.student_id.id not in enrolled_ids:
                    raise ValidationError(_(
                        "Attendance is limited to active students enrolled in this "
                        "section and academic year."
                    ))

    @api.constrains(
        "ethionyx_managed", "attendance_id", "student_id",
        "present", "absent", "excused", "late",
    )
    def _check_ethionyx_status(self):
        managed = self.filtered(lambda row: row.ethionyx_managed or row.attendance_id.ethionyx_managed)
        for batch in managed.mapped("batch_id"):
            _check_section_attendance_access(self.env, batch)
        for line in managed:
            flags = [line.present, line.absent, line.excused, line.late]
            if sum(bool(flag) for flag in flags) > 1:
                raise ValidationError(_("Choose only one attendance status per student."))
            if line.excused:
                raise ValidationError(_(
                    "Daily attendance uses Present, Absent, or Late."
                ))


class EthionyxAttendanceStart(models.TransientModel):
    _name = "ethionyx.school.attendance.start"
    _description = "Start Daily Section Attendance"

    batch_id = fields.Many2one("op.batch", string="Section", required=True)
    academic_year_id = fields.Many2one(
        "op.academic.year", string="Academic Year", required=True
    )
    attendance_date = fields.Date(
        string="Date", required=True,
        default=lambda self: fields.Date.context_today(self),
    )
    allowed_batch_ids = fields.Many2many(
        "op.batch", compute="_compute_allowed_batch_ids"
    )

    @api.depends_context("uid")
    def _compute_allowed_batch_ids(self):
        Batch = self.env["op.batch"]
        if self.env.user.has_group(ADMIN_GROUP):
            allowed = Batch.search([("active", "=", True)])
        else:
            allowed = Batch.search([
                ("active", "=", True),
                ("supervisor_id.partner_id.user_ids", "in", [self.env.uid]),
            ])
        for wizard in self:
            wizard.allowed_batch_ids = allowed

    @api.constrains("batch_id", "academic_year_id", "attendance_date")
    def _check_start_access_and_year(self):
        for wizard in self:
            _check_section_attendance_access(self.env, wizard.batch_id)
            if wizard.academic_year_id and wizard.attendance_date and not (
                wizard.academic_year_id.start_date
                <= wizard.attendance_date
                <= wizard.academic_year_id.end_date
            ):
                raise ValidationError(_(
                    "The attendance date must fall within the selected academic year."
                ))

    def action_open_attendance_sheet(self):
        self.ensure_one()
        batch = self.batch_id
        _check_section_attendance_access(self.env, batch)
        existing = self.env["op.attendance.sheet"].search([
            ("ethionyx_managed", "=", True),
            ("batch_id", "=", batch.id),
            ("attendance_date", "=", self.attendance_date),
        ], limit=1)
        if existing:
            if existing.academic_year_id != self.academic_year_id:
                raise ValidationError(_(
                    "Attendance for this section and date is already associated with "
                    "a different academic year."
                ))
            sheet = existing
        else:
            register_model = self.env["op.attendance.register"].sudo()
            register = register_model.with_context(active_test=False).search([
                ("course_id", "=", batch.course_id.id),
                ("batch_id", "=", batch.id),
            ], order="id", limit=1)
            if not register:
                code = self.env["ir.sequence"].sudo().next_by_code(
                    "ethionyx.attendance.register"
                )
                register = register_model.create({
                    "name": _("Daily Attendance"),
                    "code": code,
                    "course_id": batch.course_id.id,
                    "batch_id": batch.id,
                })
            sheet = self.env["op.attendance.sheet"].create({
                "register_id": register.id,
                "attendance_date": self.attendance_date,
                "academic_year_id": self.academic_year_id.id,
                "ethionyx_managed": True,
            })
        view = self.env.ref(
            "ethionyx_school_academic.view_ethionyx_attendance_sheet_form"
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Section Attendance"),
            "res_model": "op.attendance.sheet",
            "view_mode": "form",
            "views": [(view.id, "form")],
            "res_id": sheet.id,
            "target": "current",
        }


class EthionyxAttendanceCorrection(models.TransientModel):
    _name = "ethionyx.school.attendance.correction"
    _description = "Reopen Submitted Attendance for Correction"

    sheet_id = fields.Many2one("op.attendance.sheet", required=True, readonly=True)
    reason = fields.Text(string="Correction Reason", required=True)

    def action_reopen(self):
        self.ensure_one()
        if not self.env.user.has_group(ADMIN_GROUP):
            raise AccessError(_("Only school administrators can correct submitted attendance."))
        self.sheet_id.action_reopen_for_correction(self.reason.strip())
        view = self.env.ref(
            "ethionyx_school_academic.view_ethionyx_attendance_sheet_form"
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Correct Attendance"),
            "res_model": "op.attendance.sheet",
            "view_mode": "form",
            "views": [(view.id, "form")],
            "res_id": self.sheet_id.id,
            "target": "current",
        }
