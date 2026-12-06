# -*- coding: utf-8 -*-

from odoo import fields, models

from odoo.addons.l10n_pa_edi.models.hka_combinations import (
    HKA_FORMA_PAGO_SELECTION,
    HKA_MERGE_STRATEGY_DEFAULT,
    HKA_MERGE_STRATEGY_SELECTION,
)


class ResCompany(models.Model):
    _inherit = "res.company"

    dgi_codigo_sucursal_emisor = fields.Char(
        string="Código Sucursal Emisor",
        help="Default branch code for DGI Panama (0000=Main, 0001+=Branch). "
        "Journals keep their own sucursal / punto pair; this is only a company default.",
        size=4,
    )

    hka_api_url = fields.Char(
        string="HKA API URL",
        help="The Factory HKA API endpoint URL. No default: pick the demo "
        "(https://demointegracion.thefactoryhka.com.pa) or the production "
        "endpoint explicitly so a new company never invoices against the "
        "wrong environment.",
    )
    hka_usuario = fields.Char(
        string="HKA Usuario",
        groups="base.group_system",
        copy=False,
        help="HKA API username/user token",
    )
    hka_clave = fields.Char(
        string="HKA Clave",
        groups="base.group_system",
        copy=False,
        help="HKA API password",
    )
    hka_timeout = fields.Integer(
        string="API Timeout (seconds)",
        default=30,
    )
    hka_verify_ssl = fields.Boolean(
        string="Verify SSL",
        default=True,
    )
    hka_merge_same_dgi_code = fields.Boolean(
        string="Merge DGI Lines",
        default=True,
        help="Default for new invoices: merge invoice lines into fewer "
        "e-factura lines, grouped as chosen in Merge Strategy. A merged line is "
        "sent as quantity 1 with the net total as unit price.",
    )
    hka_merge_strategy = fields.Selection(
        HKA_MERGE_STRATEGY_SELECTION,
        string="Merge Strategy",
        default=HKA_MERGE_STRATEGY_DEFAULT,
        required=True,
        help="Default for new invoices: which lines are merged into one "
        "e-factura line when line merging is on. A merged line is always sent "
        "as quantity 1 with the net total as unit price. The two 'any unit' "
        "strategies send merged lines with the generic unit.",
    )
    hka_rename_merged_lines = fields.Boolean(
        string="Rename Merged Lines",
        help="Default for new invoices: let the user replace the text of each "
        "merged e-factura line, which is otherwise the names of its invoice "
        "lines, in the DGI Lines tab of the invoice.",
    )
    hka_generic_uom_id = fields.Many2one(
        "dgi.code.mapping",
        string="Generic Unit for Merged Lines",
        domain=[("mapping_type", "=", "unit_of_measure")],
        help="DGI unit sent on lines merged with an 'any unit' strategy. "
        "Empty: und (Unidad).",
    )
    hka_forma_pago = fields.Selection(
        HKA_FORMA_PAGO_SELECTION,
        string="Default Payment Method",
        default="01",
        help="Default DGI payment method for new invoices. Credit (01) means "
        "the sale is on account; plazos come from the payment term.",
    )
    dgi_send_mode = fields.Selection(
        [
            ("auto", "Automatically when the invoice is confirmed"),
            ("manual", "Manually with the Send to DGI button"),
        ],
        string="Send Invoices to DGI",
        default="auto",
        required=True,
        help="Automatically: every confirmed invoice of a DGI journal is queued "
        "and sent by the electronic invoicing cron. Manually: confirmed invoices "
        "wait until a user clicks Send to DGI on the invoice. Changing this "
        "only affects invoices confirmed afterwards.",
    )
    hka_auth_token = fields.Char(
        string="HKA Auth Token",
        groups="base.group_system",
        copy=False,
    )
    hka_auth_token_expiry = fields.Char(
        string="HKA Auth Token Expiry",
        groups="base.group_system",
        copy=False,
    )
