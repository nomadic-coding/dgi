# -*- coding: utf-8 -*-

from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import Form, tagged

from odoo.addons.l10n_pa_edi.models.hka_api import HkaReplyLostError

from .common import L10nPaEdiTestCommon


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiSharedTaxGroup(L10nPaEdiTestCommon):
    """Stock l10n_pa has one tax group; new rates usually land in it too."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        group = cls.tax_itbms_7.tax_group_id
        (cls.tax_itbms_0 | cls.tax_itbms_10).tax_group_id = group

    def _lines(self, *specs):
        return [
            {
                **self._default_invoice_line_vals(),
                "name": name,
                "quantity": quantity,
                "price_unit": price,
                "tax_ids": [Command.set(tax.ids)],
            }
            for name, quantity, price, tax in specs
        ]

    def test_consolidated_rows_are_per_rate(self):
        """A negative line forces one row per tax: the exempt base must not
        be reported under 7%."""
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            line_vals=self._lines(
                ("Taxed", 1, 100.0, self.tax_itbms_7),
                ("Exempt", 1, 50.0, self.tax_itbms_0),
                ("Discount", -1, 10.0, self.tax_itbms_7),
            ),
        )
        payload = self._assert_hka_payload_matches_move(invoice)
        items = {item["tasaITBMS"]: item for item in payload["documento"]["listaItems"]}
        self.assertEqual(set(items), {"00", "01"})
        self.assertEqual(items["01"]["precioItem"], "90.00")
        self.assertEqual(items["01"]["valorITBMS"], "6.30")
        self.assertEqual(items["00"]["precioItem"], "50.00")
        self.assertEqual(items["00"]["valorITBMS"], "0.00")

    def test_merged_rows_with_two_rates_in_one_group(self):
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            line_vals=self._lines(
                ("Seven A", 1, 100.0, self.tax_itbms_7),
                ("Seven B", 1, 50.0, self.tax_itbms_7),
                ("Ten", 1, 200.0, self.tax_itbms_10),
            ),
        )
        payload = self._assert_hka_payload_matches_move(invoice)
        taxes = {
            item["tasaITBMS"]: item["valorITBMS"]
            for item in payload["documento"]["listaItems"]
        }
        self.assertEqual(taxes, {"01": "10.50", "02": "20.00"})

    def test_per_line_tax_stays_with_its_rate(self):
        """Merge off: three 0.50 lines at 7% book 0.04 each. Nothing may be
        moved onto the 10% line."""
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            line_vals=self._lines(
                ("A", 1, 0.50, self.tax_itbms_7),
                ("B", 1, 0.50, self.tax_itbms_7),
                ("C", 1, 0.50, self.tax_itbms_7),
                ("D", 1, 1.00, self.tax_itbms_10),
            ),
            extra_vals={"hka_merge_same_dgi_code": False},
        )
        payload = self._assert_hka_payload_matches_move(invoice)
        items = payload["documento"]["listaItems"]
        self.assertEqual(
            [(item["tasaITBMS"], item["valorITBMS"]) for item in items],
            [("01", "0.04"), ("01", "0.04"), ("01", "0.04"), ("02", "0.10")],
        )


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiProtectedDefaults(L10nPaEdiTestCommon):
    def test_context_defaults_cannot_fake_a_sent_invoice(self):
        invoice = self.env["account.move"].with_context(
            default_dgi_cufe="F" * 66,
            default_dgi_status="procesado",
        ).create({
            "move_type": "out_invoice",
            "partner_id": self.partner_contribuyente.id,
            "journal_id": self.sale_journal.id,
        })
        self.assertFalse(invoice.dgi_cufe)
        self.assertFalse(invoice.dgi_status)
        self.assertFalse(invoice.dgi_sent)

    def test_context_default_cannot_validate_a_ruc(self):
        partner = self.env["res.partner"].with_context(
            default_dgi_ruc_validated=True,
        ).create({"name": "Sin validar"})
        self.assertFalse(partner.dgi_ruc_validated)

    def test_payload_hidden_from_users_who_cannot_read_the_invoice(self):
        invoice = self._create_dgi_invoice(partner=self.partner_contribuyente)
        document = invoice._l10n_pa_hka_edi_documents()
        document.write({"state": "to_send"})
        self.assertTrue(document.edi_content)
        employee = self.env["res.users"].create({
            "name": "Employee",
            "login": "pa_plain_employee",
            "groups_id": [Command.set(self.env.ref("base.group_user").ids)],
        })
        document.invalidate_recordset(["edi_content"])
        self.assertFalse(document.with_user(employee).edi_content)

    def test_foreign_contact_saves_without_identification(self):
        """A foreign vendor or employee address is not a DGI receiver."""
        form = Form(self.env["res.partner"])
        form.name = "Proveedor Extranjero"
        form.country_id = self.env.ref("base.es")
        partner = form.save()
        self.assertEqual(partner.dgi_tipo_cliente_fe, "04")
        self.assertFalse(partner.vat)

    def test_dgi_tab_only_on_dgi_journals(self):
        other_journal = self.sale_journal.copy({
            "name": "Other Sales",
            "code": "OTH",
            "use_dgi_electronic_invoicing": False,
            "dgi_codigo_sucursal_emisor": "0009",
            "edi_format_ids": [Command.clear()],
        })
        invoice = self.env["account.move"].create({
            "move_type": "out_invoice",
            "partner_id": self.partner_contribuyente.id,
            "journal_id": other_journal.id,
        })
        self.assertFalse(invoice.use_dgi_electronic_invoicing)
        self.assertTrue(
            self._create_dgi_invoice(
                partner=self.partner_contribuyente
            ).use_dgi_electronic_invoicing
        )


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiAnulacionLostReply(L10nPaEdiTestCommon):
    def _sent_invoice(self):
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            invoice_date=fields.Date.today(),
        )
        self._mark_dgi_sent(invoice, dgi_cufe="TEST-CUFE-ANULAR-LOST")
        return invoice

    def _wizard(self, invoice, **vals):
        return self.env["dgi.anulacion.wizard"].with_context(
            active_id=invoice.id
        ).create({
            "motivo_anulacion": "Error en los datos de la factura enviada",
            **vals,
        })

    def _lose_reply(self, invoice):
        """The API is called directly: a failing wizard would roll its log
        back here, where the log shares the test transaction."""
        api = self.env["l10n_pa_edi.hka_api"]
        with patch.object(
            type(api), "_make_request", side_effect=HkaReplyLostError("timeout")
        ):
            result = api.anular({"motivoAnulacion": "x" * 20}, move_id=invoice.id)
        self.assertFalse(result["success"])

    def test_lost_reply_is_logged_as_pending(self):
        invoice = self._sent_invoice()
        self.assertFalse(self._wizard(invoice).anulacion_unanswered)
        self._lose_reply(invoice)
        self.assertEqual(invoice.dgi_status, "procesado")
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice._dgi_anulacion_unanswered().status, "pending")
        self.assertTrue(self._wizard(invoice).anulacion_unanswered)

    def test_manager_confirms_cancellation_from_the_portal(self):
        invoice = self._sent_invoice()
        self._lose_reply(invoice)
        api = self.env["l10n_pa_edi.hka_api"]
        with patch.object(type(api), "_make_request") as request:
            self._wizard(invoice, confirmed_in_dgi=True).action_anular()
        request.assert_not_called()
        self.assertEqual(invoice.dgi_status, "anulado")
        self.assertEqual(invoice.state, "cancel")
        self.assertEqual(invoice.edi_state, "cancelled")

    def test_retry_without_confirmation_calls_hka_again(self):
        invoice = self._sent_invoice()
        self._lose_reply(invoice)
        api = self.env["l10n_pa_edi.hka_api"]
        with patch.object(
            type(api),
            "_make_request",
            return_value=(200, {"codigo": "200", "resultado": "Anulado"}),
        ) as request:
            self._wizard(invoice).action_anular()
        request.assert_called_once()
        self.assertEqual(invoice.dgi_status, "anulado")

    def test_confirmation_needs_an_unanswered_request(self):
        invoice = self._sent_invoice()
        api = self.env["l10n_pa_edi.hka_api"]
        with patch.object(type(api), "_make_request") as request:
            with self.assertRaises(UserError):
                self._wizard(invoice, confirmed_in_dgi=True).action_anular()
        request.assert_not_called()
        self.assertEqual(invoice.dgi_status, "procesado")
