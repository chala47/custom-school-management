from collections import defaultdict
import json

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


ADMIN_GROUPS = (
    "openeducat_core.group_op_back_office_admin",
    "openeducat_exam.group_op_exam_admin",
)


def _is_exam_admin(env):
    return env.su or any(env.user.has_group(group) for group in ADMIN_GROUPS)


def _check_exam_teacher(env, exam):
    if _is_exam_admin(env):
        return
    assigned = env["ethionyx.school.teacher.assignment"].sudo().search_count([
        ("active", "=", True), ("course_id", "=", exam.course_id.id),
        ("batch_id", "=", exam.batch_id.id), ("subject_id", "=", exam.subject_id.id),
        ("academic_year_id", "=", exam.session_id.academic_year_id.id),
        ("faculty_id.partner_id.user_ids", "in", [env.uid]),
    ])
    if not assigned:
        raise AccessError(_("You are not assigned to this exam's subject and section."))


class EthionyxExamMarkRejection(models.TransientModel):
    _name = "ethionyx.school.exam.mark.rejection"
    _description = "Reject Submitted Examination Marks"

    exam_id = fields.Many2one("op.exam", required=True, readonly=True)
    reason = fields.Text(required=True)

    def action_reject(self):
        self.ensure_one()
        self.exam_id.action_ethionyx_reject_marks(self.reason)
        return {"type": "ir.actions.act_window_close"}


class OpExamReview(models.Model):
    _inherit = "op.exam"

    def action_open_ethionyx_mark_rejection(self):
        self.ensure_one()
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only authorized reviewers can reject examination marks."))
        if self.ethionyx_mark_review_state != "submitted":
            raise UserError(_("Only submitted marks can be rejected."))
        return {
            "type": "ir.actions.act_window", "name": _("Reject Submitted Marks"),
            "res_model": "ethionyx.school.exam.mark.rejection", "view_mode": "form",
            "view_id": self.env.ref("ethionyx_school_academic.view_ethionyx_exam_mark_rejection_form").id,
            "target": "new", "context": {"default_exam_id": self.id},
        }


class OpExamAttendeesEntry(models.Model):
    _inherit = "op.exam.attendees"

    def action_submit_exam_marks(self):
        exam_ids = self.mapped("exam_id").ids
        exam_id = self.env.context.get("ethionyx_exam_id") or (exam_ids[0] if len(exam_ids) == 1 else False)
        exam = self.env["op.exam"].browse(exam_id).exists()
        if not exam or (exam_ids and exam_ids != [exam.id]):
            raise ValidationError(_("Marks must be submitted for one examination at a time."))
        _check_exam_teacher(self.env, exam)
        return exam.action_ethionyx_submit_marks()


class EthionyxTermResultComponent(models.Model):
    _name = "ethionyx.school.term.result.component"
    _description = "Term Result Component"
    _order = "component_id.sequence, id"

    result_id = fields.Many2one("ethionyx.school.term.result", required=True, index=True, ondelete="cascade")
    component_id = fields.Many2one("ethionyx.school.assessment.component", required=True, ondelete="restrict")
    marks_obtained = fields.Float(digits=(8, 2), required=True, readonly=True)
    maximum_marks = fields.Float(digits=(8, 2), required=True, readonly=True)
    percentage = fields.Float(digits=(6, 2), required=True, readonly=True)
    weight_percent = fields.Float(digits=(5, 2), required=True, readonly=True)
    weighted_marks = fields.Float(digits=(6, 2), required=True, readonly=True)
    source_exam_ids = fields.Many2many(
        "op.exam", relation="ethionyx_term_component_exam_rel", readonly=True)

    _unique_component_per_result = models.Constraint(
        "unique(result_id, component_id)", "A component can appear only once in a subject result.")

    @api.model_create_multi
    def create(self, vals_list):
        if not _is_exam_admin(self.env) or not self.env.context.get("ethionyx_calculation"):
            raise AccessError(_("Assessment component results are maintained by term result generation."))
        return super().create(vals_list)

    def write(self, vals):
        if not _is_exam_admin(self.env) or not self.env.context.get("ethionyx_calculation"):
            raise AccessError(_("Assessment component results are maintained by term result generation."))
        return super().write(vals)

    def unlink(self):
        if not _is_exam_admin(self.env) or not self.env.context.get("ethionyx_calculation"):
            raise AccessError(_("Assessment component results are maintained by term result generation."))
        return super().unlink()


class EthionyxTermResult(models.Model):
    _name = "ethionyx.school.term.result"
    _description = "Generated Subject Result"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "academic_year_id desc, academic_term_id, course_id, batch_id, student_id"

    name = fields.Char(compute="_compute_name", store=True)
    student_id = fields.Many2one("op.student", required=True, index=True, ondelete="restrict")
    academic_year_id = fields.Many2one("op.academic.year", required=True, index=True, ondelete="restrict")
    academic_term_id = fields.Many2one("op.academic.term", required=True, index=True, ondelete="restrict")
    course_id = fields.Many2one("op.course", string="Grade", required=True, index=True, ondelete="restrict")
    batch_id = fields.Many2one("op.batch", string="Section", required=True, index=True, ondelete="restrict")
    subject_id = fields.Many2one("op.subject", required=True, index=True, ondelete="restrict")
    assessment_plan_id = fields.Many2one("ethionyx.school.assessment.plan", required=True, ondelete="restrict")
    source_exam_ids = fields.Many2many("op.exam", relation="ethionyx_term_result_exam_rel", string="Source Exams", readonly=True)
    component_result_ids = fields.One2many(
        "ethionyx.school.term.result.component", "result_id", string="Component Results", readonly=True)
    total_marks_obtained = fields.Float(digits=(8, 2), readonly=True)
    total_maximum_marks = fields.Float(digits=(8, 2), readonly=True)
    weighted_percentage = fields.Float(required=True, digits=(6, 2), readonly=True)
    letter_grade = fields.Char(readonly=True)
    is_pass = fields.Boolean(readonly=True)
    grade_point = fields.Float(digits=(4, 2), readonly=True)
    teacher_comment = fields.Text()
    state = fields.Selection([("generated", "Generated"), ("published", "Published")], default="generated", required=True, tracking=True)
    generated_by = fields.Many2one("res.users", required=True, default=lambda self: self.env.user, readonly=True)
    generated_at = fields.Datetime(required=True, default=fields.Datetime.now, readonly=True)
    revision = fields.Integer(default=1, required=True, readonly=True)
    revision_history = fields.Text(readonly=True, copy=False)
    refreshed_by = fields.Many2one("res.users", readonly=True, copy=False)
    refreshed_at = fields.Datetime(readonly=True, copy=False)

    _unique_subject_result = models.Constraint(
        "unique(student_id, academic_year_id, academic_term_id, course_id, batch_id, subject_id)",
        "A generated result already exists for this student and subject in the selected term.",
    )

    @api.depends("student_id", "academic_term_id", "subject_id")
    def _compute_name(self):
        for row in self:
            row.name = " / ".join(filter(None, [row.student_id.name, row.academic_term_id.name, row.subject_id.name]))

    @api.model_create_multi
    def create(self, vals_list):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may generate term results."))
        return super().create(vals_list)

    @api.constrains("course_id", "batch_id", "subject_id", "academic_term_id", "academic_year_id")
    def _check_result_scope(self):
        for row in self:
            if row.batch_id.course_id != row.course_id:
                raise ValidationError(_("The selected section must belong to the selected grade."))
            if row.subject_id not in row.course_id.subject_ids:
                raise ValidationError(_("The selected subject must belong to the selected grade."))
            if row.academic_term_id.academic_year_id != row.academic_year_id:
                raise ValidationError(_("The selected term must belong to the selected academic year."))

    def write(self, vals):
        protected = {"student_id", "academic_year_id", "academic_term_id", "course_id", "batch_id", "subject_id",
                     "assessment_plan_id", "source_exam_ids", "component_result_ids", "total_marks_obtained",
                     "total_maximum_marks", "weighted_percentage", "letter_grade", "is_pass", "grade_point",
                     "revision", "revision_history", "refreshed_by", "refreshed_at"}
        if any(row.state == "published" for row in self) and set(vals) & (protected | {"state"}):
            raise AccessError(_("Published term results are locked."))
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may maintain generated term results."))
        return super().write(vals)

    def _refresh_from_calculation(self, values):
        self.ensure_one()
        if self.state == "published":
            raise UserError(_("Published subject results cannot be refreshed."))
        history = json.loads(self.revision_history or "[]")
        history.append({
            "revision": self.revision,
            "captured_at": fields.Datetime.to_string(fields.Datetime.now()),
            "captured_by": self.env.user.display_name,
            "weighted_percentage": self.weighted_percentage,
            "letter_grade": self.letter_grade,
            "is_pass": self.is_pass,
            "total_marks_obtained": self.total_marks_obtained,
            "total_maximum_marks": self.total_maximum_marks,
            "components": [{
                "name": line.component_id.display_name,
                "marks_obtained": line.marks_obtained,
                "maximum_marks": line.maximum_marks,
                "percentage": line.percentage,
                "weight_percent": line.weight_percent,
                "weighted_marks": line.weighted_marks,
                "source_exams": line.source_exam_ids.mapped("display_name"),
            } for line in self.component_result_ids],
        })
        component_commands = values.pop("component_result_ids", [])
        self.with_context(ethionyx_calculation=True).write({
            **values,
            "component_result_ids": [(5, 0, 0), *component_commands],
            "revision": self.revision + 1,
            "revision_history": json.dumps(history, ensure_ascii=False),
            "refreshed_by": self.env.uid,
            "refreshed_at": fields.Datetime.now(),
        })

    def action_publish(self):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may publish term results."))
        self.write({"state": "published"})

    @api.model
    def action_open_generate_wizard(self):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may generate or refresh term results."))
        return self.env.ref("ethionyx_school_academic.action_ethionyx_generate_term_results").read()[0]


class EthionyxTermResultGeneration(models.TransientModel):
    _name = "ethionyx.school.term.result.generation"
    _description = "Generate Term Subject Results"

    academic_year_id = fields.Many2one("op.academic.year", required=True)
    academic_term_id = fields.Many2one("op.academic.term", required=True)
    course_id = fields.Many2one("op.course", string="Grade", required=True)
    batch_id = fields.Many2one("op.batch", string="Section", required=True)
    allowed_subject_ids = fields.Many2many("op.subject", related="course_id.subject_ids", readonly=True)
    subject_id = fields.Many2one("op.subject", help="Leave blank to generate every subject with an active assessment plan.")
    preview = fields.Text(compute="_compute_preview")

    @api.onchange("academic_year_id")
    def _onchange_year(self):
        self.academic_term_id = False
        self.batch_id = False
        self.subject_id = False

    @api.onchange("course_id")
    def _onchange_course(self):
        self.batch_id = False
        self.subject_id = False

    @api.depends("academic_year_id", "academic_term_id", "course_id", "batch_id", "subject_id")
    def _compute_preview(self):
        for wizard in self:
            issues, students, plans = wizard._scope_data() if all((wizard.academic_year_id, wizard.academic_term_id, wizard.course_id, wizard.batch_id)) else ([], self.env["op.student"], self.env["ethionyx.school.assessment.plan"])
            if not wizard.batch_id:
                wizard.preview = _("Select an academic year, term, grade, and section to preview.")
            elif issues:
                wizard.preview = "\n".join(issues)
            elif not plans:
                wizard.preview = _("No active assessment plans are configured for this scope.")
            else:
                existing_count = self.env["ethionyx.school.term.result"].search_count([
                    ("academic_year_id", "=", wizard.academic_year_id.id),
                    ("academic_term_id", "=", wizard.academic_term_id.id),
                    ("course_id", "=", wizard.course_id.id), ("batch_id", "=", wizard.batch_id.id),
                    ("subject_id", "in", plans.mapped("subject_id").ids),
                ])
                wizard.preview = _("Ready: %(students)s students, %(subjects)s subject plan(s), %(results)s existing result(s) will be refreshed with a saved revision.", students=len(students), subjects=len(plans), results=existing_count)

    def _scope_data(self):
        self.ensure_one()
        issues = []
        if self.academic_term_id.academic_year_id != self.academic_year_id:
            issues.append(_("The selected term does not belong to the selected academic year."))
        if self.batch_id.course_id != self.course_id:
            issues.append(_("The selected section does not belong to the selected grade."))
        plans = self.env["ethionyx.school.assessment.plan"].search([
            ("academic_year_id", "=", self.academic_year_id.id),
            ("academic_term_id", "=", self.academic_term_id.id),
            ("course_id", "=", self.course_id.id), ("state", "=", "active"),
            ("active", "=", True),
        ] + ([ ("subject_id", "=", self.subject_id.id) ] if self.subject_id else []))
        students = self.env["op.student.course"].sudo().search([
            ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
            ("academic_years_id", "=", self.academic_year_id.id), ("state", "=", "running"),
            ("student_id.active", "=", True),
        ]).mapped("student_id")
        if not students:
            issues.append(_("No active students are enrolled in this section and year."))
        if not plans:
            issues.append(_("No active assessment plan matches this scope."))
        published_cards = self.env["ethionyx.school.term.report.card"].search_count([
            ("academic_year_id", "=", self.academic_year_id.id),
            ("academic_term_id", "=", self.academic_term_id.id),
            ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
            ("state", "=", "published"),
        ])
        if published_cards:
            issues.append(_("Report cards are already published for this section and term. Published results are locked and cannot be refreshed."))
        for plan in plans:
            existing_results = self.env["ethionyx.school.term.result"].search([
                ("academic_year_id", "=", self.academic_year_id.id),
                ("academic_term_id", "=", self.academic_term_id.id),
                ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
                ("subject_id", "=", plan.subject_id.id),
            ])
            if existing_results.filtered(lambda result: result.state == "published"):
                issues.append(_("%(subject)s has published results and cannot be refreshed.", subject=plan.subject_id.display_name))
            if abs(sum(plan.component_ids.mapped("weight_percent")) - 100.0) > 0.001:
                issues.append(_("%(subject)s: component weights must total 100%%.", subject=plan.subject_id.display_name))
                continue
            exams = self.env["op.exam"].search([
                ("ethionyx_managed", "=", True), ("session_id.academic_year_id", "=", self.academic_year_id.id),
                ("session_id.academic_term_id", "=", self.academic_term_id.id),
                ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
                ("subject_id", "=", plan.subject_id.id),
                ("ethionyx_component_id", "in", plan.component_ids.ids),
            ])
            for component in plan.component_ids:
                matched = exams.filtered(lambda exam: exam.ethionyx_component_id == component)
                if not matched:
                    issues.append(_("%(subject)s / %(component)s: no examination has been created.", subject=plan.subject_id.display_name, component=component.name))
                    continue
                for exam in matched:
                    if exam.state not in ("result_updated", "done"):
                        issues.append(_("%(exam)s is not completed.", exam=exam.display_name))
                    if exam.ethionyx_mark_review_state != "approved":
                        issues.append(_("%(exam)s marks are not approved.", exam=exam.display_name))
                    attendee_by_student = {line.student_id.id: line for line in exam.attendees_line}
                    missing = set(students.ids) - set(attendee_by_student)
                    if missing:
                        issues.append(_("%(exam)s is missing marks for %(count)s enrolled student(s).", exam=exam.display_name, count=len(missing)))
                    empty_marks = [student_id for student_id in set(students.ids) & set(attendee_by_student)
                                   if attendee_by_student[student_id].marks is False or attendee_by_student[student_id].marks is None]
                    if empty_marks:
                        issues.append(_("%(exam)s has %(count)s enrolled student(s) without a mark.", exam=exam.display_name, count=len(empty_marks)))
            scales = exams.mapped("session_id.grading_scale_id")
            if plan.grading_scale_id:
                scales |= plan.grading_scale_id
            if not scales:
                issues.append(_("%(subject)s: configure a grading scale on its exam session.", subject=plan.subject_id.display_name))
            if len(scales) != 1:
                issues.append(_("%(subject)s: all component exams must use one grading scale.", subject=plan.subject_id.display_name))
        return issues, students, plans

    def action_generate(self):
        self.ensure_one()
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may generate term results."))
        issues, students, plans = self._scope_data()
        if issues:
            raise ValidationError("\n".join(issues))
        Result = self.env["ethionyx.school.term.result"]
        for plan in plans:
            exams = self.env["op.exam"].search([
                ("ethionyx_managed", "=", True), ("session_id.academic_year_id", "=", self.academic_year_id.id),
                ("session_id.academic_term_id", "=", self.academic_term_id.id),
                ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
                ("subject_id", "=", plan.subject_id.id),
                ("ethionyx_component_id", "in", plan.component_ids.ids),
            ])
            exams_by_component = defaultdict(list)
            for exam in exams:
                exams_by_component[exam.ethionyx_component_id.id].append(exam)
            attendee_maps = {exam.id: {line.student_id.id: line for line in exam.attendees_line} for exam in exams}
            scale = plan.grading_scale_id or exams[0].session_id.grading_scale_id
            result_by_student = {
                row.student_id.id: row for row in Result.search([
                    ("academic_year_id", "=", self.academic_year_id.id),
                    ("academic_term_id", "=", self.academic_term_id.id),
                    ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id),
                    ("subject_id", "=", plan.subject_id.id),
                    ("student_id", "in", students.ids),
                ])
            }
            to_create = []
            for student in students:
                weighted = 0.0
                component_lines = []
                total_marks_obtained = 0.0
                total_maximum_marks = 0.0
                for component in plan.component_ids:
                    component_exams = exams_by_component[component.id]
                    component_percent = sum(
                        attendee_maps[exam.id][student.id].marks / exam.total_marks
                        for exam in component_exams
                    ) / len(component_exams)
                    weighted += component_percent * component.weight_percent
                    component_marks = round(component_percent * component.max_marks, 2)
                    total_marks_obtained += component_marks
                    total_maximum_marks += component.max_marks
                    component_lines.append((0, 0, {
                        "component_id": component.id,
                        "marks_obtained": component_marks,
                        "maximum_marks": component.max_marks,
                        "percentage": round(component_percent * 100.0, 2),
                        "weight_percent": component.weight_percent,
                        "weighted_marks": round(component_percent * component.weight_percent, 2),
                        "source_exam_ids": [(6, 0, [exam.id for exam in component_exams])],
                    }))
                weighted = round(weighted, 2)
                boundary = scale.boundary_ids.filtered(lambda row: row.minimum_percent <= weighted <= row.maximum_percent)[:1]
                if not boundary:
                    raise ValidationError(_("The grading scale has no boundary for %(value).2f%% (%(student)s).", value=weighted, student=student.display_name))
                result_values = {
                    "student_id": student.id, "academic_year_id": self.academic_year_id.id,
                    "academic_term_id": self.academic_term_id.id, "course_id": self.course_id.id,
                    "batch_id": self.batch_id.id, "subject_id": plan.subject_id.id,
                    "assessment_plan_id": plan.id, "source_exam_ids": [(6, 0, exams.ids)],
                    "component_result_ids": component_lines,
                    "total_marks_obtained": round(total_marks_obtained, 2),
                    "total_maximum_marks": round(total_maximum_marks, 2),
                    "weighted_percentage": weighted, "letter_grade": boundary.letter_grade,
                    "is_pass": boundary.is_pass, "grade_point": boundary.grade_point,
                }
                existing = result_by_student.get(student.id)
                if existing:
                    existing._refresh_from_calculation(result_values)
                else:
                    to_create.append(result_values)
            if to_create:
                Result.with_context(ethionyx_calculation=True).create(to_create)
        self.env["ethionyx.school.term.report.card"]._ensure_cards(
            students, self.academic_year_id, self.academic_term_id, self.course_id, self.batch_id)
        action = self.env.ref("ethionyx_school_academic.action_ethionyx_term_results").read()[0]
        action["domain"] = [("academic_year_id", "=", self.academic_year_id.id),
                            ("academic_term_id", "=", self.academic_term_id.id),
                            ("course_id", "=", self.course_id.id), ("batch_id", "=", self.batch_id.id)]
        return action


class EthionyxTermReportCard(models.Model):
    _name = "ethionyx.school.term.report.card"
    _description = "Term Report Card"
    _inherit = ["mail.thread"]
    _order = "academic_year_id desc, academic_term_id, student_id"

    name = fields.Char(compute="_compute_name", store=True)
    student_id = fields.Many2one("op.student", required=True, index=True, ondelete="restrict")
    academic_year_id = fields.Many2one("op.academic.year", required=True, ondelete="restrict")
    academic_term_id = fields.Many2one("op.academic.term", required=True, ondelete="restrict")
    course_id = fields.Many2one("op.course", string="Grade", required=True, ondelete="restrict")
    batch_id = fields.Many2one("op.batch", string="Section", required=True, ondelete="restrict")
    result_ids = fields.Many2many("ethionyx.school.term.result", relation="ethionyx_report_card_result_rel", readonly=True)
    term_average = fields.Float(compute="_compute_average", store=True, digits=(6, 2))
    overall_is_pass = fields.Boolean(compute="_compute_overall_pass", store=True, string="Overall Pass")
    attendance_present = fields.Integer(compute="_compute_attendance", store=True)
    attendance_absent = fields.Integer(compute="_compute_attendance", store=True)
    attendance_late = fields.Integer(compute="_compute_attendance", store=True)
    teacher_comment = fields.Text()
    promotion_status = fields.Selection([("promoted", "Promoted"), ("retained", "Retained"), ("pending", "Pending")], default="pending")
    state = fields.Selection([("draft", "Draft"), ("published", "Published")], default="draft", required=True, tracking=True)

    _unique_term_card = models.Constraint("unique(student_id, academic_year_id, academic_term_id)",
                                          "A report card already exists for this student and term.")

    @api.depends("student_id", "academic_year_id", "academic_term_id")
    def _compute_name(self):
        for row in self:
            row.name = " / ".join(filter(None, [row.student_id.name, row.academic_year_id.name, row.academic_term_id.name]))

    @api.constrains("student_id", "academic_year_id", "academic_term_id", "course_id", "batch_id", "result_ids")
    def _check_result_rows(self):
        for card in self:
            if any(result.student_id != card.student_id
                   or result.academic_year_id != card.academic_year_id
                   or result.academic_term_id != card.academic_term_id
                   or result.course_id != card.course_id or result.batch_id != card.batch_id
                   for result in card.result_ids):
                raise ValidationError(_("A report card can only include subject results for the same student and academic scope."))

    @api.depends("result_ids.weighted_percentage")
    def _compute_average(self):
        for row in self:
            row.term_average = sum(row.result_ids.mapped("weighted_percentage")) / len(row.result_ids) if row.result_ids else 0.0

    @api.depends("result_ids.is_pass")
    def _compute_overall_pass(self):
        for row in self:
            row.overall_is_pass = bool(row.result_ids) and all(row.result_ids.mapped("is_pass"))

    @api.depends("student_id", "academic_year_id", "academic_term_id", "batch_id")
    def _compute_attendance(self):
        groups = defaultdict(lambda: self.browse())
        for card in self:
            key = (card.batch_id.id, card.academic_year_id.id,
                   card.academic_term_id.term_start_date, card.academic_term_id.term_end_date)
            groups[key] |= card
        for (batch_id, year_id, start_date, end_date), cards in groups.items():
            counts = defaultdict(lambda: [0, 0, 0])
            lines = self.env["op.attendance.line"].sudo().search([
                ("student_id", "in", cards.mapped("student_id").ids), ("batch_id", "=", batch_id),
                ("attendance_id.academic_year_id", "=", year_id),
                ("attendance_date", ">=", start_date), ("attendance_date", "<=", end_date),
                ("attendance_id.ethionyx_managed", "=", True),
            ])
            for line in lines:
                counts[line.student_id.id][0] += bool(line.present and not line.late)
                counts[line.student_id.id][1] += bool(line.absent or line.excused)
                counts[line.student_id.id][2] += bool(line.late)
            for card in cards:
                card.attendance_present, card.attendance_absent, card.attendance_late = counts[card.student_id.id]

    @api.model
    def _ensure_cards(self, students, year, term, course, batch):
        Result = self.env["ethionyx.school.term.result"]
        student_ids = students.ids
        results = Result.search([("student_id", "in", student_ids), ("academic_year_id", "=", year.id),
                                 ("academic_term_id", "=", term.id), ("course_id", "=", course.id),
                                 ("batch_id", "=", batch.id)])
        results_by_student = defaultdict(lambda: Result.browse())
        for result in results:
            results_by_student[result.student_id.id] |= result
        existing_cards = self.search([("student_id", "in", student_ids), ("academic_year_id", "=", year.id),
                                      ("academic_term_id", "=", term.id)])
        cards_by_student = {card.student_id.id: card for card in existing_cards}
        card_values = []
        for student in students:
            card = cards_by_student.get(student.id)
            student_results = results_by_student[student.id]
            if not card:
                card_values.append({"student_id": student.id, "academic_year_id": year.id,
                                    "academic_term_id": term.id, "course_id": course.id,
                                    "batch_id": batch.id, "result_ids": [(6, 0, student_results.ids)]})
            elif card.state == "published":
                if set(card.result_ids.ids) != set(student_results.ids):
                    raise UserError(_("A published report card cannot receive different subject results."))
            else:
                card.write({"result_ids": [(6, 0, student_results.ids)]})
        if card_values:
            self.create(card_values)

    @api.model_create_multi
    def create(self, vals_list):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may create report cards."))
        return super().create(vals_list)

    def write(self, vals):
        if not _is_exam_admin(self.env):
            if set(vals) != {"teacher_comment"}:
                raise AccessError(_("Teachers may only add report card comments."))
            for card in self:
                if card.state == "published":
                    raise AccessError(_("Published report card comments cannot be changed."))
                supervised = self.env.user in card.batch_id.supervisor_id.partner_id.user_ids
                assigned = self.env["ethionyx.school.teacher.assignment"].sudo().search_count([
                    ("active", "=", True), ("academic_year_id", "=", card.academic_year_id.id),
                    ("course_id", "=", card.course_id.id), ("batch_id", "=", card.batch_id.id),
                    ("faculty_id.partner_id.user_ids", "in", [self.env.uid]),
                ])
                if not supervised and not assigned:
                    raise AccessError(_("You are not assigned to this report card's section."))
        if any(card.state == "published" for card in self) and set(vals) & {"student_id", "academic_year_id", "academic_term_id", "course_id", "batch_id", "result_ids", "state"}:
            raise AccessError(_("Published report cards are locked."))
        return super().write(vals)

    def action_publish(self):
        if not _is_exam_admin(self.env):
            raise AccessError(_("Only administrators may publish report cards."))
        for card in self:
            expected_subject_ids = set(self.env["ethionyx.school.assessment.plan"].search([
                ("academic_year_id", "=", card.academic_year_id.id),
                ("academic_term_id", "=", card.academic_term_id.id),
                ("course_id", "=", card.course_id.id), ("state", "=", "active"), ("active", "=", True),
            ]).mapped("subject_id").ids)
            actual_subject_ids = set(card.result_ids.mapped("subject_id").ids)
            if not expected_subject_ids or actual_subject_ids != expected_subject_ids:
                raise ValidationError(_("Generate results for every active subject assessment plan before publishing this report card."))
            if any(result.state != "published" for result in card.result_ids):
                raise ValidationError(_("Publish all subject results before publishing report cards."))
        self._compute_attendance()
        self.write({"state": "published"})


class ReportTermReportCard(models.AbstractModel):
    _name = "report.ethionyx_school_academic.report_term_report_card"
    _description = "Student Term Report Card PDF"

    @api.model
    def _get_report_values(self, docids, data=None):
        cards = self.env["ethionyx.school.term.report.card"].browse(docids).exists()
        cards.check_access("read")
        if not _is_exam_admin(self.env) and any(card.state != "published" for card in cards):
            raise AccessError(_("Only published report cards are available to portal users."))
        return {"doc_ids": cards.ids, "doc_model": "ethionyx.school.term.report.card", "docs": cards.sudo()}

