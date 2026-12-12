from odoo import api, models


class ReportLayoutPdf(models.AbstractModel):
    _name = "report.zups_sql_pdf_report.report_layout_pdf"
    _description = "ZUPS SQL PDF report"

    @api.model
    def _get_report_values(self, docids, data=None):
        data = data or {}
        payload = data.get("zups_payload")
        Job = self.env["zups.pdf.report.job"]
        if payload is None:
            # e.g. someone prints the job from a URL: rebuild from the job
            job = Job.browse(docids)
            job.ensure_one()
            layout = job.layout_id
            payload = layout._build_payload(
                layout._parse_domain(job.domain),
                job.user_id,
                snapshot_date=job.is_snapshot and job.snapshot_date,
            )
        return dict(
            payload,
            doc_ids=docids,
            doc_model="zups.pdf.report.job",
            docs=Job.browse(docids),
        )
