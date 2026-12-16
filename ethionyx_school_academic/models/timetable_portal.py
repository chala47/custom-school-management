from datetime import datetime, time, timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError


TIMETABLE_ADMIN_GROUPS = (
    "openeducat_core.group_op_back_office_admin",
    "openeducat_exam.group_op_exam_admin",
    "openeducat_timetable.group_op_timetable_manager",
)


def _is_timetable_admin(env):
    return env.su or any(env.user.has_group(group) for group in TIMETABLE_ADMIN_GROUPS)


def _teacher_faculty_ids(env):
    return env["op.faculty"].sudo().search([
        ("active", "=", True), ("partner_id.user_ids", "in", [env.uid]),
    ]).ids


class OpSessionTeacherPortal(models.Model):
    _inherit = "op.session"

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.user.has_group("openeducat_core.group_op_faculty") and not _is_timetable_admin(self.env):
            raise AccessError(_("Teachers can view timetable entries but cannot create or manage them."))
        return super().create(vals_list)

    def write(self, vals):
        if self.env.user.has_group("openeducat_core.group_op_faculty") and not _is_timetable_admin(self.env):
            raise AccessError(_("Teachers have read-only access to timetable entries."))
        return super().write(vals)

    def unlink(self):
        if self.env.user.has_group("openeducat_core.group_op_faculty") and not _is_timetable_admin(self.env):
            raise AccessError(_("Teachers cannot delete timetable entries."))
        return super().unlink()


class EthionyxTeacherDashboardTimetable(models.TransientModel):
    _inherit = "ethionyx.school.teacher.dashboard"

    today_session_ids = fields.Many2many(
        "op.session", compute="_compute_today_schedule", string="Today's Schedule", readonly=True)

    @api.depends_context("uid", "tz")
    def _compute_today_schedule(self):
        faculty_ids = _teacher_faculty_ids(self.env)
        today = fields.Date.context_today(self)
        sessions = self.env["op.session"]
        if faculty_ids:
            timezone = pytz.timezone(self.env.context.get("tz") or self.env.user.tz or "UTC")
            local_start = datetime.combine(today, time.min)
            local_end = local_start + timedelta(days=1)
            utc_start = timezone.localize(local_start, is_dst=None).astimezone(pytz.UTC).replace(tzinfo=None)
            utc_end = timezone.localize(local_end, is_dst=None).astimezone(pytz.UTC).replace(tzinfo=None)
            sessions = self.env["op.session"].search([
                ("faculty_id", "in", faculty_ids),
                ("start_datetime", ">=", fields.Datetime.to_string(utc_start)),
                ("start_datetime", "<", fields.Datetime.to_string(utc_end)),
                ("active", "=", True),
                ("state", "!=", "cancel"),
            ], order="start_datetime, id")
        for dashboard in self:
            dashboard.today_session_ids = sessions

    def action_open_my_timetable(self):
        self.ensure_one()
        faculty_ids = _teacher_faculty_ids(self.env)
        if not faculty_ids and not _is_timetable_admin(self.env):
            raise AccessError(_("Your Odoo user is not linked to a teacher record."))
        return {
            "type": "ir.actions.act_window",
            "name": _("My Timetable"),
            "res_model": "op.session",
            "view_mode": "calendar,list,form",
            "views": [
                (self.env.ref("ethionyx_school_academic.view_teacher_portal_timetable_calendar").id, "calendar"),
                (self.env.ref("ethionyx_school_academic.view_teacher_portal_timetable_list").id, "list"),
                (self.env.ref("ethionyx_school_academic.view_teacher_portal_timetable_form").id, "form"),
            ],
            "domain": [("faculty_id", "in", faculty_ids)],
            "target": "current",
        }
