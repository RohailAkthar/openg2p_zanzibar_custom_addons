import math

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class PdfReportWizard(models.TransientModel):
    _name = "zups.pdf.report.wizard"
    _description = "SQL PDF Report Wizard"

    layout_id = fields.Many2one("zups.pdf.report.layout", required=True)
    model_name = fields.Char(related="layout_id.model_name")
    domain = fields.Char(
        compute="_compute_domain", store=True, readonly=False
    )
    record_count = fields.Integer(compute="_compute_counts")
    page_estimate = fields.Integer(compute="_compute_counts")
    sync_max_rows = fields.Integer(compute="_compute_sync_max_rows")

    @api.depends("layout_id")
    def _compute_domain(self):
        for wiz in self:
            wiz.domain = wiz.layout_id.default_domain or "[]"

    def _compute_sync_max_rows(self):
        value = self.env["ir.config_parameter"].sudo().get_param(
            "zups_sql_pdf_report.sync_max_rows", 3000
        )
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = 3000
        for wiz in self:
            wiz.sync_max_rows = value

    @api.depends("layout_id", "domain")
    def _compute_counts(self):
        for wiz in self:
            count = pages = 0
            if wiz.layout_id and wiz.model_name and wiz.model_name in self.env:
                try:
                    parsed = wiz.layout_id._parse_domain(wiz.domain)
                    planned = wiz.layout_id._plan_groups(parsed)
                    count = sum(n for _k, n in planned)
                    pages = sum(math.ceil((n + 8) / 45) for _k, n in planned if n)
                except Exception:  # invalid domain while typing, missing model...
                    count = pages = 0
            wiz.record_count = count
            wiz.page_estimate = pages

    def _new_job(self, mode):
        self.ensure_one()
        return self.env["zups.pdf.report.job"].create(
            {
                "name": f"{self.layout_id.name} - {fields.Datetime.now():%Y-%m-%d %H:%M}",
                "layout_id": self.layout_id.id,
                "domain": self.domain or "[]",
                "mode": mode,
            }
        )

    def action_print(self):
        self.ensure_one()
        if self.record_count > self.sync_max_rows:
            raise UserError(
                _("Too many records for direct printing. Use 'Generate in background'.")
            )
        job = self._new_job("sync")
        job._run_sync()
        return job.action_download()

    def action_generate_background(self):
        self.ensure_one()
        job = self._new_job("background")
        job._enqueue()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("PDF report queued"),
                "message": _(
                    "Report queued: about %s pages. You will be notified when it is ready.",
                    job.page_estimate,
                ),
                "sticky": False,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
