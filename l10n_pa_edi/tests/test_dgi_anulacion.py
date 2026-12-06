# -*- coding: utf-8 -*-

from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import L10nPaEdiTestCommon


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiAnulacion(L10nPaEdiTestCommon):
    def _sent_invoice(self, invoice_date=None):
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            invoice_date=invoice_date or fields.Date.today(),
        )
        self._mark_dgi_sent(invoice, dgi_cufe="TEST-CUFE-ANULAR")
        return invoice

    def _wizard(self, invoice):
        return self.env["dgi.anulacion.wizard"].with_context(active_id=invoice.id).create({
            "motivo_anulacion": "Error en los datos de la factura enviada",
        })

    def test_anular_calls_hka_before_odoo_cancel(self):
        invoice = self._sent_invoice()
        wizard = self._wizard(invoice)
        order = []

        def anular(*args, **kwargs):
            order.append("hka")
            self.assertEqual(invoice.state, "posted")
            return {
                "success": True,
                "status": "Anulado",
                "error_message": False,
                "codigo": "200",
                "mensaje": "OK",
            }

        def button_cancel(*args, **kwargs):
            order.append("odoo")
            return True

        with patch.object(
            type(self.env["l10n_pa_edi.hka_api"]),
            "anular",
            side_effect=anular,
        ), patch.object(
            type(invoice),
            "button_cancel",
            side_effect=button_cancel,
        ), patch.object(
            type(self.env["hka.api.log"]),
            "log_api_call",
            return_value=None,
        ):
            wizard.action_anular()

        # The Odoo cancel is tried first in a rolled-back savepoint, then HKA
        # is called, then Odoo cancels for real.
        self.assertEqual(order, ["odoo", "hka", "odoo"])
        self.assertEqual(invoice.dgi_status, "anulado")

    def test_anular_hka_failure_leaves_invoice_posted(self):
        invoice = self._sent_invoice()
        wizard = self._wizard(invoice)

        with patch.object(
            type(self.env["l10n_pa_edi.hka_api"]),
            "anular",
            return_value={
                "success": False,
                "status": "Error: 400",
                "error_message": "Code: 400, Message: Already processed",
                "codigo": "400",
                "mensaje": "Already processed",
            },
        ), patch.object(
            type(self.env["hka.api.log"]),
            "log_api_call",
            return_value=None,
        ):
            with self.assertRaises(UserError) as error:
                wizard.action_anular()

        self.assertIn("was not canceled in Odoo", str(error.exception))
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice.dgi_status, "procesado")

    def test_force_dgi_cancel_context_does_not_bypass_wizard(self):
        invoice = self._sent_invoice()
        with self.assertRaises(UserError):
            invoice.with_context(force_dgi_cancel=True).button_cancel()
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice.dgi_status, "procesado")

    def test_force_cancel_button_blocked_while_procesado(self):
        invoice = self._sent_invoice()
        with self.assertRaises(UserError) as error:
            invoice.button_force_cancel()
        self.assertIn("processed in DGI", str(error.exception))
        self.assertEqual(invoice.state, "posted")

    def test_anular_numeric_codigo_200_marks_anulado(self):
        invoice = self._sent_invoice()
        wizard = self._wizard(invoice)

        def button_cancel(*args, **kwargs):
            return True

        with patch.object(
            type(self.env["l10n_pa_edi.hka_api"]),
            "_make_request",
            return_value=(200, {
                "codigo": 200,
                "resultado": "Anulado",
                "mensaje": "OK",
            }),
        ), patch.object(
            type(invoice),
            "button_cancel",
            side_effect=button_cancel,
        ), patch.object(
            type(self.env["hka.api.log"]),
            "log_api_call",
            return_value=None,
        ):
            wizard.action_anular()

        self.assertEqual(invoice.dgi_status, "anulado")

    def test_anular_rejected_after_182_hours(self):
        invoice = self._sent_invoice(invoice_date="2026-03-15")
        wizard = self._wizard(invoice)
        with self.assertRaises(UserError) as error:
            wizard.action_anular()
        self.assertIn("182", str(error.exception))
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice.dgi_status, "procesado")

    def test_anular_stops_before_hka_when_odoo_cannot_cancel(self):
        """A lock date would make Odoo refuse the cancel after DGI accepted it."""
        invoice = self._sent_invoice()
        wizard = self._wizard(invoice)
        self.company.fiscalyear_lock_date = fields.Date.today()

        with patch.object(
            type(self.env["l10n_pa_edi.hka_api"]), "anular"
        ) as anular:
            with self.assertRaises(UserError) as error:
                wizard.action_anular()

        anular.assert_not_called()
        self.assertIn("nothing was sent to DGI", str(error.exception))
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice.dgi_status, "procesado")
        self.assertEqual(invoice.edi_state, "sent")

    def test_dry_run_leaves_the_invoice_untouched(self):
        invoice = self._sent_invoice()
        invoice._dgi_check_odoo_can_cancel()
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice.dgi_status, "procesado")
        self.assertEqual(invoice.edi_state, "sent")
        self.assertTrue(invoice.dgi_sent)

    def test_anular_finishes_from_receipt_without_calling_hka_again(self):
        """HKA accepted the anulación, the Odoo transaction was lost."""
        invoice = self._sent_invoice(invoice_date="2026-03-15")
        self.env["hka.api.log"].log_api_call(
            api_method="anular",
            request_data={"motivoAnulacion": "x" * 20},
            response_data={"codigo": "200", "resultado": "Anulado"},
            status="success",
            move_id=invoice.id,
        )
        self.assertTrue(invoice._dgi_anulacion_receipt())
        wizard = self._wizard(invoice)

        with patch.object(
            type(self.env["l10n_pa_edi.hka_api"]), "anular"
        ) as anular:
            # Past the 182-hour window: irrelevant, DGI already canceled it.
            wizard.action_anular()

        anular.assert_not_called()
        self.assertEqual(invoice.dgi_status, "anulado")
        self.assertEqual(invoice.state, "cancel")
        self.assertEqual(invoice.edi_state, "cancelled")
