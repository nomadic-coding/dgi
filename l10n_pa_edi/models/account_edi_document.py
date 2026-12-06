# -*- coding: utf-8 -*-

from odoo import fields, models


class AccountEdiDocument(models.Model):
    _inherit = "account.edi.document"

    dgi_manual_send = fields.Boolean(
        string="Wait for Manual Send to DGI",
        copy=False,
        help="Set when the invoice was confirmed while the company sends to DGI "
        "manually. The cron and Process now skip the document until a user "
        "clicks Send to DGI on the invoice.",
    )

    def _dgi_is_waiting_manual_send(self):
        self.ensure_one()
        return (
            self.dgi_manual_send
            and self.state == "to_send"
            and self.edi_format_id.code == "pa_dgi_hka"
        )

    def _prepare_jobs(self):
        """Keep documents that wait for a manual send out of every EDI run."""
        to_process = self.filtered(lambda doc: not doc._dgi_is_waiting_manual_send())
        return super(AccountEdiDocument, to_process)._prepare_jobs()

    def _filter_edi_attachments_for_mailing(self):
        """HKA JSON is an API payload, not a customer e-factura file."""
        self.ensure_one()
        if self.edi_format_id.code == "pa_dgi_hka":
            return {}
        return super()._filter_edi_attachments_for_mailing()
