# -*- coding: utf-8 -*-
{
    "name": "Panama - Electronic Invoicing",
    "version": "18.0.1.6.0",
    "category": "Accounting/Localizations/EDI",
    "summary": "Panama Electronic Invoicing with HKA API",
    "description": """
Panama Electronic Invoicing - HKA Integration
==============================================
This module implements electronic invoicing for Panama using The Factory HKA API.

Features:
---------
* RUC validation with DGI (ConsultaRucDv endpoint)
* Electronic invoice sending (Enviar endpoint)
* Customer management with DGI fields
* Invoice preparation according to DGI requirements
* Integration with l10n_pa_location for addresses
* Sale down payments are deducted automatically when the Sales app is installed

API Documentation: https://felwiki.thefactoryhka.com.pa/
    """,
    "author": "STARK LABS",
    "website": "https://www.starklabspanama.com",
    "depends": [
        "account",
        "account_edi",
        "l10n_pa",
        "l10n_pa_location",
        "l10n_pa_dgi_code_mapping",
    ],
    "assets": {
        "web.assets_backend": [
            "l10n_pa_edi/static/src/js/hka_filtered_selection.js",
            "l10n_pa_edi/static/src/scss/hka_api_log_backend.scss",
        ],
        "web.assets_web_dark": [
            "l10n_pa_edi/static/src/scss/hka_api_log_backend.dark.scss",
        ],
    },
    "data": [
        "security/hka_api_log_security.xml",
        "security/ir.model.access.csv",
        "data/account_edi_format.xml",
        "data/account_tax_isc.xml",
        "data/dgi_auto_map.xml",
        "views/res_config_settings_views.xml",
        "views/res_partner_views.xml",
        "views/account_journal_views.xml",
        "views/account_tax_views.xml",
        "views/account_move_views.xml",
        "views/dgi_anulacion_wizard_views.xml",
        "views/dgi_items_preview_templates.xml",
        "views/hka_api_log_views.xml",
    ],
    "external_dependencies": {
        "python": ["requests"],
    },
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
    "auto_install": False,
    "license": "LGPL-3",
}
