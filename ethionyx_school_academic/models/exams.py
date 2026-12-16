from collections import defaultdict
from datetime import datetime, time, timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


ADMIN_GROUPS = (
    "openeducat_core.group_op_back_office_admin",
    "openeducat_exam.group_op_exam_admin",
)


def _is_exam_admin(env):
    return env.su or any(env.user.has_group(group) for group in ADMIN_GROUPS)


def _check_ethionyx_exam_access(env, exam, require_assignment=True):
    if _is_exam_admin(env) or not exam.ethionyx_managed:
        return
    assignment = env["ethionyx.school.teacher.assignment"].sudo().search_count([
        ("active", "=", True),
        ("course_id", "=", exam.course_id.id),
        ("batch_id", "=", exam.batch_id.id),
        ("subject_id", "=", exam.subject_id.id),
        ("academic_year_id", "=", exam.session_id.academic_year_id.id),
        ("faculty_id.partner_id.user_ids", "in", [env.uid]),
    ])
    if not assignment:
        raise AccessError(_("You are not assigned to this exam's subject and section."))


class EthionyxAssessmentPlan(models.Model):
    _name = "ethionyx.school.assessment.plan"
    _description = "Assessment Plan"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _rec_name = "name"
    _order = "academic_year_id desc, course_id, subject_id"

    name = fields.Char(compute="_compute_name", store=True)
    academic_year_id = fields.Many2one("op.academic.year", required=True, ondelete="restrict", tracking=True)
    academic_term_id = fields.Many2one("op.academic.term", required=True, ondelete="restrict", tracking=True)
    course_id = fields.Many2one("op.course", string="Grade", required=True, ondelete="restrict")
    subject_id = fields.Many2one("op.subject", required=True, ondelete="restrict")
    grading_scale_id = fields.Many2one("ethionyx.school.grading.scale", ondelete="restrict", tracking=True)
    allowed_subject_ids = fields.Many2many("op.subject", related="course_id.subject_ids", readonly=True)
    component_ids = fields.One2many("ethionyx.school.assessment.component", "plan_id", string="Components")
    state = fields.Selection([("draft", "Draft"), ("active", "Active")], default="draft", required=True, tracking=True)
    active = fields.Boolean(default=True)

    _unique_plan = models.Constraint(
        "unique(academic_year_id, academic_term_id, course_id, subject_id)",
        "An assessment plan already exists for this subject, grade, term, and year.",
    )

    @api.depends("academic_year_id", "academic_term_id", "course_id", "subject_id")
    def _compute_name(self):
        for row in self:
            row.name = " / ".join(filter(None, [
                row.academic_year_id.name, row.academic_term_id.name,
                row.course_id.name, row.subject_id.name,
            ]))

    @api.constrains("course_id", "subject_id")
    def _check_subject_grade(self):
        for row in self:
            if row.subject_id and row.course_id and row.subject_id not in row.course_id.subject_ids:
                raise ValidationError(_("The subject must belong to the selected grade."))

    @api.constrains("academic_year_id", "academic_term_id")
    def _check_plan_academic_term(self):
        for row in self:
            if row.academic_term_id and row.academic_term_id.academic_year_id != row.academic_year_id:
                raise ValidationError(_("The assessment term must belong to the selected academic year."))

    def action_activate(self):
        for row in self:
            if not row.component_ids:
                raise ValidationError(_("Add at least one assessment component."))
            if not row.grading_scale_id:
                raise ValidationError(_("Choose a grading scale before activating this assessment plan."))
            if abs(sum(row.component_ids.mapped("weight_percent")) - 100.0) > 0.001:
                raise ValidationError(_("Assessment component weights must total 100%%."))
            row.state = "active"

    def action_set_draft(self):
        if any(component.exam_ids for component in self.component_ids):
            raise UserError(_("Assessment plans with scheduled exams cannot be changed back to draft."))
        self.write({"state": "draft"})

    def write(self, vals):
        for plan in self:
            has_exams = any(component.exam_ids for component in plan.component_ids)
            if has_exams and set(vals) & {"academic_year_id", "academic_term_id", "course_id", "subject_id", "component_ids", "grading_scale_id", "state"}:
                raise UserError(_("Assessment plans used by an exam are locked to preserve historical calculations."))
        return super().write(vals)


class EthionyxAssessmentComponent(models.Model):
    _name = "ethionyx.school.assessment.component"
    _description = "Assessment Component"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    plan_id = fields.Many2one("ethionyx.school.assessment.plan", required=True, ondelete="cascade")
    name = fields.Char(required=True)
    component_type = fields.Selection([
        ("quiz", "Quiz"), ("assignment", "Assignment"), ("midterm", "Midterm"),
        ("final", "Final Examination"), ("project", "Project"), ("practical", "Practical Examination"),
    ], required=True)
    weight_percent = fields.Float(required=True, digits=(5, 2))
    max_marks = fields.Integer(required=True, default=100)
    exam_ids = fields.One2many("op.exam", "ethionyx_component_id")

    @api.constrains("weight_percent", "max_marks")
    def _check_component(self):
        for row in self:
            if row.weight_percent <= 0 or row.weight_percent > 100:
                raise ValidationError(_("Component weight must be greater than zero and at most 100."))
            if row.max_marks <= 0:
                raise ValidationError(_("Maximum marks must be greater than zero."))
            if row.plan_id.state == "active" and abs(sum(row.plan_id.component_ids.mapped("weight_percent")) - 100.0) > 0.001:
                raise ValidationError(_("Active assessment plan weights must total 100%%."))

    def unlink(self):
        if any(self.mapped("exam_ids")):
            raise UserError(_("Assessment components used by exams cannot be deleted."))
        return super().unlink()

    def write(self, vals):
        if any(self.mapped("exam_ids")) and set(vals) & {"plan_id", "name", "component_type", "weight_percent", "max_marks"}:
            raise UserError(_("Assessment components used by exams are locked."))
        return super().write(vals)


class EthionyxGradingScale(models.Model):
    _name = "ethionyx.school.grading.scale"
    _description = "Grading Scale"
    _inherit = ["mail.thread"]
    _order = "name"

    name = fields.Char(required=True, tracking=True)
    boundary_ids = fields.One2many("ethionyx.school.grade.boundary", "scale_id", string="Grade Boundaries")
    active = fields.Boolean(default=True)

    def _has_published_results(self):
        return bool(self.env["op.marksheet.register"].sudo().search_count([
            ("ethionyx_managed", "=", True), ("ethionyx_result_state", "=", "published"),
            ("exam_session_id.grading_scale_id", "in", self.ids),
        ]))

    def write(self, vals):
        if self._has_published_results() and set(vals) - {"message_follower_ids", "activity_ids"}:
            raise UserError(_("Grading scales used by published results are locked."))
        return super().write(vals)

    def unlink(self):
        if self._has_published_results():
            raise UserError(_("Grading scales used by published results cannot be deleted."))
        return super().unlink()

    @api.constrains("boundary_ids")
    def _check_boundaries(self):
        for scale in self:
            rows = scale.boundary_ids.sorted("minimum_percent")
            for index, row in enumerate(rows):
                if row.minimum_percent < 0 or row.maximum_percent > 100 or row.minimum_percent > row.maximum_percent:
                    raise ValidationError(_("Grade boundaries must be between 0 and 100, with minimum not above maximum."))
                if index and rows[index - 1].maximum_percent >= row.minimum_percent:
                    raise ValidationError(_("Grade boundaries cannot overlap."))


class EthionyxGradeBoundary(models.Model):
    _name = "ethionyx.school.grade.boundary"
    _description = "Grade Boundary"
    _order = "minimum_percent desc"

    scale_id = fields.Many2one("ethionyx.school.grading.scale", required=True, ondelete="cascade")
    minimum_percent = fields.Float(required=True, digits=(5, 2))
    maximum_percent = fields.Float(required=True, digits=(5, 2))
    letter_grade = fields.Char(required=True)
    is_pass = fields.Boolean(default=True)
    grade_point = fields.Float(digits=(4, 2))

    @api.constrains("scale_id", "minimum_percent", "maximum_percent")
    def _check_boundary_overlap(self):
        for row in self:
            if row.minimum_percent < 0 or row.maximum_percent > 100 or row.minimum_percent > row.maximum_percent:
                raise ValidationError(_("Grade boundaries must be between 0 and 100, with minimum not above maximum."))
            overlap = row.search_count([
                ("id", "!=", row.id), ("scale_id", "=", row.scale_id.id),
                ("minimum_percent", "<=", row.maximum_percent),
                ("maximum_percent", ">=", row.minimum_percent),
            ])
            if overlap:
                raise ValidationError(_("Grade boundaries cannot overlap."))

    def _check_published_scale(self):
        if self.env["op.marksheet.register"].sudo().search_count([
            ("ethionyx_managed", "=", True), ("ethionyx_result_state", "=", "published"),
            ("exam_session_id.grading_scale_id", "in", self.mapped("scale_id").ids),
        ]):
            raise UserError(_("Grade boundaries used by published results are locked."))

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._check_published_scale()
        return records

    def write(self, vals):
        self._check_published_scale()
        return super().write(vals)

    def unlink(self):
        self._check_published_scale()
        return super().unlink()


class OpExamSession(models.Model):
    _inherit = "op.exam.session"

    ethionyx_managed = fields.Boolean(default=lambda self: bool(self.env.context.get("ethionyx_managed")), copy=False, index=True)
    ethionyx_internal = fields.Boolean(default=False, copy=False, index=True)
    ethionyx_exam_id = fields.Many2one("op.exam", copy=False, index=True, ondelete="set null")
    academic_year_id = fields.Many2one("op.academic.year", ondelete="restrict", tracking=True)
    academic_term_id = fields.Many2one("op.academic.term", ondelete="restrict", tracking=True)
    grading_scale_id = fields.Many2one("ethionyx.school.grading.scale", ondelete="restrict")

    @api.constrains("ethionyx_managed", "course_id", "batch_id", "academic_year_id", "academic_term_id", "start_date", "end_date")
    def _check_ethionyx_session(self):
        for row in self.filtered("ethionyx_managed"):
            if not row.academic_year_id or not row.academic_term_id:
                raise ValidationError(_("Exams require an academic year and term."))
            if row.batch_id.course_id != row.course_id:
                raise ValidationError(_("The section must belong to the selected grade."))
            if row.academic_term_id.academic_year_id != row.academic_year_id:
                raise ValidationError(_("The selected academic term must belong to the selected academic year."))
            if row.start_date < row.academic_year_id.start_date or row.end_date > row.academic_year_id.end_date:
                raise ValidationError(_("Exam session dates must fall within the academic year."))
            if row.start_date < row.academic_term_id.term_start_date or row.end_date > row.academic_term_id.term_end_date:
                raise ValidationError(_("Exam session dates must fall within the academic term."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("ethionyx_managed") or vals.get("ethionyx_internal") or self.env.context.get("ethionyx_managed"):
                if not _is_exam_admin(self.env):
                    raise AccessError(_("Only school administrators can create exam sessions."))
                vals["ethionyx_managed"] = True
        return super().create(vals_list)

    def write(self, vals):
        for session in self.filtered("ethionyx_managed"):
            if "ethionyx_managed" in vals:
                raise AccessError(_("Exam session ownership is maintained by the system."))
            if not _is_exam_admin(self.env) and set(vals) - {"message_follower_ids", "activity_ids"}:
                raise AccessError(_("Only school administrators can edit exam sessions."))
            if session.exam_ids.filtered("ethionyx_managed") and set(vals) & {
                "course_id", "batch_id", "academic_year_id", "academic_term_id", "start_date", "end_date",
            }:
                if not (session.ethionyx_internal and self.env.context.get("ethionyx_internal_update")):
                    raise UserError(_("An exam session's grade, section, and academic period are locked after exams are created."))
            if "grading_scale_id" in vals and self.env["op.marksheet.register"].sudo().search_count([
                ("ethionyx_managed", "=", True), ("ethionyx_result_state", "=", "published"),
                ("exam_session_id", "=", session.id),
            ]):
                raise UserError(_("The grading scale cannot be changed after results are published."))
        return super().write(vals)


class OpExam(models.Model):
    _inherit = "op.exam"

    _unique_ethionyx_component_per_session = models.Constraint(
        "unique(session_id, ethionyx_component_id)",
        "Each configured component can appear only once in an exam session.",
    )

    ethionyx_managed = fields.Boolean(default=lambda self: bool(self.env.context.get("ethionyx_managed")), copy=False, index=True)
    ethionyx_assessment_plan_id = fields.Many2one(
        "ethionyx.school.assessment.plan", string="Assessment Plan", copy=False, index=True, ondelete="restrict")
    ethionyx_section_id = fields.Many2one(
        "op.batch", string="Section", copy=False, index=True, ondelete="restrict")
    ethionyx_grade_id = fields.Many2one(
        "op.course", related="ethionyx_assessment_plan_id.course_id", store=True, readonly=True)
    ethionyx_allowed_subject_ids = fields.Many2many(
        "op.subject", related="ethionyx_grade_id.subject_ids", readonly=True)
    ethionyx_component_id = fields.Many2one("ethionyx.school.assessment.component", ondelete="restrict", string="Assessment Component")
    ethionyx_status = fields.Selection([
        ("draft", "Draft"), ("scheduled", "Scheduled"), ("in_progress", "In Progress"),
        ("completed", "Completed"), ("approved", "Approved"), ("published", "Published"),
    ], default="draft", copy=False, tracking=True)
    ethionyx_mark_review_state = fields.Selection([
        ("draft", "Draft"), ("submitted", "Submitted"),
        ("approved", "Approved"), ("rejected", "Rejected"),
    ], default="draft", copy=False, tracking=True)
    ethionyx_mark_rejection_reason = fields.Text(readonly=True, copy=False, tracking=True)
    ethionyx_marks_reviewed_by = fields.Many2one("res.users", readonly=True, copy=False)
    ethionyx_marks_reviewed_at = fields.Datetime(readonly=True, copy=False)
    ethionyx_marks_submitted_by = fields.Many2one("res.users", readonly=True, copy=False)
    ethionyx_marks_submitted_at = fields.Datetime(readonly=True, copy=False)
    ethionyx_marks_saved_by = fields.Many2one("res.users", readonly=True, copy=False)
    ethionyx_marks_saved_at = fields.Datetime(readonly=True, copy=False)
    ethionyx_academic_year_id = fields.Many2one(related="ethionyx_assessment_plan_id.academic_year_id", store=True, readonly=True)
    ethionyx_academic_term_id = fields.Many2one(related="ethionyx_assessment_plan_id.academic_term_id", store=True, readonly=True)
    ethionyx_completion = fields.Float(compute="_compute_ethionyx_completion")
    ethionyx_exam_date = fields.Date(
        string="Exam Date", compute="_compute_ethionyx_exam_date", inverse="_inverse_ethionyx_exam_date",
        store=True, readonly=False, tracking=True)

    @api.depends("start_time")
    def _compute_ethionyx_exam_date(self):
        for exam in self:
            exam.ethionyx_exam_date = fields.Date.to_date(exam.start_time) if exam.start_time else False

    def _inverse_ethionyx_exam_date(self):
        for exam in self.filtered("ethionyx_exam_date"):
            exam.start_time, exam.end_time = self._native_exam_times(exam.ethionyx_exam_date)

    @staticmethod
    def _native_exam_times(exam_date):
        # Native OpenEduCat requires a start/end datetime; the school workflow
        # schedules by date only, so keep a short hidden interval on that day.
        start = datetime.combine(fields.Date.to_date(exam_date), time(12, 0))
        return fields.Datetime.to_string(start), fields.Datetime.to_string(start + timedelta(minutes=1))

    @api.onchange("ethionyx_assessment_plan_id")
    def _onchange_ethionyx_assessment_plan(self):
        for exam in self:
            plan = exam.ethionyx_assessment_plan_id
            exam.subject_id = plan.subject_id if plan else False
            exam.ethionyx_component_id = False
            if exam.ethionyx_section_id and plan and exam.ethionyx_section_id.course_id != plan.course_id:
                exam.ethionyx_section_id = False
            exam.total_marks = False

    @api.onchange("ethionyx_section_id")
    def _onchange_ethionyx_section(self):
        for exam in self:
            if exam.ethionyx_section_id and exam.ethionyx_assessment_plan_id and exam.ethionyx_section_id.course_id != exam.ethionyx_assessment_plan_id.course_id:
                exam.ethionyx_section_id = False
                return {"warning": {"title": _("Section does not match"), "message": _("Choose a section belonging to the grade in the assessment plan.")}}

    @api.onchange("ethionyx_component_id")
    def _onchange_ethionyx_component(self):
        for exam in self:
            component = exam.ethionyx_component_id
            if component:
                exam.ethionyx_assessment_plan_id = component.plan_id
                exam.subject_id = component.plan_id.subject_id
                exam.total_marks = component.max_marks
                if not exam.min_marks or exam.min_marks > component.max_marks:
                    exam.min_marks = 1

    @api.model
    def _ethionyx_default_exam_type(self):
        ExamType = self.env["op.exam.type"].sudo()
        exam_type = ExamType.search([("code", "=", "AUTO")], limit=1)
        return exam_type or ExamType.create({"name": _("School Assessment"), "code": "AUTO"})

    @api.model
    def _ethionyx_create_internal_session(self, plan, section, exam_name, exam_code):
        session_code = self.env["ir.sequence"].sudo().next_by_code("ethionyx.internal.exam.session")
        if not session_code:
            raise UserError(_("The internal exam session sequence is missing. Upgrade the academic management module."))
        grading_scale = plan.grading_scale_id
        if not grading_scale:
            grading_scale = plan.component_ids.mapped("exam_ids.session_id.grading_scale_id")[:1]
        if not grading_scale:
            grading_scale = self.env["ethionyx.school.grading.scale"].search([("active", "=", True)], limit=1)
        if not grading_scale:
            raise UserError(_("Configure a grading scale before creating exams for this assessment plan."))
        if not plan.grading_scale_id and not plan.component_ids.mapped("exam_ids"):
            plan.write({"grading_scale_id": grading_scale.id})
        exam_type = self._ethionyx_default_exam_type()
        return self.env["op.exam.session"].sudo().create({
            "name": _("%(exam)s - %(section)s") % {"exam": exam_name, "section": section.display_name},
            "course_id": plan.course_id.id,
            "batch_id": section.id,
            "exam_code": session_code,
            "start_date": plan.academic_term_id.term_start_date,
            "end_date": plan.academic_term_id.term_end_date,
            "exam_type": exam_type.id,
            "evaluation_type": "normal",
            "state": "schedule",
            "ethionyx_managed": True,
            "ethionyx_internal": True,
            "academic_year_id": plan.academic_year_id.id,
            "academic_term_id": plan.academic_term_id.id,
            "grading_scale_id": grading_scale.id,
        })

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            is_managed = bool(
                vals.get("ethionyx_managed") or vals.get("ethionyx_assessment_plan_id")
                or vals.get("ethionyx_component_id") or self.env.context.get("ethionyx_managed")
            )
            session = self.env["op.exam.session"].browse(vals.get("session_id"))
            if (not _is_exam_admin(self.env) and not is_managed and not session.ethionyx_managed
                    and not self.env.user.has_group("openeducat_exam.group_op_exam_user")):
                raise AccessError(_("Teachers may create only managed exams for their assigned classes."))
            if is_managed or session.ethionyx_managed:
                component = self.env["ethionyx.school.assessment.component"].browse(vals.get("ethionyx_component_id")).exists()
                plan_id = vals.get("ethionyx_assessment_plan_id") or (component.plan_id.id if component else False)
                plan = self.env["ethionyx.school.assessment.plan"].browse(plan_id).exists()
                section_id = vals.get("ethionyx_section_id") or (session.batch_id.id if session else False)
                section = self.env["op.batch"].browse(section_id).exists()
                if not plan or not section or not component:
                    raise ValidationError(_("Select an active assessment plan, section, and component to create an exam."))
                if plan.state != "active" or not plan.active:
                    raise ValidationError(_("Choose an active assessment plan."))
                if component.plan_id != plan:
                    raise ValidationError(_("The assessment component must belong to the selected assessment plan."))
                if section.course_id != plan.course_id:
                    raise ValidationError(_("The selected section must belong to the grade in the assessment plan."))
                assignments = self.env["ethionyx.school.teacher.assignment"].sudo().search([
                    ("active", "=", True), ("course_id", "=", plan.course_id.id),
                    ("batch_id", "=", section.id), ("subject_id", "=", plan.subject_id.id),
                    ("academic_year_id", "=", plan.academic_year_id.id),
                ])
                if not _is_exam_admin(self.env):
                    # Teachers may create only Ethionyx exams covered by their
                    # own active assignment. Native exam creation remains
                    # governed by OpenEduCat's existing exam-user permission.
                    if not is_managed and not session.ethionyx_managed:
                        if not self.env.user.has_group("openeducat_exam.group_op_exam_user"):
                            raise AccessError(_("Teachers may only create managed exams for assigned classes."))
                    faculty_ids = assignments.filtered(
                        lambda row: self.env.uid in row.faculty_id.partner_id.user_ids.ids
                    ).mapped("faculty_id").ids
                    if not faculty_ids:
                        raise AccessError(_("You can create exams only for subjects and sections assigned to you."))
                exam_date = fields.Date.to_date(vals.get("ethionyx_exam_date") or vals.get("start_time"))
                if not exam_date:
                    raise ValidationError(_("Enter an exam date."))
                if not (plan.academic_term_id.term_start_date <= exam_date <= plan.academic_term_id.term_end_date):
                    raise ValidationError(_("The exam date must fall within the assessment term."))
                vals["ethionyx_managed"] = True
                vals["ethionyx_status"] = "draft"
                vals["ethionyx_mark_review_state"] = "draft"
                vals.update({
                    "ethionyx_assessment_plan_id": plan.id,
                    "ethionyx_section_id": section.id,
                    "ethionyx_component_id": component.id,
                    "subject_id": plan.subject_id.id,
                    "total_marks": component.max_marks,
                    "min_marks": 1,
                })
                start_time, end_time = self._native_exam_times(exam_date)
                vals.update({"start_time": start_time, "end_time": end_time})
                if not session or not session.ethionyx_internal:
                    session = self._ethionyx_create_internal_session(plan, section, vals.get("name") or vals.get("exam_code"), vals.get("exam_code"))
                    vals["session_id"] = session.id
                else:
                    vals["session_id"] = session.id
                if assignments:
                    responsible_ids = assignments.mapped("faculty_id").ids
                    if not _is_exam_admin(self.env):
                        responsible_ids = faculty_ids
                    vals["responsible_id"] = [(6, 0, responsible_ids)]
        records = super().create(vals_list)
        for exam in records.filtered(lambda row: row.ethionyx_managed and row.session_id.ethionyx_internal):
            exam.session_id.sudo().write({"ethionyx_exam_id": exam.id})
        return records

    @api.constrains(
        "ethionyx_managed", "session_id", "subject_id", "ethionyx_assessment_plan_id",
        "ethionyx_section_id", "ethionyx_component_id", "total_marks", "start_time", "ethionyx_exam_date")
    def _check_ethionyx_exam(self):
        for exam in self.filtered(lambda row: row.ethionyx_managed or row.session_id.ethionyx_managed):
            if not exam.ethionyx_managed:
                raise ValidationError(_("Every exam in a managed session must use an assessment component."))
            session, component = exam.session_id, exam.ethionyx_component_id
            if not session:
                raise ValidationError(_("Select an exam session."))
            if not session.ethionyx_managed:
                raise ValidationError(_("The selected session is not configured for managed exams."))
            if not session.academic_year_id or not session.academic_term_id:
                raise ValidationError(_("The exam session needs an academic year and term."))
            if not component:
                raise ValidationError(_(
                    "Select an assessment component from an active assessment plan. "
                    "The session's native Exam Type (for example, Final exam) is a separate setting."
                ))
            plan = exam.ethionyx_assessment_plan_id or component.plan_id
            if plan.state != "active":
                raise ValidationError(_("The exam component must belong to an active assessment plan."))
            if (plan.course_id != session.course_id or plan.academic_year_id != session.academic_year_id
                    or plan.academic_term_id != session.academic_term_id or plan.subject_id != exam.subject_id):
                raise ValidationError(_("The exam component must match the session's grade, subject, year, and term."))
            if plan != component.plan_id:
                raise ValidationError(_("The assessment component must belong to the selected assessment plan."))
            if exam.ethionyx_section_id and exam.ethionyx_section_id != session.batch_id:
                raise ValidationError(_("The section must match the section selected on the exam."))
            if session.batch_id.course_id != plan.course_id:
                raise ValidationError(_("The selected section must belong to the plan's grade."))
            if exam.subject_id not in exam.course_id.subject_ids:
                raise ValidationError(_("The exam subject must belong to the selected grade."))
            if exam.total_marks != component.max_marks:
                raise ValidationError(_("Maximum marks must match the configured assessment component."))
            if not (session.start_date <= fields.Date.to_date(exam.start_time) <= session.end_date):
                raise ValidationError(_("The exam date must fall within its exam session."))

    @api.constrains("subject_id", "start_time", "end_time")
    def _check_overlapping_times(self):
        # Managed exams are scheduled by date only and receive an internal
        # compatibility time interval. Keep OpenEduCat's time-overlap rule for
        # native exams while avoiding artificial conflicts between managed ones.
        native_exams = self.filtered(lambda exam: not exam.ethionyx_managed)
        if native_exams:
            return super(OpExam, native_exams)._check_overlapping_times()

    def init(self):
        # Backfill the new selectors from existing managed exams so historical
        # OpenEduCat exam/session links remain usable after the UI migration.
        self.env.cr.execute("""
            UPDATE op_exam AS exam
               SET ethionyx_assessment_plan_id = component.plan_id,
                   ethionyx_section_id = COALESCE(exam.ethionyx_section_id, exam.batch_id)
              FROM ethionyx_school_assessment_component AS component
             WHERE exam.ethionyx_managed IS TRUE
               AND exam.ethionyx_component_id = component.id
               AND (exam.ethionyx_assessment_plan_id IS NULL OR exam.ethionyx_section_id IS NULL)
        """)

    def _compute_ethionyx_completion(self):
        for exam in self:
            enrolled = self.env["op.student.course"].sudo().search_count([
                ("course_id", "=", exam.course_id.id), ("batch_id", "=", exam.batch_id.id),
                ("academic_years_id", "=", exam.session_id.academic_year_id.id), ("state", "=", "running"),
                ("student_id.active", "=", True),
            ]) if exam.ethionyx_managed else 0
            marked = exam.attendees_line.filtered(lambda row: row.marks is not False and row.marks is not None)
            exam.ethionyx_completion = (100.0 * len(marked) / enrolled) if enrolled else 0.0

    def action_ethionyx_open_marks(self):
        self.ensure_one()
        _check_ethionyx_exam_access(self.env, self)
        if not self.ethionyx_managed:
            raise UserError(_("This is not a managed exam."))
        if self.ethionyx_status != "in_progress":
            raise UserError(_("Use Enter Marks to start this exam and load its enrolled students."))
        enrollments = self.env["op.student.course"].sudo().search([
            ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
            ("academic_years_id", "=", self.session_id.academic_year_id.id), ("state", "=", "running"),
            ("student_id.active", "=", True),
        ])
        if not enrollments:
            raise UserError(_("No students are actively enrolled in this section and year."))
        attendees = self.env["op.exam.attendees"]
        existing_ids = set(attendees.search([("exam_id", "=", self.id)]).mapped("student_id").ids)
        # Use sudo only after the exam assignment check above.  This is the
        # controlled roster-loading path; teachers cannot forge a context flag
        # to bypass the manual attendee creation guard.
        attendees.sudo().create([
            {"exam_id": self.id, "student_id": row.student_id.id, "status": "present"}
            for row in enrollments if row.student_id.id not in existing_ids
        ])
        return {"type": "ir.actions.act_window", "name": _("Marks for %s") % self.display_name,
                "res_model": "op.exam.attendees", "view_mode": "list",
                "views": [(self.env.ref("ethionyx_school_academic.view_ethionyx_exam_attendees_entry_list").id, "list")],
                "domain": [("exam_id", "=", self.id)],
                "context": {"default_exam_id": self.id, "ethionyx_exam_id": self.id}}

    def action_ethionyx_start_marks(self):
        self.ensure_one()
        _check_ethionyx_exam_access(self.env, self)
        if not self.ethionyx_managed:
            raise UserError(_("This is not a managed examination."))
        if self.ethionyx_mark_review_state in ("submitted", "approved"):
            raise UserError(_("These marks are already submitted or approved."))
        # Move through the native states directly, without opening room distribution.
        if self.state == "draft":
            super(OpExam, self).write({"state": "schedule", "ethionyx_status": "scheduled"})
        if self.state == "schedule":
            super(OpExam, self).write({"state": "held", "ethionyx_status": "in_progress"})
        if self.state != "held":
            raise UserError(_("Marks entry is unavailable for this examination status."))
        return self.action_ethionyx_open_marks()

    def action_ethionyx_submit_marks(self):
        self.ensure_one()
        _check_ethionyx_exam_access(self.env, self)
        if self.ethionyx_status != "in_progress":
            raise UserError(_("Only exams in progress can accept a marks submission."))
        enrollments = self.env["op.student.course"].sudo().search([
            ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
            ("academic_years_id", "=", self.session_id.academic_year_id.id), ("state", "=", "running"),
            ("student_id.active", "=", True),
        ])
        by_student = {line.student_id.id: line for line in self.attendees_line}
        if set(by_student) != set(enrollments.mapped("student_id").ids):
            raise ValidationError(_("Load the complete currently enrolled roster before submitting marks."))
        absent_without_marks = [line for line in by_student.values() if line.status == "absent" and (line.marks is False or line.marks is None)]
        if absent_without_marks:
            self.env["op.exam.attendees"].browse([line.id for line in absent_without_marks]).write({"marks": 0})
        if any(line.marks is False or line.marks is None for line in by_student.values()):
            raise ValidationError(_("Enter a mark or zero for every enrolled student."))
        if any(line.status not in ("present", "absent") for line in by_student.values()):
            raise ValidationError(_("Set an attendance status for every mark."))
        if self.ethionyx_mark_review_state not in ("draft", "rejected"):
            raise UserError(_("Only draft or rejected marks can be submitted."))
        super(OpExam, self).write({
            "ethionyx_status": "completed", "state": "result_updated",
            "ethionyx_mark_review_state": "submitted",
            "ethionyx_mark_rejection_reason": False,
            "ethionyx_marks_submitted_by": self.env.uid,
            "ethionyx_marks_submitted_at": fields.Datetime.now(),
        })
        self.message_post(body=_("Marks submitted by %s.") % self.env.user.display_name)
        return True

    def action_ethionyx_approve_marks(self):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only authorized reviewers can approve examination marks."))
        for exam in self:
            if not exam.ethionyx_managed or exam.ethionyx_mark_review_state != "submitted":
                raise UserError(_("Only submitted examination marks can be approved."))
            super(OpExam, exam).write({
                "ethionyx_mark_review_state": "approved",
                "ethionyx_marks_reviewed_by": self.env.uid,
                "ethionyx_marks_reviewed_at": fields.Datetime.now(),
                "ethionyx_status": "approved",
            })
            exam.message_post(body=_("Examination marks approved by %s.") % self.env.user.display_name)
        return True

    def action_ethionyx_reject_marks(self, reason):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only authorized reviewers can reject examination marks."))
        if not reason or not reason.strip():
            raise ValidationError(_("Enter a reason for rejecting these marks."))
        for exam in self:
            if not exam.ethionyx_managed or exam.ethionyx_mark_review_state != "submitted":
                raise UserError(_("Only submitted examination marks can be rejected."))
            super(OpExam, exam).write({
                "ethionyx_mark_review_state": "rejected",
                "ethionyx_mark_rejection_reason": reason.strip(),
                "ethionyx_marks_reviewed_by": self.env.uid,
                "ethionyx_marks_reviewed_at": fields.Datetime.now(),
                "ethionyx_status": "in_progress",
                "state": "held",
            })
            exam.message_post(body=_("Examination marks rejected by %(user)s. Reason: %(reason)s",
                                     user=self.env.user.display_name, reason=reason.strip()))
        return True

    def act_schedule(self):
        result = super().act_schedule()
        super(OpExam, self.filtered("ethionyx_managed")).write({"ethionyx_status": "scheduled"})
        return result

    def act_held(self):
        result = super().act_held()
        super(OpExam, self.filtered("ethionyx_managed")).write({"ethionyx_status": "in_progress"})
        return result

    def act_done(self):
        result = super().act_done()
        super(OpExam, self.filtered(lambda row: row.ethionyx_managed and row.ethionyx_status not in ("completed", "approved", "published"))).write({"ethionyx_status": "completed"})
        return result

    def act_cancel(self):
        if self.filtered("ethionyx_managed"):
            raise UserError(_("These exams cannot be cancelled through the native action because it deletes attendee marks."))
        return super().act_cancel()

    def write(self, vals):
        managed = self.filtered("ethionyx_managed")
        teacher_editable_fields = {
            "name", "exam_code", "ethionyx_exam_date", "start_time", "end_time",
            "message_follower_ids", "activity_ids",
        }
        for exam in managed:
            if "ethionyx_managed" in vals:
                raise AccessError(_("Exam ownership is maintained by the system."))
            if {"ethionyx_status", "ethionyx_mark_review_state", "ethionyx_mark_rejection_reason",
                    "ethionyx_marks_reviewed_by", "ethionyx_marks_reviewed_at"} & set(vals):
                raise AccessError(_("Use the exam workflow actions to change exam status."))
            if not _is_exam_admin(self.env):
                _check_ethionyx_exam_access(self.env, exam)
                changed_fields = set(vals) - {"message_follower_ids", "activity_ids"}
                if exam.ethionyx_status != "draft":
                    raise AccessError(_("Teachers can edit only draft exams assigned to them."))
                if changed_fields - teacher_editable_fields:
                    raise AccessError(_(
                        "Teachers may edit the name, code, and schedule of their draft exams. "
                        "Assessment setup and approval fields are administrator-managed."
                    ))
            if {"ethionyx_marks_submitted_by", "ethionyx_marks_submitted_at"} & set(vals):
                raise AccessError(_("Exam submission audit fields are maintained by the system."))
            if {"ethionyx_marks_saved_by", "ethionyx_marks_saved_at"} & set(vals):
                raise AccessError(_("Exam draft audit fields are maintained by the system."))
            if exam.ethionyx_status in ("approved", "published") and set(vals) - {"message_follower_ids", "activity_ids"}:
                raise AccessError(_("Approved and published exams are locked."))
        return super().write(vals)


class OpExamAttendees(models.Model):
    _inherit = "op.exam.attendees"

    ethionyx_admission_number = fields.Char(related="student_id.gr_no", readonly=True)
    ethionyx_roll_number = fields.Char(compute="_compute_ethionyx_roll_number")
    ethionyx_grade_id = fields.Many2one(related="exam_id.course_id", readonly=True)
    ethionyx_section_id = fields.Many2one(related="exam_id.batch_id", readonly=True)
    ethionyx_subject_id = fields.Many2one(related="exam_id.subject_id", readonly=True)
    ethionyx_academic_year_id = fields.Many2one(related="exam_id.session_id.academic_year_id", readonly=True)
    ethionyx_exam_date = fields.Date(related="exam_id.ethionyx_exam_date", readonly=True)
    ethionyx_max_marks = fields.Integer(related="exam_id.total_marks", readonly=True)

    def _compute_ethionyx_roll_number(self):
        grouped_rows = defaultdict(list)
        for row in self:
            session = row.exam_id.session_id
            key = (session.course_id.id, session.batch_id.id, session.academic_year_id.id)
            grouped_rows[key].append(row)
        for (course_id, batch_id, year_id), rows in grouped_rows.items():
            roll_by_student = {}
            student_ids = {row.student_id.id for row in rows}
            if course_id and batch_id and year_id and student_ids:
                enrollments = self.env["op.student.course"].sudo().search([
                    ("student_id", "in", list(student_ids)), ("course_id", "=", course_id),
                    ("batch_id", "=", batch_id), ("academic_years_id", "=", year_id),
                    ("state", "=", "running"),
                ])
                roll_by_student = {enrollment.student_id.id: enrollment.roll_number for enrollment in enrollments}
            for row in rows:
                row.ethionyx_roll_number = roll_by_student.get(row.student_id.id, False)

    def action_save_exam_marks_draft(self):
        exam_ids = self.mapped("exam_id").ids
        exam_id = self.env.context.get("ethionyx_exam_id") or (exam_ids[0] if len(exam_ids) == 1 else False)
        exam = self.env["op.exam"].browse(exam_id).exists()
        if not exam or (exam_ids and exam_ids != [exam.id]):
            raise ValidationError(_("Save marks for one examination at a time."))
        _check_ethionyx_exam_access(self.env, exam)
        if exam.ethionyx_mark_review_state not in ("draft", "rejected") or exam.ethionyx_status != "in_progress":
            raise UserError(_("Only draft marks can be saved."))
        if any(line.marks is not False and line.marks is not None and (line.marks < 0 or line.marks > exam.total_marks) for line in exam.attendees_line):
            raise ValidationError(_("Marks must be between zero and the maximum marks."))
        super(OpExam, exam).write({
            "ethionyx_marks_saved_by": self.env.uid,
            "ethionyx_marks_saved_at": fields.Datetime.now(),
        })
        exam.message_post(body=_("Marks draft saved by %s.") % self.env.user.display_name)
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {"title": _("Draft Saved"), "message": _("The marks draft has been saved."), "type": "success", "sticky": False},
        }

    @api.model_create_multi
    def create(self, vals_list):
        exams = self.env["op.exam"].browse({vals.get("exam_id") for vals in vals_list if vals.get("exam_id")}).exists()
        exams_by_id = {exam.id: exam for exam in exams}
        students_by_exam = defaultdict(set)
        for vals in vals_list:
            exam = exams_by_id.get(vals.get("exam_id"))
            if exam and exam.ethionyx_managed:
                _check_ethionyx_exam_access(self.env, exam)
                if not _is_exam_admin(self.env):
                    raise AccessError(_("Teachers must load the enrolled class roster; they cannot add exam attendees manually."))
                if exam.ethionyx_status in ("completed", "approved", "published"):
                    raise AccessError(_("Students cannot be added after marks are submitted."))
                students_by_exam[exam.id].add(vals.get("student_id"))
        for exam_id, student_ids in students_by_exam.items():
            exam = exams_by_id[exam_id]
            enrolled_ids = set(self.env["op.student.course"].sudo().search([
                ("student_id", "in", list(student_ids)), ("course_id", "=", exam.course_id.id),
                ("batch_id", "=", exam.batch_id.id),
                ("academic_years_id", "=", exam.session_id.academic_year_id.id),
                ("state", "=", "running"), ("student_id.active", "=", True),
            ]).mapped("student_id").ids)
            if None in student_ids or enrolled_ids != student_ids:
                raise ValidationError(_("Only currently enrolled students may be added to an exam."))
        return super().create(vals_list)

    def write(self, vals):
        managed = self.filtered(lambda row: row.exam_id.ethionyx_managed)
        for row in managed:
            _check_ethionyx_exam_access(self.env, row.exam_id)
            if set(vals) - {"marks", "note"}:
                raise AccessError(_("Teachers may only edit marks and notes in the marks-entry table."))
            if row.exam_id.ethionyx_status in ("completed", "approved", "published"):
                raise AccessError(_("Submitted exam marks are locked."))
            if vals.get("student_id") and vals["student_id"] != row.student_id.id:
                raise AccessError(_("An exam mark cannot be reassigned to another student."))
            if vals.get("exam_id") and vals["exam_id"] != row.exam_id.id:
                raise AccessError(_("An exam mark cannot be moved to another exam."))
        result = super().write(vals)
        for row in managed:
            if vals.get("marks") is not None and (vals["marks"] < 0 or vals["marks"] > row.exam_id.total_marks):
                raise ValidationError(_("Marks must be between zero and the exam maximum."))
        return result

    def unlink(self):
        for row in self.filtered(lambda line: line.exam_id.ethionyx_managed):
            _check_ethionyx_exam_access(self.env, row.exam_id)
            if not _is_exam_admin(self.env):
                raise AccessError(_("Teachers cannot remove students from an examination roster."))
            if row.exam_id.ethionyx_status in ("completed", "approved", "published"):
                raise AccessError(_("Submitted exam marks cannot be deleted."))
        return super().unlink()


class OpMarksheetRegister(models.Model):
    _inherit = "op.marksheet.register"

    ethionyx_managed = fields.Boolean(default=False, copy=False, index=True)
    ethionyx_result_state = fields.Selection([
        ("draft", "Draft"), ("submitted", "Submitted"), ("reviewed", "Reviewed"),
        ("approved", "Approved"), ("published", "Published"),
    ], default="draft", copy=False, tracking=True)
    ethionyx_submitted_by = fields.Many2one("res.users", readonly=True, copy=False)
    ethionyx_submitted_at = fields.Datetime(readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            session = self.env["op.exam.session"].browse(vals.get("exam_session_id"))
            if session.ethionyx_managed:
                if not _is_exam_admin(self.env):
                    raise AccessError(_("Only administrators can generate result registers."))
                vals["ethionyx_managed"] = True
                vals["ethionyx_result_state"] = "draft"
                vals["ethionyx_submitted_by"] = False
                vals["ethionyx_submitted_at"] = False
            elif vals.get("ethionyx_managed"):
                raise ValidationError(_("A managed result register must belong to a managed exam session."))
        return super().create(vals_list)

    def _ethionyx_admin_required(self):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only school administrators may review, approve, or publish results."))

    def _ethionyx_validate_complete_results(self):
        self.ensure_one()
        session = self.exam_session_id
        student_ids = set(self.env["op.student.course"].sudo().search([
            ("course_id", "=", session.course_id.id), ("batch_id", "=", session.batch_id.id),
            ("academic_years_id", "=", session.academic_year_id.id), ("state", "=", "running"),
            ("student_id.active", "=", True),
        ]).mapped("student_id").ids)
        if not student_ids:
            raise ValidationError(_("There are no currently enrolled students in this section and year."))
        scale = session.grading_scale_id
        if not scale or not scale.boundary_ids:
            raise ValidationError(_("Configure a grading scale with boundaries before submitting results."))
        marksheets = self.marksheet_line.filtered("active")
        if set(marksheets.mapped("student_id").ids) != student_ids:
            raise ValidationError(_("Generate a marksheet for every currently enrolled student before submission."))
        exams = session.exam_ids.filtered("ethionyx_managed")
        for exam in exams:
            attendees = exam.attendees_line
            if set(attendees.mapped("student_id").ids) != student_ids:
                raise ValidationError(_("Every exam must contain the complete currently enrolled roster."))
            results = self.env["op.result.line"].search([
                ("exam_id", "=", exam.id), ("marksheet_line_id.marksheet_reg_id", "=", self.id),
            ])
            if set(results.mapped("student_id").ids) != student_ids:
                raise ValidationError(_("Every student must have a result line for every assessment component."))
            if any(result.marksheet_line_id.student_id != result.student_id for result in results):
                raise ValidationError(_("A result line is attached to the wrong student's marksheet."))
            if any(result.marks < 0 or result.marks > exam.total_marks for result in results):
                raise ValidationError(_("Result marks exceed the configured maximum."))
        for marksheet in self.marksheet_line.filtered("active"):
            if not scale.boundary_ids.filtered(lambda boundary:
                    boundary.minimum_percent <= marksheet.ethionyx_weighted_percentage <= boundary.maximum_percent):
                raise ValidationError(_("The grading scale does not define a grade for every weighted result."))

    def action_ethionyx_submit(self):
        for register in self.filtered("ethionyx_managed"):
            session = register.exam_session_id
            if not _is_exam_admin(self.env):
                for exam in session.exam_ids.filtered("ethionyx_managed"):
                    _check_ethionyx_exam_access(self.env, exam)
            if register.ethionyx_result_state != "draft":
                raise UserError(_("Only draft results can be submitted."))
            register._ethionyx_validate_complete_results()
            plans = self.env["ethionyx.school.assessment.plan"].search([
                ("academic_year_id", "=", session.academic_year_id.id),
                ("academic_term_id", "=", session.academic_term_id.id),
                ("course_id", "=", session.course_id.id), ("state", "=", "active"),
            ])
            configured = {(plan.id, component.id) for plan in plans for component in plan.component_ids}
            scheduled = {(exam.ethionyx_component_id.plan_id.id, exam.ethionyx_component_id.id)
                         for exam in session.exam_ids.filtered(lambda row: row.ethionyx_managed and row.ethionyx_component_id)}
            if configured != scheduled:
                raise ValidationError(_("Create and complete an exam for every component in each active assessment plan before submitting results."))
            if any(exam.ethionyx_status not in ("completed", "approved", "published") for exam in session.exam_ids.filtered("ethionyx_managed")):
                raise ValidationError(_("Complete and submit marks for every exam before submitting results."))
            super(OpMarksheetRegister, register).write({"ethionyx_result_state": "submitted", "ethionyx_submitted_by": self.env.uid, "ethionyx_submitted_at": fields.Datetime.now()})
            register.message_post(body=_("Results submitted by %s.") % self.env.user.display_name)
        return True

    def action_ethionyx_review(self):
        self._ethionyx_admin_required()
        for register in self:
            if register.ethionyx_result_state != "submitted":
                raise UserError(_("Only submitted results can be reviewed."))
            super(OpMarksheetRegister, register).write({"ethionyx_result_state": "reviewed"})
            register.message_post(body=_("Results reviewed by %s.") % self.env.user.display_name)
        return True

    def action_ethionyx_approve(self):
        self._ethionyx_admin_required()
        for register in self:
            if register.ethionyx_result_state != "reviewed":
                raise UserError(_("Only reviewed results can be approved."))
            super(OpMarksheetRegister, register).write({"ethionyx_result_state": "approved"})
            register.message_post(body=_("Results approved by %s.") % self.env.user.display_name)
            for exam in register.exam_session_id.exam_ids.filtered("ethionyx_managed"):
                super(OpExam, exam).write({"ethionyx_status": "approved"})
        return True

    def action_ethionyx_publish(self):
        self._ethionyx_admin_required()
        for register in self:
            if register.ethionyx_result_state != "approved":
                raise UserError(_("Only approved results can be published."))
            super(OpMarksheetRegister, register).write({"ethionyx_result_state": "published"})
            register.message_post(body=_("Results published by %s.") % self.env.user.display_name)
            for exam in register.exam_session_id.exam_ids.filtered("ethionyx_managed"):
                super(OpExam, exam).write({"ethionyx_status": "published"})
        return True

    def action_ethionyx_open_correction(self, reason):
        self._ethionyx_admin_required()
        if not reason or not reason.strip():
            raise ValidationError(_("Enter a correction reason."))
        for register in self:
            if register.ethionyx_result_state != "published":
                raise UserError(_("Only published results require the correction workflow."))
            super(OpMarksheetRegister, register).write({"ethionyx_result_state": "submitted"})
            register.message_post(body=_("Published results reopened for correction by %(user)s. Reason: %(reason)s",
                                        user=self.env.user.display_name, reason=reason))
            for exam in register.exam_session_id.exam_ids.filtered("ethionyx_managed"):
                super(OpExam, exam).write({"ethionyx_status": "in_progress"})
        return True

    def action_open_ethionyx_correction_wizard(self):
        self.ensure_one()
        self._ethionyx_admin_required()
        return {"type": "ir.actions.act_window", "name": _("Correct Published Results"),
                "res_model": "ethionyx.school.result.correction", "view_mode": "form",
                "view_id": self.env.ref("ethionyx_school_academic.view_ethionyx_result_correction_form").id,
                "target": "new", "context": {"default_register_id": self.id}}

    def write(self, vals):
        for register in self.filtered("ethionyx_managed"):
            if not _is_exam_admin(self.env) and set(vals) - {"message_follower_ids", "activity_ids"}:
                raise AccessError(_("Teachers can submit results through the workflow, but cannot edit result registers."))
            if {"ethionyx_result_state", "ethionyx_submitted_by", "ethionyx_submitted_at"} & set(vals):
                raise AccessError(_("Use the result workflow actions to change result status."))
            if register.ethionyx_result_state == "published":
                if set(vals) - {"message_follower_ids", "activity_ids"}:
                    raise AccessError(_("Published results are locked; use the administrator correction workflow."))
        return super().write(vals)

    def unlink(self):
        for register in self.filtered("ethionyx_managed"):
            if register.ethionyx_result_state != "draft":
                raise AccessError(_("Submitted, approved, or published results cannot be deleted."))
            if not _is_exam_admin(self.env):
                raise AccessError(_("Only administrators may delete result registers."))
        return super().unlink()


class OpMarksheetLine(models.Model):
    _inherit = "op.marksheet.line"

    ethionyx_weighted_percentage = fields.Float(compute="_compute_ethionyx_grade", store=True, digits=(6, 2))
    ethionyx_letter_grade = fields.Char(compute="_compute_ethionyx_grade", store=True)
    ethionyx_pass = fields.Boolean(compute="_compute_ethionyx_grade", store=True)
    ethionyx_grade_point = fields.Float(compute="_compute_ethionyx_grade", store=True, digits=(4, 2))

    @api.depends("result_line.marks", "result_line.exam_id.total_marks", "result_line.exam_id.ethionyx_component_id.weight_percent", "marksheet_reg_id.exam_session_id.grading_scale_id")
    def _compute_ethionyx_grade(self):
        for line in self:
            groups = defaultdict(list)
            for result in line.result_line.filtered(lambda item: item.exam_id.ethionyx_managed and item.exam_id.ethionyx_component_id):
                groups[result.exam_id.subject_id.id].append(result)
            subject_scores = []
            for results in groups.values():
                weighted = sum((result.marks or 0) / result.exam_id.total_marks * result.exam_id.ethionyx_component_id.weight_percent
                               for result in results if result.exam_id.total_marks)
                subject_scores.append(weighted)
            percent = sum(subject_scores) / len(subject_scores) if subject_scores else 0.0
            line.ethionyx_weighted_percentage = percent
            scale = line.marksheet_reg_id.exam_session_id.grading_scale_id
            boundary = scale.boundary_ids.filtered(lambda row: row.minimum_percent <= percent <= row.maximum_percent)[:1]
            line.ethionyx_letter_grade = boundary.letter_grade if boundary else False
            line.ethionyx_pass = boundary.is_pass if boundary else False
            line.ethionyx_grade_point = boundary.grade_point if boundary else 0.0

    def write(self, vals):
        for line in self.filtered(lambda row: row.marksheet_reg_id.ethionyx_managed):
            if line.marksheet_reg_id.ethionyx_result_state != "draft":
                raise AccessError(_("Generated marksheet rows are locked; correct marks on their result lines."))
            if not _is_exam_admin(self.env):
                raise AccessError(_("Only administrators may edit marksheets."))
        return super().write(vals)

    def unlink(self):
        for line in self.filtered(lambda row: row.marksheet_reg_id.ethionyx_managed):
            if line.marksheet_reg_id.ethionyx_result_state != "draft":
                raise AccessError(_("Submitted student results cannot be deleted."))
            if not _is_exam_admin(self.env):
                raise AccessError(_("Only administrators may remove marksheets."))
        return super().unlink()


class OpResultLine(models.Model):
    _inherit = "op.result.line"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            exam = self.env["op.exam"].browse(vals.get("exam_id"))
            if exam.ethionyx_managed:
                if not _is_exam_admin(self.env):
                    raise AccessError(_("Only administrators can generate result lines."))
                _check_ethionyx_exam_access(self.env, exam)
                if vals.get("marks") is not None and not (0 <= vals["marks"] <= exam.total_marks):
                    raise ValidationError(_("Marks must be between zero and the exam maximum."))
        return super().create(vals_list)

    def write(self, vals):
        for line in self.filtered(lambda row: row.exam_id.ethionyx_managed):
            register = line.marksheet_line_id.marksheet_reg_id
            if register.ethionyx_result_state in ("approved", "published"):
                raise AccessError(_("Approved and published result lines are locked."))
            if not _is_exam_admin(self.env):
                raise AccessError(_("Only administrators may edit generated result lines."))
            if "marks" in vals and (vals["marks"] < 0 or vals["marks"] > line.exam_id.total_marks):
                raise ValidationError(_("Marks must be between zero and the exam maximum."))
        old_marks = {line.id: line.marks for line in self.filtered(lambda row: row.exam_id.ethionyx_managed)}
        result = super().write(vals)
        if "marks" in vals:
            for line in self.filtered(lambda row: row.exam_id.ethionyx_managed and old_marks.get(row.id) != row.marks):
                line.marksheet_line_id.marksheet_reg_id.message_post(body=_(
                    "Result correction: %(student)s / %(exam)s changed from %(old)s to %(new)s by %(user)s.",
                    student=line.student_id.display_name, exam=line.exam_id.display_name,
                    old=old_marks.get(line.id), new=line.marks, user=self.env.user.display_name,
                ))
        return result

    def unlink(self):
        for line in self.filtered(lambda row: row.exam_id.ethionyx_managed):
            register = line.marksheet_line_id.marksheet_reg_id
            if register and register.ethionyx_result_state != "draft":
                raise AccessError(_("Submitted result lines cannot be deleted."))
            if not _is_exam_admin(self.env):
                raise AccessError(_("Only administrators may remove generated result lines."))
        return super().unlink()


class EthionyxResultCorrection(models.TransientModel):
    _name = "ethionyx.school.result.correction"
    _description = "Reopen Published Results for Correction"

    register_id = fields.Many2one("op.marksheet.register", required=True, readonly=True)
    reason = fields.Text(required=True)

    def action_reopen(self):
        self.ensure_one()
        self.register_id.action_ethionyx_open_correction(self.reason)
        return {"type": "ir.actions.act_window", "name": _("Results"),
                "res_model": "op.marksheet.register", "view_mode": "form",
                "res_id": self.register_id.id, "target": "current"}


class EthionyxTeacherAssignmentExamSync(models.Model):
    _inherit = "ethionyx.school.teacher.assignment"

    @api.model
    def _sync_ethionyx_exam_responsibles(self, keys):
        for course_id, batch_id, subject_id, year_id in set(keys):
            exams = self.env["op.exam"].sudo().search([
                ("ethionyx_managed", "=", True), ("course_id", "=", course_id),
                ("batch_id", "=", batch_id), ("subject_id", "=", subject_id),
                ("ethionyx_academic_year_id", "=", year_id),
            ])
            assignments = self.sudo().search([
                ("active", "=", True), ("course_id", "=", course_id),
                ("batch_id", "=", batch_id), ("subject_id", "=", subject_id),
                ("academic_year_id", "=", year_id),
            ])
            for exam in exams:
                super(OpExam, exam).write({"responsible_id": [(6, 0, assignments.mapped("faculty_id").ids)]})

    def _assignment_keys(self):
        return [(row.course_id.id, row.batch_id.id, row.subject_id.id, row.academic_year_id.id) for row in self]

    @api.model_create_multi
    def create(self, vals_list):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only school administrators can manage teacher assignments."))
        rows = super().create(vals_list)
        rows._sync_ethionyx_exam_responsibles(rows._assignment_keys())
        return rows

    def write(self, vals):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only school administrators can manage teacher assignments."))
        keys = self._assignment_keys()
        result = super().write(vals)
        self._sync_ethionyx_exam_responsibles(keys + self._assignment_keys())
        return result

    def unlink(self):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only school administrators can manage teacher assignments."))
        keys = self._assignment_keys()
        result = super().unlink()
        self._sync_ethionyx_exam_responsibles(keys)
        return result
