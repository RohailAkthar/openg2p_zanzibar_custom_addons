import ast

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.osv import expression
from odoo.tools.image import image_data_uri

GROUPABLE_TTYPES = ("char", "integer", "many2one", "selection", "boolean", "float")


class PdfReportLayout(models.Model):
    _name = "zups.pdf.report.layout"
    _description = "SQL PDF Report Layout"
    _order = "sequence, name"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    bi_sql_view_id = fields.Many2one(
        "bi.sql.view",
        string="SQL View",
        required=True,
        ondelete="restrict",
        domain="[('state', 'in', ('model_valid', 'ui_valid'))]",
    )
    model_name = fields.Char(
        related="bi_sql_view_id.model_name", store=True, readonly=True
    )
    title1 = fields.Char(default="REVOLUTIONARY GOVERNMENT OF ZANZIBAR")
    title2 = fields.Char(
        default="MINISTRY OF COMMUNITY DEVELOPMENT, GENDER, ELDERLY AND CHILDREN"
    )
    subtitle = fields.Char(default="List of Elderly Registered for Pension Payment in Shehia")
    logo = fields.Binary(attachment=True)
    title_color = fields.Char(default="#1a2a5e")
    subtitle_color = fields.Char(default="#d9480f")
    group_line_ids = fields.One2many(
        "zups.pdf.report.layout.group", "layout_id", string="Grouping", copy=True
    )
    column_line_ids = fields.One2many(
        "zups.pdf.report.layout.column", "layout_id", string="Columns", copy=True
    )
    sort_line_ids = fields.One2many(
        "zups.pdf.report.layout.sort", "layout_id", string="Sorting", copy=True
    )
    default_domain = fields.Char(default="[]")
    show_row_number = fields.Boolean(default=True)
    row_number_label = fields.Char(default="S/N")
    show_group_total = fields.Boolean(default=True)
    group_total_label = fields.Char(default="Total")
    group_ids = fields.Many2many(
        "res.groups",
        "zups_pdf_layout_res_groups_rel",
        "layout_id",
        "group_id",
        string="Allowed groups",
        help="Empty means every PDF report user.",
    )
    monthly_snapshot = fields.Boolean(
        string="Monthly snapshot",
        help="Automatically generate and permanently keep this report once a month.",
    )
    snapshot_day = fields.Integer(
        string="Snapshot day of month",
        default=14,
        help="Day of the month (1-28) on which the snapshot is generated.",
    )

    # ------------------------------------------------------------------
    # Constraints / actions
    # ------------------------------------------------------------------
    @api.constrains("bi_sql_view_id", "group_line_ids", "column_line_ids", "sort_line_ids")
    def _check_lines(self):
        for layout in self:
            lines = (
                list(layout.group_line_ids.sudo())
                + list(layout.column_line_ids.sudo())
                + list(layout.sort_line_ids.sudo())
            )
            for line in lines:
                if line.field_id.bi_sql_view_id != layout.bi_sql_view_id.sudo():
                    raise ValidationError(
                        _(
                            "Field %(field)s does not belong to the SQL view %(view)s.",
                            field=line.field_id.name,
                            view=layout.bi_sql_view_id.display_name,
                        )
                    )
            for line in layout.group_line_ids.sudo():
                if line.field_ttype not in GROUPABLE_TTYPES:
                    raise ValidationError(
                        _(
                            "Field %(field)s (type %(type)s) cannot be used for grouping.",
                            field=line.field_name,
                            type=line.field_ttype,
                        )
                    )
            if not layout.column_line_ids:
                raise ValidationError(_("A layout needs at least one column."))

    def action_open_wizard(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Print PDF"),
            "res_model": "zups.pdf.report.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_layout_id": self.id},
        }

    # ------------------------------------------------------------------
    # Data helpers
    # ------------------------------------------------------------------
    def _check_model(self):
        self.ensure_one()
        if not self.model_name or self.model_name not in self.env:
            raise UserError(
                _(
                    "The SQL view of layout %s is not in state 'Model created'.",
                    self.name,
                )
            )
        return self.env[self.model_name]

    def _group_fnames(self):
        return [g.field_name for g in self.group_line_ids.sorted("sequence")]

    def _column_fnames(self):
        return [c.field_name for c in self.column_line_ids.sorted("sequence")]

    def _get_order(self):
        """Never order by id: ids of the SQL view are not stable."""
        parts = [f"{f} asc" for f in self._group_fnames()]
        used = set(self._group_fnames())
        for s in self.sort_line_ids.sorted("sequence"):
            if s.field_name in used:
                continue
            used.add(s.field_name)
            parts.append(f"{s.field_name} {s.direction or 'asc'}")
        Model = self._check_model()
        if "x_partner_id" in Model._fields and "x_partner_id" not in used:
            parts.append("x_partner_id asc")
        return ", ".join(parts) or None

    @api.model
    def _parse_domain(self, text):
        try:
            domain = ast.literal_eval(text or "[]")
        except (ValueError, SyntaxError) as e:
            raise UserError(_("Invalid filter domain: %s", e)) from e
        if not isinstance(domain, list):
            raise UserError(_("Invalid filter domain: a list is expected."))
        return domain

    def _plan_groups(self, domain):
        """Return [(key_tuple, count)] in report order."""
        Model = self._check_model()
        gf = self._group_fnames()
        if not gf:
            return [((), Model.search_count(domain))]
        order = ", ".join(f"{f} asc" for f in gf)
        res = Model._read_group(domain, groupby=gf, aggregates=["__count"], order=order)
        return [
            (
                tuple(v.id if isinstance(v, models.BaseModel) else v for v in row[:-1]),
                row[-1],
            )
            for row in res
        ]

    def _keys_domain(self, base_domain, keys):
        gf = self._group_fnames()
        if not gf or not keys or list(keys) == [()]:
            return base_domain
        ors = [[(f, "=", v) for f, v in zip(gf, key)] for key in keys]
        return expression.AND([base_domain, expression.OR(ors)])

    def _selection_maps(self, Model):
        res = {}
        for fname in set(self._group_fnames() + self._column_fnames()):
            field = Model._fields.get(fname)
            if field is not None and field.type == "selection":
                res[fname] = dict(field._description_selection(self.env))
        return res

    @api.model
    def _format_value(self, value, ttype, transform, selmap):
        if ttype == "many2one":
            v = value.sudo().display_name if value else ""
        elif ttype == "selection":
            v = selmap.get(value, value or "")
        elif ttype == "date" or (transform == "date" and value):
            v = fields.Date.to_date(value).strftime("%d/%m/%Y") if value else ""
        elif ttype == "datetime":
            v = (
                fields.Datetime.context_timestamp(self, value).strftime("%d/%m/%Y %H:%M")
                if value
                else ""
            )
        elif ttype == "boolean":
            v = _("Yes") if value else _("No")
        elif ttype == "float":
            v = ("%.2f" % value) if value else ""
        else:
            v = "" if value in (False, None) else str(value)
        if transform == "upper":
            v = v.upper()
        elif transform == "title":
            v = v.title()
        if transform == "default_dash" and not v.strip():
            v = "-"
        return v

    def _build_groups(self, domain):
        self.ensure_one()
        Model = self._check_model()
        gl = self.group_line_ids.sorted("sequence")
        cl = self.column_line_ids.sorted("sequence")
        fnames = list(dict.fromkeys(gl.mapped("field_name") + cl.mapped("field_name")))
        recs = Model.search_fetch(domain, fnames, order=self._get_order())
        selmaps = self._selection_maps(Model)
        groups = []
        cur_key = object()
        grp = None
        for rec in recs:
            key = tuple(
                (rec[g.field_name].id if g.field_ttype == "many2one" else rec[g.field_name])
                for g in gl
            )
            if grp is None or key != cur_key:
                cur_key = key
                grp = {
                    "headers": [
                        (
                            g.label,
                            self._format_value(
                                rec[g.field_name],
                                g.field_ttype,
                                "none",
                                selmaps.get(g.field_name, {}),
                            )
                            or "-",
                        )
                        for g in gl
                    ],
                    "rows": [],
                    "total": 0,
                }
                groups.append(grp)
            grp["total"] += 1
            cells = [
                self._format_value(
                    rec[c.field_name], c.field_ttype, c.transform, selmaps.get(c.field_name, {})
                )
                for c in cl
            ]
            if self.show_row_number:
                cells.insert(0, str(grp["total"]))
            grp["rows"].append(cells)
        Model.invalidate_model()
        return groups

    def _build_payload(self, domain, user, snapshot_date=False):
        self.ensure_one()
        cols = []
        if self.show_row_number:
            cols.append({"label": self.row_number_label or "S/N", "width": 5, "align": "center"})
        cols += [
            {"label": c.label, "width": c.width, "align": c.align or "left"}
            for c in self.column_line_ids.sorted("sequence")
        ]
        for col in cols:
            style = "text-align:%s;" % col["align"]
            if col["width"]:
                style += "width:%d%%;" % col["width"]
            col["style"] = style
        now = fields.Datetime.context_timestamp(self.with_user(user), fields.Datetime.now())
        return {
            "layout": {
                "title1": self.title1 or "",
                "title2": self.title2 or "",
                "subtitle": self.subtitle or "",
                "title_color": self.title_color or "#000000",
                "subtitle_color": self.subtitle_color or "#000000",
                "logo_uri": image_data_uri(self.logo) if self.logo else False,
                "show_group_total": self.show_group_total,
                "group_total_label": self.group_total_label or "",
            },
            "columns": cols,
            "groups": self._build_groups(domain),
            "printed_by": _("System (monthly snapshot)") if snapshot_date else user.name,
            "printed_on": now.strftime("%d/%m/%Y %H:%M"),
            "snapshot_label": (
                _("Snapshot as at %s", snapshot_date.strftime("%d %B %Y"))
                if snapshot_date
                else False
            ),
        }

    # ------------------------------------------------------------------
    # Monthly snapshots
    # ------------------------------------------------------------------
    @api.constrains("snapshot_day")
    def _check_snapshot_day(self):
        for layout in self:
            if layout.monthly_snapshot and not 1 <= layout.snapshot_day <= 28:
                raise ValidationError(_("The snapshot day must be between 1 and 28."))

    def _create_snapshot(self, snapshot_date):
        """Queue a full snapshot of this layout.

        Always runs as the Administrator (who has access to the SQL view), so the
        content does not depend on who triggered it."""
        self.ensure_one()
        admin = self.env.ref("base.user_admin")
        Job = self.env["zups.pdf.report.job"].with_user(admin)
        job = Job.create(
            {
                "name": _(
                    "%(name)s - Snapshot %(date)s",
                    name=self.name,
                    date=snapshot_date.strftime("%d %B %Y"),
                ),
                "layout_id": self.id,
                "domain": self.default_domain or "[]",
                "mode": "background",
                "is_snapshot": True,
                "snapshot_date": snapshot_date,
                "user_id": admin.id,
            }
        )
        job._enqueue()
        return job

    def action_generate_snapshot_now(self):
        self.ensure_one()
        job = self._create_snapshot(self.env["zups.pdf.report.job"]._snapshot_today())
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Snapshot queued"),
                "message": _("%s is being generated. See Monthly Snapshots.", job.name),
                "sticky": False,
            },
        }


class PdfReportLayoutLineMixin(models.AbstractModel):
    _name = "zups.pdf.report.layout.line.mixin"
    _description = "SQL PDF Report Layout Line (abstract)"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    layout_id = fields.Many2one(
        "zups.pdf.report.layout", required=True, ondelete="cascade"
    )
    field_id = fields.Many2one(
        "bi.sql.view.field",
        string="Field",
        required=True,
        ondelete="cascade",
    )
    field_name = fields.Char(related="field_id.name", store=True, readonly=True)
    field_ttype = fields.Selection(related="field_id.ttype", store=True, readonly=True)


class PdfReportLayoutGroup(models.Model):
    _name = "zups.pdf.report.layout.group"
    _inherit = "zups.pdf.report.layout.line.mixin"
    _description = "SQL PDF Report Layout Group"

    label = fields.Char(required=True)

    @api.onchange("field_id")
    def _onchange_field_id_label(self):
        for line in self:
            if not line.label and line.field_id:
                line.label = (line.field_id.field_description or line.field_id.name or "").upper()


class PdfReportLayoutColumn(models.Model):
    _name = "zups.pdf.report.layout.column"
    _inherit = "zups.pdf.report.layout.line.mixin"
    _description = "SQL PDF Report Layout Column"

    label = fields.Char(required=True)
    transform = fields.Selection(
        [
            ("none", "None"),
            ("upper", "UPPERCASE"),
            ("title", "Title Case"),
            ("date", "Date dd/mm/yyyy"),
            ("default_dash", 'Empty -> "-"'),
        ],
        default="none",
    )
    width = fields.Integer(help="Percent of the table width, 0 means auto.")
    align = fields.Selection(
        [("left", "Left"), ("center", "Center"), ("right", "Right")], default="left"
    )

    @api.onchange("field_id")
    def _onchange_field_id_label(self):
        for line in self:
            if not line.label and line.field_id:
                line.label = (line.field_id.field_description or line.field_id.name or "").upper()


class PdfReportLayoutSort(models.Model):
    _name = "zups.pdf.report.layout.sort"
    _inherit = "zups.pdf.report.layout.line.mixin"
    _description = "SQL PDF Report Layout Sort"

    direction = fields.Selection([("asc", "Ascending"), ("desc", "Descending")], default="asc")
