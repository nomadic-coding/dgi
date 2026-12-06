# -*- coding: utf-8 -*-

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

HKA_ITEM_TEXT_MIN = 2
HKA_ITEM_TEXT_MAX = 500


class AccountMoveDgiLine(models.Model):
    """One e-factura line of an invoice, as it will be sent to DGI.

    Kept only for invoices with "Rename Merged Lines" on, so the user can
    replace the joined line names of a merged line with a text of their own.
    The rows are rebuilt from the payload builder each time the invoice is
    saved; a custom text follows its merge group through ``group_key``.
    """

    _name = "account.move.dgi.line"
    _description = "DGI Line of an Invoice"
    _order = "move_id, sequence, id"

    move_id = fields.Many2one(
        "account.move",
        string="Invoice",
        required=True,
        ondelete="cascade",
        index=True,
    )
    company_id = fields.Many2one(
        related="move_id.company_id", store=True, index=True
    )
    currency_id = fields.Many2one(related="move_id.currency_id")
    sequence = fields.Integer(string="#", default=1)
    group_key = fields.Char(
        string="Merge Group",
        readonly=True,
        help="Identifies the merged line this text belongs to. Empty for a "
        "line that is not merged.",
    )
    is_merged = fields.Boolean(string="Merged", readonly=True)
    default_text = fields.Text(
        string="Line Names",
        readonly=True,
        help="Text sent when no text is entered: the names of the invoice "
        "lines behind this DGI line.",
    )
    custom_text = fields.Text(string="Custom Text")
    text = fields.Text(
        string="Text Sent to DGI",
        compute="_compute_text",
        inverse="_inverse_text",
        help="Description of this line on the e-factura. Editable on merged "
        "lines; clear it to go back to the invoice line names.",
    )
    is_renamed = fields.Boolean(compute="_compute_text")
    quantity = fields.Char(string="Quantity", readonly=True)
    uom = fields.Char(string="Unit", readonly=True)
    amount_net = fields.Monetary(string="Net", readonly=True)
    itbms_rate = fields.Char(string="ITBMS %", readonly=True)
    amount_itbms = fields.Monetary(string="ITBMS", readonly=True)
    amount_total = fields.Monetary(string="Total", readonly=True)

    @api.depends("custom_text", "default_text", "is_merged")
    def _compute_text(self):
        for line in self:
            custom = line.is_merged and (line.custom_text or "").strip()
            line.text = custom or line.default_text
            line.is_renamed = bool(custom)

    def _inverse_text(self):
        for line in self:
            text = (line.text or "").strip()
            if not line.is_merged:
                continue
            if not text or text == (line.default_text or "").strip():
                line.custom_text = False
            else:
                line.custom_text = text

    @api.constrains("custom_text")
    def _check_custom_text(self):
        for line in self:
            text = (line.custom_text or "").strip()
            if text and not HKA_ITEM_TEXT_MIN <= len(text) <= HKA_ITEM_TEXT_MAX:
                raise ValidationError(
                    _(
                        "The text of a DGI line must have between %(min)s and "
                        "%(max)s characters. Current length: %(length)s."
                    )
                    % {
                        "min": HKA_ITEM_TEXT_MIN,
                        "max": HKA_ITEM_TEXT_MAX,
                        "length": len(text),
                    }
                )

    def write(self, vals):
        if {"custom_text", "text"} & set(vals) and any(
            line.move_id.dgi_sent for line in self
        ):
            raise UserError(
                _("DGI settings cannot be changed after the invoice is sent.")
            )
        return super().write(vals)
