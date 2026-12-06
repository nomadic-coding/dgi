# -*- coding: utf-8 -*-

from odoo import Command
from odoo.tests import tagged

from .common import L10nPaEdiTestCommon


@tagged("post_install_l10n", "post_install", "-at_install")
class TestL10nPaEdiMergeRounding(L10nPaEdiTestCommon):
    """HKA identity: precioItem = cantidad * (precioUnitario - descuento)."""

    def _merged_item(self, line_vals):
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            line_vals=[
                {**self._default_invoice_line_vals(), **vals} for vals in line_vals
            ],
        )
        payload = invoice._prepare_dgi_document_data()
        items = payload["documento"]["listaItems"]
        self.assertEqual(len(items), 1, payload)
        self._assert_hka_payload_matches_move(invoice, payload)
        return invoice, items[0]

    def test_merge_penny_remainder_keeps_formula(self):
        invoice, item = self._merged_item([
            {"name": "Line A", "quantity": 1, "price_unit": 10.00},
            {"name": "Line B", "quantity": 1, "price_unit": 10.00},
            {"name": "Line C", "quantity": 1, "price_unit": 10.01},
        ])
        self.assertAlmostEqual(invoice.amount_untaxed, 30.01)
        self.assertEqual(item["cantidad"], "1.00")
        self.assertEqual(item["precioUnitario"], "30.01")
        self.assertEqual(item["precioItem"], "30.01")
        self._assert_hka_item_formula(item)

    def _split_payload(self, line_vals):
        """Payload of a merge whose single row would not match the books."""
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            line_vals=[
                {**self._default_invoice_line_vals(), **vals} for vals in line_vals
            ],
        )
        payload = self._assert_hka_payload_matches_move(invoice)
        return invoice, payload["documento"]["listaItems"]

    def test_merge_seven_repeating_cents(self):
        """7 x 0.33: one row gives 0.16 ITBMS, the books say 0.14. No split
        of the group fits, so the lines are sent one by one."""
        _invoice, items = self._split_payload([
            {"name": "Line %s" % index, "quantity": 1, "price_unit": 0.33}
            for index in range(7)
        ])
        self.assertEqual(len(items), 7)
        self.assertEqual({item["valorITBMS"] for item in items}, {"0.02"})

    def test_merge_mixed_quantities_uneven_net(self):
        _invoice, item = self._merged_item([
            {"name": "Two units", "quantity": 2, "price_unit": 10.00},
            {"name": "Penny", "quantity": 1, "price_unit": 0.01},
        ])
        self.assertEqual(item["precioItem"], "20.01")
        self.assertEqual(item["cantidad"], "1.00")
        self.assertEqual(item["precioUnitario"], "20.01")
        self._assert_hka_item_formula(item)

    def test_merge_fractional_quantities(self):
        _invoice, item = self._merged_item([
            {"name": "Half A", "quantity": 1.5, "price_unit": 10.00},
            {"name": "Half B", "quantity": 1.5, "price_unit": 10.00},
            {"name": "Penny", "quantity": 0.01, "price_unit": 1.00},
        ])
        self.assertEqual(item["precioItem"], "30.01")
        self.assertEqual(item["cantidad"], "1.00")
        self.assertEqual(item["precioUnitario"], "30.01")
        self._assert_hka_item_formula(item)

    def test_merge_ten_split_across_three_lines(self):
        """3.33 + 3.33 + 3.34: 0.70 merged against 0.69 in the books."""
        invoice, items = self._split_payload([
            {"name": "Line A", "quantity": 1, "price_unit": 3.33},
            {"name": "Line B", "quantity": 1, "price_unit": 3.33},
            {"name": "Line C", "quantity": 1, "price_unit": 3.34},
        ])
        self.assertEqual(len(items), 3)
        self.assertAlmostEqual(
            sum(float(item["valorITBMS"]) for item in items), invoice.amount_tax
        )

    def test_merge_one_cent_over_three(self):
        """0.03 + 0.03 + 0.04: one split is enough, two lines stay merged."""
        invoice, items = self._split_payload([
            {"name": "Line A", "quantity": 1, "price_unit": 0.03},
            {"name": "Line B", "quantity": 1, "price_unit": 0.03},
            {"name": "Line C", "quantity": 1, "price_unit": 0.04},
        ])
        self.assertEqual(len(items), 2)
        self.assertAlmostEqual(invoice.amount_tax, 0.0)
        self.assertEqual({item["valorITBMS"] for item in items}, {"0.00"})

    def test_merge_splits_only_the_group_that_is_off(self):
        """Hours merge cleanly; the two cable lines are a cent off as one row."""
        other = self._create_product(
            name="Cable",
            default_code="MAT-010",
            uom_id=self.uom_unit.id,
            taxes_id=[Command.set(self.tax_itbms_7.ids)],
        )
        other.product_tmpl_id.dgi_code_id = self.env.ref(
            "l10n_pa_dgi_code_mapping.dgi_mapping_2"
        )
        self.assertTrue(other.dgi_code_id)
        invoice, items = self._split_payload([
            {"name": "Analysis", "quantity": 8, "price_unit": 75.0},
            {"name": "Implementation", "quantity": 12.5, "price_unit": 75.0},
            {"name": "Cable 10 m", "quantity": 6, "price_unit": 12.35, "product_id": other.id},
            {"name": "Cable 25 m", "quantity": 2, "price_unit": 27.90, "product_id": other.id},
        ])
        self.assertEqual(len(items), 3)
        self.assertIn("Analysis", items[0]["descripcion"])
        self.assertIn("Implementation", items[0]["descripcion"])
        self.assertEqual(items[0]["precioItem"], "1537.50")
        self.assertEqual([item["valorITBMS"] for item in items[1:]], ["5.19", "3.91"])
        preview = str(invoice.dgi_items_preview)
        self.assertIn("kept apart so the tax", preview)

    def test_merge_matching_books_keeps_header_and_plazos(self):
        invoice, item = self._merged_item([
            {"name": "Line A", "quantity": 1, "price_unit": 10.00},
            {"name": "Line B", "quantity": 1, "price_unit": 10.00},
        ])
        payload = invoice._prepare_dgi_document_data()
        totals = payload["documento"]["totalesSubTotales"]
        self.assertEqual(item["valorITBMS"], "1.40")
        self.assertEqual(totals["totalITBMS"], "1.40")
        self.assertEqual(totals["totalFactura"], "{:.2f}".format(invoice.amount_total))
        self._assert_hka_payload_matches_move(invoice, payload)

    def test_merge_discount_percent_lines_keep_formula(self):
        invoice = self._create_dgi_invoice(
            partner=self.partner_contribuyente,
            line_vals=[
                {
                    **self._default_invoice_line_vals(),
                    "name": "Discounted A",
                    "quantity": 2,
                    "price_unit": 100.0,
                    "discount": 10.0,
                },
                {
                    **self._default_invoice_line_vals(),
                    "name": "Discounted B",
                    "quantity": 1,
                    "price_unit": 50.0,
                    "discount": 5.0,
                },
            ],
        )
        payload = invoice._prepare_dgi_document_data()
        item = payload["documento"]["listaItems"][0]
        self.assertEqual(len(payload["documento"]["listaItems"]), 1)
        self.assertAlmostEqual(invoice.amount_untaxed, 227.50)
        self.assertEqual(item["cantidad"], "1.00")
        self.assertEqual(item["precioUnitario"], "227.50")
        self.assertEqual(item["precioItem"], "227.50")
        self._assert_hka_payload_matches_move(invoice, payload)
        self._assert_hka_item_formula(item)

    def test_merge_with_same_code_negative_discount_keeps_formula(self):
        invoice = self._create_negative_discount_invoice()
        payload = self._assert_hka_payload_deducts_negative_lines(invoice, 1000.0)
        item = payload["documento"]["listaItems"][0]
        self.assertEqual(len(payload["documento"]["listaItems"]), 1)
        self.assertEqual(item["cantidad"], "1.00")
        self.assertEqual(item["precioUnitario"], item["precioItem"])
        self._assert_hka_item_formula(item)

    def test_merge_zero_tax_lines_have_no_itbms(self):
        invoice, item = self._merged_item([
            {
                "name": "Exempt A",
                "quantity": 1,
                "price_unit": 10.00,
                "tax_ids": [Command.set(self.tax_itbms_0.ids)],
            },
            {
                "name": "Exempt B",
                "quantity": 1,
                "price_unit": 10.00,
                "tax_ids": [Command.set(self.tax_itbms_0.ids)],
            },
            {
                "name": "Exempt C",
                "quantity": 1,
                "price_unit": 10.01,
                "tax_ids": [Command.set(self.tax_itbms_0.ids)],
            },
        ])
        self.assertAlmostEqual(invoice.amount_untaxed, 30.01)
        self.assertAlmostEqual(invoice.amount_tax, 0.0)
        self.assertEqual(item["cantidad"], "1.00")
        self.assertEqual(item["precioUnitario"], "30.01")
        self.assertEqual(item["precioItem"], "30.01")
        self.assertEqual(item["tasaITBMS"], "00")
        self.assertEqual(item["valorITBMS"], "0.00")
        self.assertEqual(item["valorTotal"], "30.01")
        self._assert_hka_item_formula(item)
