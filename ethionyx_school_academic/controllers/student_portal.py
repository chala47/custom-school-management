import base64
from datetime import date, datetime, time, timedelta

import pytz

from odoo import _, fields, http
from odoo.addons.portal.controllers.portal import CustomerPortal, pager as portal_pager
from odoo.http import request
from werkzeug.exceptions import NotFound


def _linked_students(env, user):
    return env["op.student"].sudo().search(
        [("user_id", "=", user.id), ("active", "=", True)],
        limit=2,
    )


class EthionyxStudentPortal(CustomerPortal):
    @http.route()
    def home(self, **kwargs):
        if (
            request.env.user.has_group("base.group_portal")
            and _linked_students(request.env, request.env.user)
        ):
            return request.redirect("/my/school/dashboard")
        return super().home(**kwargs)

    def _prepare_home_portal_values(self, counters):
        values = super()._prepare_home_portal_values(counters)
        student = bool(_linked_students(request.env, request.env.user))
        values["is_school_student"] = student
        return values

    def _student_or_message(self):
        students = _linked_students(request.env, request.env.user)
        if len(students) == 1:
            return students, False
        if students:
            message = _(
                "This account is linked to more than one student record. "
                "Please contact the school administrator."
            )
        else:
            message = _(
                "No student record is linked to this account. "
                "Please contact the school administrator."
            )
        return request.env["op.student"], message

    def _current_enrollment(self, student):
        enrollments = request.env["op.student.course"].sudo().search(
            [("student_id", "=", student.id), ("state", "=", "running")],
            order="academic_years_id desc, id desc",
        )
        today = fields.Date.context_today(request.env.user)
        current = enrollments.filtered(
            lambda enrollment: enrollment.academic_years_id
            and enrollment.academic_years_id.start_date
            and enrollment.academic_years_id.end_date
            and enrollment.academic_years_id.start_date <= today
            and enrollment.academic_years_id.end_date >= today
        )
        if current:
            return current[:1]
        if enrollments:
            return enrollments.sorted(
                key=lambda enrollment: (
                    enrollment.academic_years_id.start_date
                    if enrollment.academic_years_id
                    and enrollment.academic_years_id.start_date
                    else date.min
                ),
                reverse=True,
            )[:1]
        return enrollments

    def _page_values(self, active_page):
        student, message = self._student_or_message()
        values = self._prepare_portal_layout_values()
        values.update({
            "student": student,
            "active_page": active_page,
            "page_name": "school_student_" + active_page,
        })
        if message:
            values["message"] = message
        else:
            values["current_enrollment"] = self._current_enrollment(student)
        return values, bool(message)

    def _attendance_domain(self, student, enrollment=None):
        domain = [
            ("student_id", "=", student.id),
            ("ethionyx_managed", "=", True),
            ("attendance_id.ethionyx_managed", "=", True),
            ("attendance_id.state", "=", "done"),
        ]
        if enrollment:
            domain.extend([
                ("batch_id", "=", enrollment.batch_id.id),
                ("attendance_id.academic_year_id", "=", enrollment.academic_years_id.id),
            ])
        return domain

    def _published_exam_marks(self, student):
        marks = request.env["op.exam.attendees"].sudo().search(
            [
                ("student_id", "=", student.id),
                ("exam_id.ethionyx_managed", "=", True),
                ("exam_id.ethionyx_status", "=", "published"),
                ("exam_id.ethionyx_mark_review_state", "=", "approved"),
            ],
            order="id desc",
        )
        # Odoo 19 doesn't support ordering an attendee query through the
        # exam_id Many2one here. Sort the student's already-filtered marks
        # in Python using the stored Ethionyx exam date instead.
        return marks.sorted(
            key=lambda mark: (
                mark.exam_id.ethionyx_exam_date or date.min,
                mark.id,
            ),
            reverse=True,
        )

    def _published_result_values(self, card):
        results = card.result_ids.filtered(lambda result: result.state == "published")
        average = (
            sum(results.mapped("weighted_percentage")) / len(results)
            if results else 0.0
        )
        return results, average, bool(results) and all(results.mapped("is_pass"))

    @http.route(["/my/school"], type="http", auth="user", website=True)
    def student_portal_home(self, **kwargs):
        return request.redirect("/my/school/dashboard")

    @http.route(
        ["/my/school/dashboard"],
        type="http",
        auth="user",
        website=True,
    )
    def student_dashboard(self, **kwargs):
        values, no_student = self._page_values("dashboard")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )

        student = values["student"]
        enrollment = values["current_enrollment"]
        AttendanceLine = request.env["op.attendance.line"].sudo()
        recent_attendance = AttendanceLine.search(
            self._attendance_domain(student),
            order="attendance_date desc, id desc",
            limit=5,
        )
        attendance_domain = (
            self._attendance_domain(student, enrollment) if enrollment else []
        )
        attendance_total = (
            AttendanceLine.search_count(attendance_domain) if enrollment else 0
        )
        attendance_present = (
            AttendanceLine.search_count(
                attendance_domain + [("attendance_status", "=", "present")]
            )
            if enrollment else 0
        )
        attendance_percentage = (
            round(attendance_present * 100.0 / attendance_total, 1)
            if attendance_total else 0.0
        )

        Result = request.env["ethionyx.school.term.result"].sudo()
        published_results = Result.search(
            [("student_id", "=", student.id), ("state", "=", "published")],
            order="academic_year_id desc, academic_term_id desc, id desc",
            limit=5,
        )
        published_exam_marks = self._published_exam_marks(student)[:5]
        Card = request.env["ethionyx.school.term.report.card"].sudo()
        latest_card = Card.search(
            [("student_id", "=", student.id), ("state", "=", "published")],
            order="academic_year_id desc, academic_term_id desc, id desc",
            limit=1,
        )
        _, latest_average, latest_is_pass = (
            self._published_result_values(latest_card)
            if latest_card else (request.env["ethionyx.school.term.result"], 0.0, False)
        )
        values.update({
            "attendance_percentage": attendance_percentage,
            "attendance_present": attendance_present,
            "attendance_total": attendance_total,
            "enrolled_subject_count": len(enrollment.subject_ids) if enrollment else 0,
            "recent_attendance": recent_attendance,
            "published_results": published_results,
            "published_exam_marks": published_exam_marks,
            "latest_card": latest_card,
            "latest_average": latest_average,
            "latest_is_pass": latest_is_pass,
        })
        return request.render(
            "ethionyx_school_academic.portal_school_student_dashboard",
            values,
        )

    @http.route(
        ["/my/school/profile"],
        type="http",
        auth="user",
        website=True,
    )
    def student_profile(self, **kwargs):
        values, no_student = self._page_values("profile")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )
        enrollment = values["current_enrollment"]
        values["enrolled_subjects"] = enrollment.subject_ids if enrollment else []
        return request.render(
            "ethionyx_school_academic.portal_school_student_profile",
            values,
        )

    @http.route(
        ["/my/school/attendance"],
        type="http",
        auth="user",
        website=True,
    )
    def student_attendance(self, page=1, **kwargs):
        values, no_student = self._page_values("attendance")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )
        Line = request.env["op.attendance.line"].sudo()
        domain = self._attendance_domain(values["student"])
        count = Line.search_count(domain)
        pager = portal_pager(
            url="/my/school/attendance",
            total=count,
            page=page,
            step=self._items_per_page,
        )
        values.update({
            "attendance_lines": Line.search(
                domain,
                limit=self._items_per_page,
                offset=pager["offset"],
                order="attendance_date desc, id desc",
            ),
            "pager": pager,
        })
        return request.render(
            "ethionyx_school_academic.portal_school_student_attendance",
            values,
        )

    @http.route(
        ["/my/school/results"],
        type="http",
        auth="user",
        website=True,
    )
    def student_results(self, page=1, **kwargs):
        values, no_student = self._page_values("results")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )
        Result = request.env["ethionyx.school.term.result"].sudo()
        domain = [
            ("student_id", "=", values["student"].id),
            ("state", "=", "published"),
        ]
        count = Result.search_count(domain)
        pager = portal_pager(
            url="/my/school/results",
            total=count,
            page=page,
            step=self._items_per_page,
        )
        values.update({
            "results": Result.search(
                domain,
                limit=self._items_per_page,
                offset=pager["offset"],
                order="academic_year_id desc, academic_term_id desc, id desc",
            ),
            "exam_marks": self._published_exam_marks(values["student"]),
            "pager": pager,
        })
        return request.render(
            "ethionyx_school_academic.portal_school_student_results",
            values,
        )

    @http.route(
        ["/my/school/student/report-cards"],
        type="http",
        auth="user",
        website=True,
    )
    def student_report_cards(self, page=1, **kwargs):
        values, no_student = self._page_values("report_cards")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )
        Card = request.env["ethionyx.school.term.report.card"].sudo()
        domain = [
            ("student_id", "=", values["student"].id),
            ("state", "=", "published"),
        ]
        count = Card.search_count(domain)
        pager = portal_pager(
            url="/my/school/student/report-cards",
            total=count,
            page=page,
            step=self._items_per_page,
        )
        values.update({
            "cards": Card.search(
                domain,
                limit=self._items_per_page,
                offset=pager["offset"],
                order="academic_year_id desc, academic_term_id desc, id desc",
            ),
            "pager": pager,
        })
        return request.render(
            "ethionyx_school_academic.portal_school_student_report_cards",
            values,
        )

    @http.route(
        ["/my/school/student/report-cards/<int:card_id>"],
        type="http",
        auth="user",
        website=True,
    )
    def student_report_card(self, card_id, **kwargs):
        values, no_student = self._page_values("report_cards")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )
        card = (
            request.env["ethionyx.school.term.report.card"]
            .sudo()
            .browse(card_id)
            .exists()
        )
        if (
            not card
            or card.student_id != values["student"]
            or card.state != "published"
        ):
            raise NotFound()
        results, average, overall_is_pass = self._published_result_values(card)
        values.update({
            "card": card,
            "results": results,
            "term_average": average,
            "overall_is_pass": overall_is_pass,
        })
        return request.render(
            "ethionyx_school_academic.portal_school_student_report_card",
            values,
        )

    @http.route(
        ["/my/school/timetable"],
        type="http",
        auth="user",
        website=True,
    )
    def student_timetable(self, **kwargs):
        values, no_student = self._page_values("timetable")
        if no_student:
            return request.render(
                "ethionyx_school_academic.portal_school_student_unlinked",
                values,
            )
        enrollment = values["current_enrollment"]
        sessions = request.env["op.session"]
        unconfirmed_session_count = 0
        if (
            enrollment
            and enrollment.academic_years_id
            and enrollment.academic_years_id.start_date
            and enrollment.academic_years_id.end_date
        ):
            timezone = pytz.timezone(
                request.env.context.get("tz") or request.env.user.tz or "UTC"
            )
            local_start = datetime.combine(
                enrollment.academic_years_id.start_date, time.min
            )
            local_end = datetime.combine(
                enrollment.academic_years_id.end_date + timedelta(days=1),
                time.min,
            )
            start = timezone.localize(local_start, is_dst=None).astimezone(
                pytz.UTC
            ).replace(tzinfo=None)
            end = timezone.localize(local_end, is_dst=None).astimezone(
                pytz.UTC
            ).replace(tzinfo=None)
            Session = request.env["op.session"].sudo()
            session_domain = [
                ("course_id", "=", enrollment.course_id.id),
                ("batch_id", "=", enrollment.batch_id.id),
                ("active", "=", True),
                ("start_datetime", ">=", fields.Datetime.to_string(start)),
                ("start_datetime", "<", fields.Datetime.to_string(end)),
                "|",
                ("student_ids", "=", False),
                ("student_ids", "in", [values["student"].id]),
            ]
            sessions = Session.search(
                session_domain + [("state", "in", ["confirm", "done"])],
                order="start_datetime, id",
                limit=200,
            )
            unconfirmed_session_count = Session.search_count(
                session_domain + [("state", "=", "draft")]
            )
        values["sessions"] = sessions
        values["unconfirmed_session_count"] = unconfirmed_session_count
        return request.render(
            "ethionyx_school_academic.portal_school_student_timetable",
            values,
        )

    @http.route(
        ["/my/school/student/avatar"],
        type="http",
        auth="user",
        website=True,
    )
    def student_avatar(self, **kwargs):
        student, message = self._student_or_message()
        if message or not student.image_1920:
            raise NotFound()
        image = base64.b64decode(student.image_1920)
        return request.make_response(
            image,
            headers=[
                ("Content-Type", "image/jpeg"),
                ("Cache-Control", "private, no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
