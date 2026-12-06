# -*- coding: utf-8 -*-

from unittest.mock import patch

from odoo.tests import tagged

from .common import FIXTURE_CUFE_66, L10nPaEdiTestCommon

HKA_OK = {
    "success": True,
    "status": "procesado",
    "error_message": False,
    "dgi_cufe": "CUFE-MANUAL",
    "dgi_qr": "QR-MANUAL",
    "dgi_fecha_recepcion": "2026-03-15T12:00:00-05:00",
    "dgi_protocolo_autorizacion": "PROT-MANUAL",
    "codigo": "200",
    "mensaje": "OK",
}
HKA_FAIL = {
    "success": False,
    "status": "Error: 500",
    "error_message": "HKA is down",
    "dgi_cufe": False,
}


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiSendMode(L10nPaEdiTestCommon):
    def _patch_hka(self, result):
        return (
            patch.object(
                type(self.env["l10n_pa_edi.hka_api"]), "enviar", return_value=result
            ),
            patch.object(
                type(self.env["hka.api.log"]), "log_api_call", return_value=None
            ),
        )

    def test_default_mode_is_automatic(self):
        self.assertEqual(self.company.dgi_send_mode, "auto")
        invoice = self._create_dgi_invoice()
        self.assertFalse(invoice._l10n_pa_hka_edi_documents().dgi_manual_send)
        self.assertFalse(invoice.dgi_manual_send_pending)
        self.assertTrue(invoice.edi_web_services_to_process)

    def test_manual_mode_holds_the_invoice(self):
        self.company.dgi_send_mode = "manual"
        invoice = self._create_dgi_invoice()
        document = invoice._l10n_pa_hka_edi_documents()

        self.assertEqual(invoice.state, "posted")
        self.assertEqual(document.state, "to_send")
        self.assertTrue(document.dgi_manual_send)
        self.assertTrue(invoice.dgi_manual_send_pending)
        self.assertFalse(
            invoice.edi_web_services_to_process,
            "Process now must not be offered for a held invoice",
        )

        enviar, log = self._patch_hka(HKA_OK)
        with enviar as enviar_mock, log:
            # What the cron and Process now run.
            document._process_documents_web_services(with_commit=False)
            invoice.action_process_edi_web_services(with_commit=False)
        enviar_mock.assert_not_called()
        self.assertFalse(invoice.dgi_sent)
        self.assertEqual(document.state, "to_send")

    def test_manual_mode_button_sends(self):
        self.company.dgi_send_mode = "manual"
        invoice = self._create_dgi_invoice()

        enviar, log = self._patch_hka(HKA_OK)
        with enviar as enviar_mock, log:
            invoice.action_send_to_dgi()
        enviar_mock.assert_called_once()

        self.assertTrue(invoice.dgi_sent)
        self.assertEqual(invoice.dgi_cufe, "CUFE-MANUAL")
        self.assertEqual(invoice.edi_state, "sent")
        self.assertFalse(invoice.dgi_manual_send_pending)

    def test_manual_mode_applies_to_credit_notes(self):
        invoice = self._create_dgi_invoice()
        self._mark_dgi_sent(invoice, dgi_cufe=FIXTURE_CUFE_66)
        self.company.dgi_send_mode = "manual"
        credit_note = self._create_dgi_invoice(
            invoice_date="2026-03-20",
            move_type="out_refund",
            reversed_entry=invoice,
        )
        self.assertTrue(credit_note.dgi_manual_send_pending)

        enviar, log = self._patch_hka(HKA_OK)
        with enviar as enviar_mock, log:
            credit_note.action_process_edi_web_services(with_commit=False)
            enviar_mock.assert_not_called()
            credit_note.action_send_to_dgi()
        enviar_mock.assert_called_once()
        self.assertTrue(credit_note.dgi_sent)

    def test_not_sent_filter_finds_held_invoices(self):
        self.company.dgi_send_mode = "manual"
        held = self._create_dgi_invoice()
        sent = self._create_dgi_invoice()
        self._mark_dgi_sent(sent, dgi_cufe="CUFE-FILTER")
        view = self.env.ref("l10n_pa_edi.view_account_invoice_filter_dgi")
        self.assertIn("dgi_not_sent", view.arch)
        found = self.env["account.move"].search([
            ("state", "=", "posted"),
            ("dgi_sent", "=", False),
            ("move_type", "in", ("out_invoice", "out_refund")),
            ("journal_id.use_dgi_electronic_invoicing", "=", True),
            ("id", "in", (held | sent).ids),
        ])
        self.assertEqual(found, held)

    def test_failed_manual_send_can_be_retried(self):
        self.company.dgi_send_mode = "manual"
        invoice = self._create_dgi_invoice()
        document = invoice._l10n_pa_hka_edi_documents()

        enviar, log = self._patch_hka(HKA_FAIL)
        with enviar, log:
            invoice.action_send_to_dgi()
        self.assertFalse(invoice.dgi_sent)
        self.assertEqual(document.blocking_level, "error")
        self.assertFalse(invoice.dgi_manual_send_pending)

        enviar, log = self._patch_hka(HKA_OK)
        with enviar as enviar_mock, log:
            invoice.action_retry_edi_documents_error()
        enviar_mock.assert_called_once()
        self.assertTrue(invoice.dgi_sent)

    def test_switching_mode_only_affects_new_invoices(self):
        self.company.dgi_send_mode = "manual"
        held = self._create_dgi_invoice()
        self.company.dgi_send_mode = "auto"
        queued = self._create_dgi_invoice()

        self.assertTrue(held.dgi_manual_send_pending)
        self.assertFalse(queued.dgi_manual_send_pending)

        self.company.dgi_send_mode = "manual"
        self.assertFalse(queued.dgi_manual_send_pending)

    def test_reset_to_draft_and_repost_follows_current_mode(self):
        self.company.dgi_send_mode = "manual"
        invoice = self._create_dgi_invoice()
        invoice.button_draft()
        self.assertFalse(invoice.dgi_manual_send_pending)

        self.company.dgi_send_mode = "auto"
        invoice.action_post()
        self.assertFalse(invoice.dgi_manual_send_pending)
        self.assertTrue(invoice.edi_web_services_to_process)
