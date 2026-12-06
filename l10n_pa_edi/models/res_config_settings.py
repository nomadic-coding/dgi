# -*- coding: utf-8 -*-

from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    hka_api_url = fields.Char(
        related="company_id.hka_api_url",
        readonly=False,
    )
    hka_usuario = fields.Char(
        related="company_id.hka_usuario",
        readonly=False,
    )
    hka_clave = fields.Char(
        related="company_id.hka_clave",
        readonly=False,
    )
    hka_timeout = fields.Integer(
        related="company_id.hka_timeout",
        readonly=False,
    )
    hka_verify_ssl = fields.Boolean(
        related="company_id.hka_verify_ssl",
        readonly=False,
    )
    hka_merge_same_dgi_code = fields.Boolean(
        related="company_id.hka_merge_same_dgi_code",
        readonly=False,
    )
    hka_merge_strategy = fields.Selection(
        related="company_id.hka_merge_strategy",
        readonly=False,
        required=True,
    )
    hka_rename_merged_lines = fields.Boolean(
        related="company_id.hka_rename_merged_lines",
        readonly=False,
    )
    hka_generic_uom_id = fields.Many2one(
        related="company_id.hka_generic_uom_id",
        readonly=False,
    )
    dgi_send_mode = fields.Selection(
        related="company_id.dgi_send_mode",
        readonly=False,
        required=True,
    )
    hka_forma_pago = fields.Selection(
        related="company_id.hka_forma_pago",
        readonly=False,
    )
