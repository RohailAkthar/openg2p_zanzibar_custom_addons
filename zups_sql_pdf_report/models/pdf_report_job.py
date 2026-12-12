import json
import logging
import math
import re
from datetime import timedelta

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError
from odoo.tools.pdf import merge_pdf

_logger = logging.getLogger(__name__)

PAGE_ROWS = 45
HEADING_ROWS = 8


class PdfReportJob(models.Model):
    _name = "zups.pdf.report.job"
    _description = "SQL PDF Report Job"
    _inherit = ["mail.thread"]
    _order = "create_date desc"

    name = fields.Char(required=True)
    user_id = fields.Many2one(
        "res.users",
        string="Requested by",
        default=lambda self: self.env.user,
        required=True,
        index=True,
    )
    layout_id = fields.Many2one(
        "zups.pdf.report.layout", required=True, ondelete="cascade"
    )
    domain = fields.Text()
    mode = fields.Selection(
        [("sync", "Direct"), ("background", "Background")], default="sync"
    )
    state = fields.Selection(
        [
            ("queued", "Queued"),
            ("running", "Running"),
            ("done", "Done"),
            ("failed", "Failed"),
        ],
        default="queued",
        tracking=True,
    )
    row_count = fields.Integer()
    group_count = fields.Integer()
    chunk_count = fields.Integer()
    chunks_done = fields.Integer()
    page_estimate = fields.Integer()
    chunk_plan = fields.Text()
    chunk_attachment_ids = fields.Many2many(
        "ir.attachment", "zups_pdf_job_chunk_att_rel", "job_id", "attachment_id"
    )
    attachment_id = fields.Many2one("ir.attachment", readonly=True)
    error = fields.Text()
    date_done = fields.Datetime()
    is_snapshot = fields.Boolean(string="Monthly snapshot", readonly=True, index=True)
    snapshot_date = fields.Date(readonly=True, index=True)

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------
    def _get_param_int(self, key, default):
        value = self.env["ir.config_parameter"].sudo().get_param(
            f"zups_sql_pdf_report.{key}", default
        )
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _plan_chunks(self):
        self.ensure_one()
        layout = self.layout_id
        planned = layout._plan_groups(layout._parse_domain(self.domain))
        chunk_rows = max(self._get_param_int("chunk_rows", 2000), 1)
        chunks, cur, cur_n = [], [], 0
        for key, n in planned:
            if cur and cur_n + n > chunk_rows:
                chunks.append(cur)
                cur, cur_n = [], 0
            cur.append(list(key))
            cur_n += n
        if cur:
            chunks.append(cur)
        self.write(
            {
                "row_count": sum(n for _k, n in planned),
                "group_count": len(planned),
                "chunk_count": len(chunks),
                "page_estimate": sum(
                    math.ceil((n + HEADING_ROWS) / PAGE_ROWS) for _k, n in planned if n
                ),
                "chunk_plan": json.dumps(chunks),
            }
        )
        return chunks

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def _render_pdf(self, keys):
        self.ensure_one()
        layout = self.layout_id
        domain = layout._keys_domain(
            layout._parse_domain(self.domain), [tuple(k) for k in keys]
        )
        payload = layout._build_payload(
            domain, self.user_id, snapshot_date=self.is_snapshot and self.snapshot_date
        )
        if not payload["groups"]:
            return b""
        pdf, _fmt = self.env["ir.actions.report"]._render_qweb_pdf(
            "zups_sql_pdf_report.action_report_layout_pdf",
            res_ids=[self.id],
            data={"zups_payload": payload},
        )
        return pdf

    def _attach(self, name, content):
        self.ensure_one()
        return self.env["ir.attachment"].create(
            {
                "name": name,
                "raw": content,
                "res_model": self._name,
                "res_id": self.id,
                "mimetype": "application/pdf",
            }
        )

    def _final_name(self):
        slug = re.sub(r"[^A-Za-z0-9]+", "_", self.layout_id.name or "report").strip("_")
        if self.is_snapshot and self.snapshot_date:
            return f"{slug}_snapshot_{self.snapshot_date}.pdf"
        return f"{slug}_{fields.Date.today()}.pdf"

    def _run_sync(self):
        self.ensure_one()
        chunks = self._plan_chunks()
        if not self.row_count:
            raise UserError(_("No records match the filter."))
        pdf = self._render_pdf([k for c in chunks for k in c])
        if not pdf:
            raise UserError(_("No records match the filter."))
        att = self._attach(self._final_name(), pdf)
        self.write(
            {
                "state": "done",
                "attachment_id": att.id,
                "date_done": fields.Datetime.now(),
                "chunks_done": self.chunk_count,
            }
        )
        return att

    def _mark_failed(self, exc):
        self.env.invalidate_all()
        self.write({"state": "failed", "error": tools.ustr(exc)})
        self._notify(False)

    # queue_job methods ------------------------------------------------
    def _render_chunk(self, index, keys):
        self.ensure_one()
        if self.state == "failed":
            return "skipped"
        if self.state == "queued":
            self.state = "running"
        try:
            with self.env.cr.savepoint():
                pdf = self._render_pdf(keys)
                if pdf:
                    att = self._attach(f"chunk_{index:04d}.pdf", pdf)
                    self.chunk_attachment_ids = [(4, att.id)]
                self.chunks_done += 1
        except Exception as e:  # do not re-raise: it would roll back the failed state
            _logger.exception("PDF chunk %s of job %s failed", index, self.id)
            self._mark_failed(e)
            return "failed"
        return "done"

    def _merge_chunks(self):
        self.ensure_one()
        if self.state == "failed":
            return "skipped"
        try:
            with self.env.cr.savepoint():
                atts = self.chunk_attachment_ids.sorted("name")
                if not atts:
                    raise UserError(_("No records match the filter."))
                if len(atts) == 1:
                    content = atts[0].raw
                else:
                    content = merge_pdf([a.raw for a in atts])
                final = self._attach(self._final_name(), content)
                atts.unlink()
                self.write(
                    {
                        "attachment_id": final.id,
                        "state": "done",
                        "date_done": fields.Datetime.now(),
                    }
                )
        except Exception as e:
            _logger.exception("PDF merge of job %s failed", self.id)
            self._mark_failed(e)
            return "failed"
        self._notify(True)
        return "done"

    def _enqueue(self):
        from odoo.addons.queue_job.delay import chain

        self.ensure_one()
        chunks = self._plan_chunks()
        if not chunks or not self.row_count:
            raise UserError(_("No records match the filter."))
        n = len(chunks)
        # Enqueue as the requesting user (no sudo): queue_job runs the jobs with
        # this user, so access rights and record rules apply to the SQL view.
        steps = [
            self.delayable(
                description=f"PDF {self.name}: chunk {i + 1}/{n}", max_retries=1
            )._render_chunk(i, keys)
            for i, keys in enumerate(chunks)
        ]
        steps.append(
            self.delayable(
                description=f"PDF {self.name}: merge", max_retries=1
            )._merge_chunks()
        )
        chain(*steps).delay()

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------
    def action_download(self):
        self.ensure_one()
        if not self.attachment_id:
            raise UserError(_("The report is not available."))
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self.attachment_id.id}?download=true",
            "target": "self",
        }

    def _notify(self, success):
        self.ensure_one()
        if success:
            title = _("PDF report ready")
            message = _("%s is ready. Open My PDF Exports to download it.", self.name)
        else:
            title = _("PDF report failed")
            message = _("%(name)s failed: %(error)s", name=self.name, error=self.error or "")
        partner = self.user_id.partner_id
        self.env["bus.bus"]._sendone(
            partner,
            "simple_notification",
            {
                "type": "success" if success else "danger",
                "title": title,
                "message": message,
                "sticky": not success,
            },
        )
        self.sudo().message_post(
            body=message,
            author_id=self.env.ref("base.partner_root").id,
            partner_ids=[partner.id],
            subtype_xmlid="mail.mt_comment",
        )

    def unlink(self):
        self.env["ir.attachment"].sudo().search(
            [("res_model", "=", self._name), ("res_id", "in", self.ids)]
        ).unlink()
        return super().unlink()

    @api.model
    def _cron_cleanup(self):
        days = self._get_param_int("retention_days", 7)
        limit = fields.Datetime.now() - timedelta(days=days)
        # monthly snapshots are kept permanently
        self.sudo().search(
            [("create_date", "<", limit), ("is_snapshot", "=", False)]
        ).unlink()

    @api.model
    def _snapshot_today(self):
        """Today's date in the deployment timezone (cron runs as a user without tz)."""
        tz = self.env.user.tz or "Africa/Dar_es_Salaam"
        return fields.Date.context_today(self.with_context(tz=tz))

    @api.model
    def _cron_monthly_snapshot(self):
        """Runs daily. Creates this month's snapshot for each enabled layout once
        its snapshot day is reached (catches up if the server was down that day).
        A failed snapshot is retried on the next run."""
        today = self._snapshot_today()
        month_start = today.replace(day=1)
        layouts = self.env["zups.pdf.report.layout"].sudo().search(
            [("monthly_snapshot", "=", True)]
        )
        for layout in layouts:
            if today.day < (layout.snapshot_day or 14):
                continue
            exists = self.sudo().search_count(
                [
                    ("layout_id", "=", layout.id),
                    ("is_snapshot", "=", True),
                    ("snapshot_date", ">=", month_start),
                    ("state", "!=", "failed"),
                ]
            )
            if exists:
                continue
            try:
                layout._create_snapshot(today)
            except Exception:
                _logger.exception("Monthly snapshot for layout %s failed", layout.id)
