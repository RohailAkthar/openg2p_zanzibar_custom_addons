========================
ZUPS SQL PDF Reports
========================

Grouped, paginated PDF reports built on top of a ``bi.sql.view`` (module
``bi_sql_editor``). Each group (for example each shehia) starts on a new page
with its own heading, "Page X of Y" numbering and total. Large reports are
generated in the background with ``queue_job`` (one job per chunk of about 2000
rows, then a merge job).

Prerequisites
=============

1. wkhtmltopdf 0.12.6 with patched Qt must be installed (on macOS use the
   ``.pkg`` from wkhtmltopdf.org). Without it rendering fails with
   "Unable to find Wkhtmltopdf".
2. queue_job must run as a server-wide module. In ``odoo.conf``::

       server_wide_modules = base,web,queue_job

       [queue_job]
       channels = root:1

   (or start with ``--load=base,web,queue_job``). Restart and check the log
   for the ``queue_job.jobrunner`` startup line.
3. Set the system parameter ``report.url`` (Settings > Technical > System
   Parameters) to ``http://127.0.0.1:8069`` (adapt the port), so wkhtmltopdf
   can load the report CSS inside background jobs.
4. With workers, each chunk job must finish within ``limit_time_real``. Lower
   the system parameter ``zups_sql_pdf_report.chunk_rows`` if needed.

Other system parameters: ``zups_sql_pdf_report.sync_max_rows`` (default 3000,
above it only background generation is possible) and
``zups_sql_pdf_report.retention_days`` (default 7, exports older than this are
deleted by a daily cron).

Notes: row ids of a bi_sql_editor view are not stable, so the report never
orders or paginates by id. Do not use ``--`` comments in the SQL of the view.
The module relies on whatever record rule the ``bi.sql.view`` creates
(``domain_force``); there is no separate island restriction.

Setup: "ZUPS Pensioner list by shehia"
======================================

1. Install the module and add your user to *SQL PDF Reports / Manager*.
2. Check that the bi.sql.view ``zups_pensioner_list`` is in state "SQL View and
   Model Created" (or later). Its model is ``x_bi_sql_view.zups_pensioner_list``.
3. Dashboards > Configuration > PDF Report Layouts > New. Name it
   "ZUPS Pensioner list by shehia" and pick the SQL view. The default titles
   are pre-filled.
4. Grouping tab: ``x_region_name`` "REGION", ``x_district_name`` "DISTRICT",
   ``x_shehia_name`` "SHEHIA".
5. Columns tab (with S/N on):

   - ``x_pensioner_id`` "PENSIONER ID"
   - ``x_pensioner_name`` "NAME OF ELDER"
   - ``x_zanzibar_id`` "ZANZIBAR ID"
   - ``x_age`` "AGE" (align center)
   - ``x_gender`` "GENDER"
   - ``x_nominee_name`` "NEXT OF KIN" (transform: Empty -> "-")

6. Sorting tab: ``x_pensioner_name`` ascending. Save, then click Print.

Filtering uses the domain widget in the Print dialog, for example
``x_shehia_name = Chamboni`` or ``x_month = 2026-10``. Use "Print PDF" for up to
3000 rows, otherwise "Generate in background" and download the result from
SQL Reports > My PDF Exports.
