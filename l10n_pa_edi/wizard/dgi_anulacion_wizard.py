# -*- coding: utf-8 -*-

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.mail import html2plaintext


class DgiAnulacionWizard(models.TransientModel):
    """Wizard for canceling invoices sent to DGI"""

    _name = "dgi.anulacion.wizard"
    _description = "DGI Cancellation Wizard"

    move_id = fields.Many2one(
        "account.move",
        string="Invoice",
        required=True,
        readonly=True,
    )

    motivo_anulacion = fields.Text(
        string="Cancellation Reason",
        required=True,
        help="Reason for canceling this invoice (minimum 20 characters, maximum 500 characters)",
    )

    # Document data fields (readonly, for display)
    codigo_sucursal_emisor = fields.Char(
        string="Branch Code",
        readonly=True,
    )
    numero_documento_fiscal = fields.Char(
        string="Document Number",
        readonly=True,
    )
    punto_facturacion_fiscal = fields.Char(
        string="Fiscal Point",
        readonly=True,
    )
    tipo_documento = fields.Char(
        string="Document Type",
        readonly=True,
    )
    tipo_emision = fields.Char(
        string="Emission Type",
        readonly=True,
    )

    anulacion_unanswered = fields.Boolean(
        string="Earlier Request Unanswered",
        compute="_compute_anulacion_unanswered",
    )
    confirmed_in_dgi = fields.Boolean(
        string="DGI already shows this invoice as canceled",
        help="An earlier cancellation request got no answer from HKA. Tick "
        "this only after checking in the HKA portal that the document is "
        "canceled: Odoo then cancels the invoice without calling HKA again.",
    )

    @api.depends("move_id")
    def _compute_anulacion_unanswered(self):
        for wizard in self:
            move = wizard.move_id
            wizard.anulacion_unanswered = bool(
                move
                and not move._dgi_anulacion_receipt()
                and move._dgi_anulacion_unanswered()
            )

    @api.constrains("motivo_anulacion")
    def _check_motivo_anulacion_length(self):
        """Validate motivoAnulacion length according to API requirements"""
        for record in self:
            if not record.motivo_anulacion:
                continue
            motivo_clean = record.motivo_anulacion.strip()
            motivo_length = len(motivo_clean)

            if motivo_length < 20:
                raise ValidationError(
                    _(
                        "Cancellation reason must be at least 20 characters long. Current length: %d characters."
                    )
                    % motivo_length
                )

            if motivo_length > 500:
                raise ValidationError(
                    _(
                        "Cancellation reason must not exceed 500 characters. Current length: %d characters."
                    )
                    % motivo_length
                )

    @api.model
    def default_get(self, fields_list):
        """Set default values from the invoice"""
        res = super().default_get(fields_list)
        active_id = self.env.context.get("active_id")
        if active_id:
            move = self.env["account.move"].browse(active_id)
            res["move_id"] = move.id
            res["codigo_sucursal_emisor"] = (
                move.journal_id.dgi_codigo_sucursal_emisor or ""
            )
            res["numero_documento_fiscal"] = move.name or ""
            res["punto_facturacion_fiscal"] = (
                move.journal_id.dgi_punto_facturacion_fiscal or "001"
            )
            res["tipo_documento"] = move.hka_tipo_documento or "01"
            res["tipo_emision"] = move.hka_tipo_emision or "01"
        return res

    def action_anular(self):
        """Store the motivo, mark the HKA EDI document to cancel, then process it."""
        self.ensure_one()
        if not self.env.user.has_group("account.group_account_manager"):
            raise AccessError(_("Only accounting managers can cancel invoices in DGI."))

        move = self.move_id
        move.check_access("write")

        if not move.dgi_sent:
            raise UserError(_("This invoice has not been sent to DGI yet."))

        if not move.dgi_cufe:
            raise UserError(
                _(
                    "Cannot cancel invoice: CUFE not available. The invoice may not have been successfully sent to DGI."
                )
            )

        # Nothing is sent to HKA again when it already accepted the anulación.
        already_canceled_in_dgi = bool(move._dgi_anulacion_receipt())
        confirm_from_portal = self.confirmed_in_dgi and not already_canceled_in_dgi
        if confirm_from_portal:
            unanswered = move._dgi_anulacion_unanswered()
            if not unanswered:
                raise UserError(
                    _(
                        "There is no unanswered cancellation request for this "
                        "invoice, so the cancellation has to be sent to DGI."
                    )
                )
            already_canceled_in_dgi = True
        window_error = move._dgi_anulacion_window_error()
        if window_error and not already_canceled_in_dgi:
            raise UserError(window_error)

        if not self.motivo_anulacion:
            raise UserError(_("Please provide a cancellation reason."))

        motivo_anulacion_clean = (self.motivo_anulacion or "").strip()
        motivo_length = len(motivo_anulacion_clean)

        if motivo_length < 20:
            raise UserError(
                _(
                    "Cancellation reason must be at least 20 characters long. Current length: %d characters."
                )
                % motivo_length
            )

        if motivo_length > 500:
            raise UserError(
                _(
                    "Cancellation reason must not exceed 500 characters. Current length: %d characters."
                )
                % motivo_length
            )

        # Before HKA is called: a DGI anulación cannot be undone.
        move._dgi_check_odoo_can_cancel()

        move.write({"hka_motivo_anulacion": motivo_anulacion_clean})

        if confirm_from_portal:
            # Recorded as the receipt the cancel flow finishes from. It lives
            # in this transaction: if Odoo fails to cancel, it is gone too.
            self.env["hka.api.log"].log_api_call(
                api_method="anular",
                request_data={
                    "motivoAnulacion": motivo_anulacion_clean,
                    "unansweredLogId": unanswered.id,
                },
                response_data={
                    "resultado": "confirmed in the HKA portal",
                    "confirmedBy": self.env.user.name,
                },
                status="success",
                move_id=move.id,
                auto_commit=False,
            )
            move.message_post(
                body=_(
                    "%(user)s confirmed from the HKA portal that DGI canceled "
                    "this invoice (unanswered request: HKA API log #%(log)s)."
                )
                % {"user": self.env.user.name, "log": unanswered.id},
                message_type="notification",
            )

        edi_docs = move._l10n_pa_hka_edi_documents().filtered(
            lambda doc: doc.state == "sent"
        )
        if not edi_docs:
            raise UserError(_("This invoice has no HKA electronic document to cancel."))

        edi_docs.write({"state": "to_cancel", "error": False, "blocking_level": False})
        move.action_process_edi_web_services(with_commit=False)
        move.invalidate_recordset([
            "dgi_status",
            "dgi_error_message",
            "edi_state",
            "edi_error_message",
            "state",
        ])
        if not move._dgi_status_is("anulado"):
            error_message = html2plaintext(
                move.edi_error_message or move.dgi_error_message or _("Unknown error")
            )
            raise UserError(
                _(
                    "Failed to cancel the invoice in DGI: %s. "
                    "The invoice was not canceled in Odoo."
                )
                % error_message
            )

        move.message_post(
            body=_("Invoice successfully canceled in DGI. Reason: %s")
            % self.motivo_anulacion,
            message_type="notification",
        )
        return True
