from odoo import http
from odoo.addons.portal.controllers.portal import pager as portal_pager
from odoo.exceptions import AccessError
from odoo.http import request
from werkzeug.exceptions import NotFound

from .student_portal import EthionyxStudentPortal


class SchoolTermReportPortal(EthionyxStudentPortal):
    @http.route(["/my/school/report-cards"], type="http", auth="user", website=True)
    def portal_report_cards(self, page=1, **kw):
        Card = request.env["ethionyx.school.term.report.card"]
        count = Card.search_count([])
        pager = portal_pager(url="/my/school/report-cards", total=count, page=page,
                             step=self._items_per_page)
        cards = Card.search([], limit=self._items_per_page, offset=pager["offset"],
                            order="academic_year_id desc, academic_term_id desc, student_id")
        cards = cards.sudo()
        values = self._prepare_portal_layout_values()
        values.update({"cards": cards, "pager": pager, "page_name": "school_report_cards"})
        return request.render("ethionyx_school_academic.portal_school_report_cards", values)

    @http.route(["/my/school/report-cards/<int:card_id>"], type="http", auth="user", website=True)
    def portal_report_card(self, card_id, **kw):
        card = request.env["ethionyx.school.term.report.card"].browse(card_id).exists()
        if not card:
            raise NotFound()
        try:
            card.check_access("read")
        except AccessError:
            raise NotFound()
        if card.state != "published":
            raise NotFound()
        values = self._prepare_portal_layout_values()
        values.update({"card": card.sudo(), "page_name": "school_report_card"})
        return request.render("ethionyx_school_academic.portal_school_report_card", values)
