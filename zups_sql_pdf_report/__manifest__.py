{
    "name": "ZUPS SQL PDF Reports",
    "summary": "Grouped, paginated PDF reports on top of BI SQL Editor views",
    "version": "17.0.1.0.0",
    "category": "Reporting",
    "license": "AGPL-3",
    "depends": ["base", "mail", "web", "bi_sql_editor", "queue_job", "account"],
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "data/paperformat.xml",
        "data/ir_config_parameter.xml",
        "data/ir_cron.xml",
        "report/report_actions.xml",
        "report/report_templates.xml",
        "wizards/pdf_report_wizard_views.xml",
        "views/pdf_report_layout_views.xml",
        "views/pdf_report_job_views.xml",
        "views/menus.xml",
        "data/hide_spreadsheet_dashboards.xml",
    ],
    "assets": {
        "web.report_assets_common": [
            "zups_sql_pdf_report/static/src/scss/zups_pdf_report.scss",
        ],
    },
    "installable": True,
    "application": False,
}
