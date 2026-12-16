from odoo import _, http
from odoo.exceptions import AccessError
from odoo.http import request
from odoo.addons.openeducat_attendance.controllers.app_main import (
    OpAttendanceController as OpenEduCatAttendanceController,
)


class EthionyxAttendanceController(OpenEduCatAttendanceController):

    @http.route()
    def create_attendance_lines(self, **post):
        sheet_id = post.get("attendance_sheet_id")
        if not sheet_id:
            return super().create_attendance_lines(**post)

        sheet = request.env["op.attendance.sheet"].browse(int(sheet_id)).exists()
        if not sheet:
            raise AccessError(_("The attendance sheet is unavailable."))
        sheet.check_access("read")
        if sheet.ethionyx_managed:
            return sheet.action_load_enrolled_students()
        return super().create_attendance_lines(**post)
