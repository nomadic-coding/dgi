# -*- coding: utf-8 -*-

from odoo import Command
from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged

from .common import L10nPaEdiTestCommon


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiRenameMergedLines(L10nPaEdiTestCommon):
    def _invoice(self, post=False, rename=True, lines=None, **extra_vals):
        lines = lines or (("Line A", 100.0), ("Line B", 50.0))
        return self._create_dgi_invoice(
            post=post,
            line_vals=[
                {**self._default_invoice_line_vals(), "name": name, "price_unit": price}
                for name, price in lines
            ],
            extra_vals={"hka_rename_merged_lines": rename, **extra_vals},
        )

    def _items(self, invoice):
        return invoice._prepare_dgi_document_data()["documento"]["listaItems"]

    def test_off_by_default_keeps_line_names_and_no_rows(self):
        invoice = self._create_dgi_invoice(post=False)
        self.assertFalse(invoice.hka_rename_merged_lines)
        self.assertFalse(invoice.dgi_line_ids)

    def test_company_default_is_copied_to_new_invoices(self):
        self.company.hka_rename_merged_lines = True
        invoice = self._create_dgi_invoice(post=False)
        self.assertTrue(invoice.hka_rename_merged_lines)

    def test_rows_show_the_merged_line_with_its_default_text(self):
        invoice = self._invoice()
        row = invoice.dgi_line_ids
        self.assertEqual(len(row), 1)
        self.assertTrue(row.is_merged)
        self.assertEqual(row.text, "Line A\nLine B")
        self.assertFalse(row.is_renamed)
        self.assertEqual(row.amount_net, 150.0)
        self.assertEqual(row.amount_itbms, 10.5)

    def test_custom_text_is_sent_and_survives_posting(self):
        invoice = self._invoice()
        invoice.dgi_line_ids.text = "Servicios de consultoría marzo"
        self.assertTrue(invoice.dgi_line_ids.is_renamed)
        invoice.action_post()
        items = self._items(invoice)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["descripcion"], "Servicios de consultoría marzo")
        self.assertEqual(invoice.dgi_line_ids.custom_text, "Servicios de consultoría marzo")
        # The editable list replaces the read-only table of the preview.
        preview = str(invoice.dgi_items_preview)
        self.assertIn("Type your own text on a merged line", preview)
        self.assertNotIn("<table", preview)

    def test_clearing_the_text_goes_back_to_line_names(self):
        invoice = self._invoice()
        invoice.dgi_line_ids.text = "Something else"
        invoice.dgi_line_ids.text = False
        self.assertFalse(invoice.dgi_line_ids.custom_text)
        self.assertEqual(self._items(invoice)[0]["descripcion"], "Line A Line B")

    def test_switching_off_sends_line_names_and_keeps_the_text(self):
        invoice = self._invoice()
        invoice.dgi_line_ids.text = "Custom"
        invoice.hka_rename_merged_lines = False
        self.assertEqual(self._items(invoice)[0]["descripcion"], "Line A Line B")
        invoice.hka_rename_merged_lines = True
        self.assertEqual(self._items(invoice)[0]["descripcion"], "Custom")

    def test_text_follows_its_group_when_lines_change(self):
        invoice = self._invoice()
        invoice.dgi_line_ids.text = "Custom"
        invoice.write({"invoice_line_ids": [Command.create({
            **self._default_invoice_line_vals(), "name": "Line C", "price_unit": 25.0,
        })]})
        row = invoice.dgi_line_ids
        self.assertEqual(len(row), 1)
        self.assertEqual(row.custom_text, "Custom")
        self.assertEqual(row.default_text, "Line A\nLine B\nLine C")
        self.assertEqual(row.amount_net, 175.0)

    def test_unmerged_line_is_listed_but_not_renamed(self):
        invoice = self._invoice(lines=(("Only line", 100.0),))
        row = invoice.dgi_line_ids
        self.assertFalse(row.is_merged)
        row.text = "Ignored"
        self.assertFalse(row.custom_text)
        self.assertEqual(self._items(invoice)[0]["descripcion"], "Only line")

    def test_negative_line_invoice_can_be_renamed_per_tax(self):
        invoice = self._invoice(
            lines=(("Work", 100.0), ("Discount", -20.0)), hka_merge_strategy="none"
        )
        row = invoice.dgi_line_ids
        self.assertEqual(len(row), 1)
        self.assertTrue(row.is_merged)
        row.text = "Trabajo con descuento"
        self.assertEqual(self._items(invoice)[0]["descripcion"], "Trabajo con descuento")

    def test_billing_user_can_save_and_rename(self):
        user = self.env["res.users"].create({
            "name": "Billing only",
            "login": "billing_only_dgi",
            "company_id": self.company.id,
            "company_ids": [Command.set(self.company.ids)],
            "groups_id": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("account.group_account_invoice").id,
            ])],
        })
        invoice = self._invoice(rename=False).with_user(user)
        invoice.hka_rename_merged_lines = True
        self.assertEqual(len(invoice.dgi_line_ids), 1)
        invoice.dgi_line_ids.text = "Texto del facturador"
        self.assertEqual(self._items(invoice)[0]["descripcion"], "Texto del facturador")

    def test_text_length_is_checked(self):
        invoice = self._invoice()
        with self.assertRaises(ValidationError):
            invoice.dgi_line_ids.text = "x"
        with self.assertRaises(ValidationError):
            invoice.dgi_line_ids.text = "x" * 501

    def test_text_is_locked_once_sent(self):
        invoice = self._invoice(post=True)
        self._mark_dgi_sent(invoice, dgi_cufe="C" * 66)
        with self.assertRaises(UserError):
            invoice.dgi_line_ids.text = "Too late"
        with self.assertRaises(UserError):
            invoice.hka_rename_merged_lines = False
