# -*- coding: utf-8 -*-

from lxml import html

from odoo import Command
from odoo.tests import tagged

from .common import L10nPaEdiTestCommon


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiItemsPreview(L10nPaEdiTestCommon):
    def _three_line_invoice(self, post=True, **extra_vals):
        return self._create_dgi_invoice(
            post=post,
            line_vals=[
                {**self._default_invoice_line_vals(), "name": name, "price_unit": price}
                for name, price in (("Line A", 100.0), ("Line B", 50.0), ("Line C", 25.5))
            ],
            extra_vals=extra_vals or None,
        )

    def _preview_rows(self, invoice):
        invoice.invalidate_recordset(["dgi_items_preview"])
        tree = html.fromstring(str(invoice.dgi_items_preview))
        return [
            [cell.text_content().strip() for cell in row.xpath("./td")]
            for row in tree.xpath("//tbody/tr")
        ]

    def test_merged_lines_show_one_row_with_payload_amounts(self):
        invoice = self._three_line_invoice()
        item = invoice._prepare_dgi_document_data()["documento"]["listaItems"][0]
        rows = self._preview_rows(invoice)

        self.assertEqual(len(rows), 1)
        row = " | ".join(rows[0])
        for text in ("Line A", "Line B", "Line C", "175.50", "7%", "12.29", "187.79"):
            self.assertIn(text, row)
        self.assertEqual(item["precioItem"], "175.50")
        self.assertEqual(item["valorITBMS"], "12.29")
        self.assertIn("tax and unit are merged into one line", str(invoice.dgi_items_preview))

    def test_unmerged_invoice_shows_every_line(self):
        invoice = self._three_line_invoice(hka_merge_same_dgi_code=False)
        rows = self._preview_rows(invoice)
        self.assertEqual(len(rows), 3)
        self.assertIn("Each invoice line is sent as its own line", str(invoice.dgi_items_preview))

    def test_preview_matches_payload_item_count(self):
        invoice = self._three_line_invoice()
        items = invoice._prepare_dgi_document_data()["documento"]["listaItems"]
        self.assertEqual(len(self._preview_rows(invoice)), len(items))

    def test_draft_invoice_has_preview(self):
        invoice = self._three_line_invoice(post=False)
        self.assertEqual(invoice.state, "draft")
        self.assertEqual(len(self._preview_rows(invoice)), 1)

    def test_no_preview_once_sent_or_outside_dgi(self):
        invoice = self._three_line_invoice()
        self._mark_dgi_sent(invoice)
        invoice.invalidate_recordset(["dgi_items_preview"])
        self.assertFalse(invoice.dgi_items_preview)

        self.sale_journal.use_dgi_electronic_invoicing = False
        other = self._three_line_invoice(post=False)
        self.assertFalse(other.dgi_items_preview)

    def _dozen(self):
        dozen = self.env.ref("uom.product_uom_dozen")
        dozen.dgi_code_id = self.env.ref("l10n_pa_dgi_code_mapping.dgi_mapping_512")
        return dozen

    def _other_product(self):
        other = self._create_product(
            name="Other product",
            default_code="OTH-001",
            uom_id=self.uom_unit.id,
            taxes_id=[Command.set(self.tax_itbms_7.ids)],
        )
        other.product_tmpl_id.dgi_code_id = self.env.ref(
            "l10n_pa_dgi_code_mapping.dgi_mapping_2"
        )
        return other

    def _mixed_unit_invoice(self, **extra_vals):
        return self._create_dgi_invoice(
            line_vals=[
                {**self._default_invoice_line_vals(), "name": "By unit", "price_unit": 10.0},
                {
                    **self._default_invoice_line_vals(),
                    "name": "By dozen",
                    "price_unit": 100.0,
                    "product_uom_id": self._dozen().id,
                },
            ],
            extra_vals=extra_vals or None,
        )

    def _items(self, invoice):
        payload = invoice._prepare_dgi_document_data()
        self._assert_hka_payload_matches_move(invoice, payload)
        return payload["documento"]["listaItems"]

    def test_default_strategy_keeps_different_units_apart(self):
        invoice = self._mixed_unit_invoice()
        self.assertEqual(invoice.hka_merge_strategy, "code_tax_unit")
        self.assertEqual(
            [item["unidadMedida"] for item in self._items(invoice)], ["und", "Docena"]
        )

    def test_any_unit_strategy_merges_with_generic_unit(self):
        self.company.hka_merge_strategy = "code_tax"
        invoice = self._mixed_unit_invoice()
        self.assertEqual(invoice.hka_merge_strategy, "code_tax")
        items = self._items(invoice)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["unidadMedida"], "und")
        self.assertEqual(items[0]["cantidad"], "1.00")
        self.assertEqual(items[0]["precioItem"], "110.00")
        self.assertEqual(len(self._preview_rows(invoice)), 1)
        self.assertIn("whatever their unit", str(invoice.dgi_items_preview))

    def test_generic_unit_is_configurable(self):
        self.company.write({
            "hka_merge_strategy": "code_tax",
            "hka_generic_uom_id": self.env.ref(
                "l10n_pa_dgi_code_mapping.dgi_mapping_581"
            ).id,
        })
        items = self._items(self._mixed_unit_invoice())
        self.assertEqual([item["unidadMedida"] for item in items], ["Actividad"])

    def test_any_unit_strategy_uses_generic_unit_even_for_equal_units(self):
        self.company.hka_merge_strategy = "code_tax"
        invoice = self._create_dgi_invoice(
            line_vals=[
                {**self._default_invoice_line_vals(), "name": name, "product_uom_id": self._dozen().id}
                for name in ("Box A", "Box B")
            ],
        )
        self.assertEqual([item["unidadMedida"] for item in self._items(invoice)], ["und"])

    def test_single_line_keeps_its_own_unit_and_quantity(self):
        self.company.hka_merge_strategy = "tax"
        invoice = self._create_dgi_invoice(
            line_vals=[{
                **self._default_invoice_line_vals(),
                "quantity": 3,
                "product_uom_id": self._dozen().id,
            }],
        )
        item = self._items(invoice)[0]
        self.assertEqual((item["unidadMedida"], item["cantidad"]), ("Docena", "3.00"))

    def test_same_tax_strategy_merges_different_products(self):
        lines = [
            {**self._default_invoice_line_vals(), "name": "Service", "price_unit": 100.0},
            {
                **self._default_invoice_line_vals(),
                "product_id": self._other_product().id,
                "name": "Other",
                "price_unit": 50.0,
            },
            self._zero_rate_invoice_line_vals(name="Exempt", price_unit=20.0),
        ]
        by_code = self._create_dgi_invoice(line_vals=lines)
        self.assertEqual(len(self._items(by_code)), 3)

        by_tax = self._create_dgi_invoice(
            line_vals=lines, extra_vals={"hka_merge_strategy": "tax"}
        )
        items = self._items(by_tax)
        self.assertEqual(
            [(item["tasaITBMS"], item["precioItem"]) for item in items],
            [("01", "150.00"), ("00", "20.00")],
        )
        self.assertNotIn("codigo", items[0])
        self.assertIn("same tax are merged", str(by_tax.dgi_items_preview))

    def test_same_tax_strategy_keeps_dgi_codes_apart_for_government(self):
        invoice = self._create_dgi_invoice(
            partner=self.partner_gobierno,
            line_vals=[
                {**self._default_invoice_line_vals(), "name": "Service"},
                {
                    **self._default_invoice_line_vals(),
                    "product_id": self._other_product().id,
                    "name": "Other",
                },
            ],
            extra_vals={"hka_merge_strategy": "tax"},
        )
        items = self._items(invoice)
        self.assertEqual(len({item["codigoCPBS"] for item in items}), 2)

    def test_merge_off_ignores_the_strategy(self):
        invoice = self._mixed_unit_invoice(
            hka_merge_same_dgi_code=False, hka_merge_strategy="tax"
        )
        self.assertEqual(len(self._items(invoice)), 2)

    def test_no_merge_strategy_sends_every_line(self):
        invoice = self._three_line_invoice(hka_merge_strategy="none")
        self.assertTrue(invoice.hka_merge_same_dgi_code)
        items = self._items(invoice)
        self.assertEqual(len(items), 3)
        self.assertEqual([item["precioItem"] for item in items], ["100.00", "50.00", "25.50"])
        self.assertIn(
            "Each invoice line is sent as its own line", str(invoice.dgi_items_preview)
        )

    def test_no_merge_strategy_still_merges_negative_lines(self):
        """HKA takes no negative line, so the invoice is grouped per tax."""
        invoice = self._create_dgi_invoice(
            line_vals=[
                {**self._default_invoice_line_vals(), "name": "Work", "price_unit": 100.0},
                {**self._default_invoice_line_vals(), "name": "More work", "price_unit": 50.0},
                {**self._default_invoice_line_vals(), "name": "Discount", "price_unit": -20.0},
            ],
            extra_vals={"hka_merge_strategy": "none"},
        )
        payload = self._assert_hka_payload_matches_move(invoice)
        items = payload["documento"]["listaItems"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["precioItem"], "130.00")
        self.assertEqual(items[0]["valorITBMS"], "9.10")
        self.assertIn("negative line", str(invoice.dgi_items_preview))

    def test_build_error_is_shown_instead_of_crashing(self):
        invoice = self._create_dgi_invoice(
            post=False,
            line_vals=[{**self._default_invoice_line_vals(), "quantity": -1}],
        )
        preview = str(invoice.dgi_items_preview)
        self.assertIn("cannot be sent to DGI yet", preview)
        self.assertIn("positive quantity", preview)
