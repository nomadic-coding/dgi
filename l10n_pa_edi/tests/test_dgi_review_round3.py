# -*- coding: utf-8 -*-

from unittest.mock import patch

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import Form, tagged

from odoo.addons.l10n_pa_edi.models.hka_api import HkaReplyLostError

from .common import L10nPaEdiTestCommon

ACCEPTED = {
    "codigo": "200",
    "resultado": "Procesado",
    "mensaje": "Autorizado",
    "cufe": "D" * 66,
}
DUPLICATE = {"codigo": "102", "resultado": "error", "mensaje": "duplicado", "cufe": "X"}


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiHeldByHka(L10nPaEdiTestCommon):
    """HKA holds, or may hold, a document Odoo has no CUFE for."""

    def _log_enviar(self, invoice, status, response=None, payload=None):
        Log = self.env["hka.api.log"]
        payload = payload or invoice._prepare_dgi_document_data()
        return Log.browse(Log.log_api_call(
            api_method="enviar",
            request_data=payload,
            response_data=response,
            status=status,
            move_id=invoice.id,
            document_key=Log._document_key_from_payload(payload),
            dgi_cufe=(response or {}).get("cufe") if status == "success" else None,
        ))

    def test_accepted_send_blocks_reset_and_cancel(self):
        invoice = self._create_dgi_invoice()
        log = self._log_enviar(invoice, "success", ACCEPTED)
        with self.assertRaises(UserError) as error:
            invoice.button_draft()
        self.assertIn("#%s" % log.id, str(error.exception))
        with self.assertRaises(UserError):
            invoice.button_cancel()
        self.assertEqual(invoice.state, "posted")

    def test_unanswered_send_blocks_reset_until_hka_answers(self):
        invoice = self._create_dgi_invoice()
        self._log_enviar(invoice, "pending")
        with self.assertRaises(UserError):
            invoice.button_draft()
        # HKA then rejected the document: it does not hold it.
        self._log_enviar(invoice, "error", {"codigo": "109", "mensaje": "inválido"})
        invoice.button_draft()
        self.assertEqual(invoice.state, "draft")

    def test_never_sent_invoice_can_be_reset(self):
        invoice = self._create_dgi_invoice()
        invoice.button_draft()
        self.assertEqual(invoice.state, "draft")

    def test_receipt_of_another_document_version_is_not_adopted(self):
        """Same number and total, other content: not the document HKA holds."""
        invoice = self._create_dgi_invoice()
        payload = invoice._prepare_dgi_document_data()
        payload["documento"]["listaItems"][0]["descripcion"] = "Otra versión"
        self._log_enviar(invoice, "success", ACCEPTED, payload=payload)
        api = self.env["l10n_pa_edi.hka_api"]
        with patch.object(type(api), "_make_request", return_value=(200, DUPLICATE)):
            invoice.action_process_edi_web_services(with_commit=False)
        self.assertFalse(invoice.dgi_cufe)
        self.assertEqual(invoice.edi_state, "to_send")

    def test_http_error_body_is_kept(self):
        api = self.env["l10n_pa_edi.hka_api"]
        rejected = type("Resp", (), {})()
        rejected.status_code = 400
        rejected.content = b'{"mensaje": "El campo ruc es requerido"}'
        rejected.text = rejected.content.decode()
        with patch.object(type(api), "_get_access_token", return_value="token"):
            with patch.object(type(api), "_http_request", return_value=rejected):
                with self.assertRaises(UserError) as error:
                    api._make_request("api/Enviar", data={}, company=self.company)
        self.assertNotIsInstance(error.exception, HkaReplyLostError)
        self.assertIn("El campo ruc es requerido", str(error.exception))


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiLinesRound3(L10nPaEdiTestCommon):
    def _lines(self, count, price, **vals):
        return [
            {**self._default_invoice_line_vals(), "name": "L%s" % index, "price_unit": price, **vals}
            for index in range(count)
        ]

    def test_split_pieces_have_their_own_text(self):
        """4 x 0.03: one row would carry 0.01 ITBMS, the books say 0.00.
        The group is cut into two rows of two lines; each is renamed apart."""
        invoice = self._create_dgi_invoice(
            post=False,
            line_vals=self._lines(4, 0.03),
            extra_vals={"hka_rename_merged_lines": True},
        )
        rows = invoice.dgi_line_ids.sorted("sequence")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(rows.mapped("is_merged")))
        self.assertEqual(len(set(rows.mapped("group_key"))), 2)
        rows[0].text = "Primera parte"
        invoice.write({"invoice_line_ids": [Command.update(invoice.invoice_line_ids[0].id, {"name": "L0 bis"})]})
        rows = invoice.dgi_line_ids.sorted("sequence")
        self.assertEqual(rows[0].text, "Primera parte")
        self.assertFalse(rows[1].custom_text)
        items = invoice._prepare_dgi_document_data()["documento"]["listaItems"]
        self.assertEqual(items[0]["descripcion"], "Primera parte")
        self.assertNotEqual(items[1]["descripcion"], "Primera parte")

    def test_lines_mode_round_globally_tiny_lines(self):
        """Ten 0.05 lines: every row rounds to 0.00, the invoice books 0.04."""
        self.company.tax_calculation_rounding_method = "round_globally"
        invoice = self._create_dgi_invoice(
            line_vals=self._lines(10, 0.05),
            extra_vals={"hka_merge_same_dgi_code": False},
        )
        self.assertAlmostEqual(invoice.amount_tax, 0.04)
        documento = invoice._prepare_dgi_document_data()["documento"]
        items = documento["listaItems"]
        self.assertEqual(len(items), 10)
        self.assertEqual(
            sorted(item["valorITBMS"] for item in items), ["0.00"] * 6 + ["0.01"] * 4
        )
        self.assertAlmostEqual(sum(float(item["valorTotal"]) for item in items), 0.54)
        self.assertEqual(documento["totalesSubTotales"]["totalITBMS"], "0.04")
        self.assertEqual(documento["totalesSubTotales"]["totalFactura"], "0.54")

    def test_isc_line_with_negative_line_is_refused_clearly(self):
        isc_rate = self.env["account.tax.isc"].search([], limit=1)
        isc = self.tax_itbms_7.copy({
            "name": "ISC test",
            "amount": 10.0,
            "hka_tax_code": "04",
            "hka_tax_isc_id": isc_rate.id,
            "tax_group_id": self.tax_itbms_7.tax_group_id.copy({"name": "ISC"}).id,
        })
        both = [Command.set((isc | self.tax_itbms_7).ids)]
        invoice = self._create_dgi_invoice(
            post=False,
            line_vals=[
                {**self._default_invoice_line_vals(), "price_unit": 100.0, "tax_ids": both},
                {**self._default_invoice_line_vals(), "name": "Descuento", "price_unit": -10.0, "tax_ids": both},
            ],
        )
        with self.assertRaises(UserError) as error:
            invoice._prepare_dgi_document_data()
        self.assertIn("ISC", str(error.exception))

    def test_other_writes_do_not_rebuild_the_lines(self):
        invoice = self._create_dgi_invoice(
            post=False,
            line_vals=self._lines(2, 100.0),
            extra_vals={"hka_rename_merged_lines": True},
        )
        payload_model = type(self.env["l10n.pa.edi.payload"])
        with patch.object(
            payload_model, "_hka_prepare_lista_items", side_effect=AssertionError
        ):
            invoice.write({"narration": "Solo una nota"})
        self.assertEqual(len(invoice.dgi_line_ids), 1)

    def test_empty_recordset_write(self):
        self.assertTrue(
            self.env["account.move"].browse().write({"partner_id": self.partner_contribuyente.id})
        )


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiAccessRound3(L10nPaEdiTestCommon):
    def test_internal_user_without_billing_reads_dgi_lines(self):
        """Salespeople open invoices too: the DGI lines must not block them."""
        invoice = self._create_dgi_invoice(
            post=False, extra_vals={"hka_rename_merged_lines": True}
        )
        self.assertTrue(invoice.dgi_line_ids)
        user = self.env["res.users"].create({
            "name": "Solo interno",
            "login": "dgi_internal_only",
            "company_id": self.company.id,
            "company_ids": [Command.set(self.company.ids)],
            "groups_id": [Command.set(self.env.ref("base.group_user").ids)],
        })
        lines = self.env["account.move.dgi.line"].with_user(user).search(
            [("move_id", "=", invoice.id)]
        )
        self.assertEqual(lines.mapped("text"), invoice.dgi_line_ids.mapped("text"))
        with self.assertRaises(Exception):
            lines.write({"custom_text": "No permitido"})

    def test_partner_type_cannot_be_written(self):
        partner = self.env["res.partner"].create({
            "name": "Sin RUC validado",
            "country_id": self.country_pa.id,
            "dgi_tipo_cliente_fe": "01",
        })
        self.assertEqual(partner.dgi_tipo_cliente_fe, "02")
        partner.write({"dgi_tipo_cliente_fe": "01"})
        self.assertEqual(partner.dgi_tipo_cliente_fe, "02")

    def test_invoice_form_shows_dgi_tabs_only_for_dgi_journals(self):
        form = Form(self.env["account.move"].with_context(default_move_type="out_invoice"))
        form.partner_id = self.partner_contribuyente
        self.assertFalse(form._get_modifier("hka_tipo_venta", "invisible"))
        invoice = form.save()
        self.assertTrue(invoice.use_dgi_electronic_invoicing)
        bill = Form(self.env["account.move"].with_context(default_move_type="in_invoice"))
        self.assertFalse(bill.use_dgi_electronic_invoicing)

    def test_cron_errors_use_the_company_language(self):
        self.env["res.lang"]._activate_lang("es_ES")
        self.env["ir.module.module"].search(
            [("name", "=", "l10n_pa_edi")]
        )._update_translations(["es_ES"])
        self.company.partner_id.lang = "es_ES"
        self.company.sudo().write({"hka_usuario": False})
        invoice = self._create_dgi_invoice()
        invoice.invoice_user_id = False
        invoice.with_user(self.env.ref("base.user_root")).with_context(
            lang="en_US"
        ).action_process_edi_web_services(with_commit=False)
        self.assertIn("no está configurada", invoice.dgi_error_message or "")
