# -*- coding: utf-8 -*-

import logging
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_compare
from odoo.tools.mail import html2plaintext

from odoo.addons.l10n_pa_edi.models.hka_combinations import (
    HKA_CONTINGENCY_EMISSION,
    HKA_MERGE_STRATEGY_DEFAULT,
    HKA_TIPO_VENTA_DOCUMENTS,
)

_logger = logging.getLogger(__name__)

PANAMA_TZ = timezone(timedelta(hours=-5))

# Fallback generic unit for rows merged regardless of unit (company setting).
HKA_GENERIC_UOM = "und"

HKA_ITBMS_RATES = {
    "00": 0.0,
    "01": 0.07,
    "02": 0.10,
    "03": 0.15,
}


class L10nPaEdiPayload(models.AbstractModel):
    _name = "l10n.pa.edi.payload"
    _description = "Panama HKA Enviar payload"

    def _format_dgi_datetime(self, date_value):
        """Format a date/datetime as DGI ISO 8601 with Panama timezone (UTC-5).

        Dates are sent as midnight Panama time. Naive datetimes are Odoo
        values, i.e. UTC, and are converted to Panama wall time first.
        """
        if not date_value:
            date_value = fields.Date.today()
        if isinstance(date_value, datetime):
            if date_value.tzinfo is None:
                date_value = date_value.replace(tzinfo=timezone.utc)
            date_value = date_value.astimezone(PANAMA_TZ)
        else:
            date_value = datetime.combine(date_value, time.min)
        return date_value.strftime('%Y-%m-%dT%H:%M:%S-05:00')

    def _hka_cafe_lang(self, move):
        """Language used on the HKA CAFE. Follow the invoice partner, then company."""
        installed = set(self.env["res.lang"].sudo().search([("active", "=", True)]).mapped("code"))
        for code in (move.partner_id.lang, move.company_id.partner_id.lang, self.env.lang):
            if code and code in installed:
                return code
        return self.env.lang or "en_US"

    def _hka_info_pago_cuota(self, move):
        """HKA infoPagoCuota must be 15–1000 characters. Printed on the CAFE."""
        return self.with_context(lang=self._hka_cafe_lang(move)).env._(
            "Due-date installment."
        )

    def _hka_receivable_installment_lines(self, move):
        """Receivable installment AMLs created from the invoice payment term."""
        return move.line_ids.filtered(
            lambda line: line.account_type == "asset_receivable"
            and line.display_type == "payment_term"
        ).sorted(lambda line: (line.date_maturity or fields.Date.to_date("1970-01-01"), line.id))

    def _hka_prepare_lista_pago_plazo(self, move, hka_total):
        """One HKA cuota per receivable installment; else invoice due date."""
        note = self._hka_info_pago_cuota(move)
        lines = self._hka_receivable_installment_lines(move)
        if lines:
            if any(not line.date_maturity for line in lines):
                raise UserError(
                    _("Each credit installment needs a due date when Payment Method is 01 (Credit).")
                )
            amounts = [
                move.currency_id.round(abs(line.amount_currency)) for line in lines
            ]
            amounts[-1] = move.currency_id.round(hka_total - sum(amounts[:-1]))
            return [
                {
                    "fechaVenceCuota": self._format_dgi_datetime(line.date_maturity),
                    "valorCuota": "{:.2f}".format(amount),
                    "infoPagoCuota": note,
                }
                for line, amount in zip(lines, amounts)
            ]
        if not move.invoice_date_due:
            raise UserError(_("Invoice due date is required when Payment Method is 01 (Credit)."))
        return [{
            "fechaVenceCuota": self._format_dgi_datetime(move.invoice_date_due),
            "valorCuota": "{:.2f}".format(hka_total),
            "infoPagoCuota": note,
        }]

    def _hka_prepare_lista_forma_pago(self, move, hka_total, plazos=None):
        """HKA 109: each formaPago occurrence must match the same pagoPlazo amount."""
        extra = {}
        if move.hka_forma_pago == "99" and move.hka_desc_forma_pago:
            extra["descFormaPago"] = move.hka_desc_forma_pago.strip()
        amounts = [plazo["valorCuota"] for plazo in plazos] if plazos else [
            "{:.2f}".format(hka_total)
        ]
        return [
            {
                "formaPagoFact": move.hka_forma_pago,
                "valorCuotaPagada": amount,
                **extra,
            }
            for amount in amounts
        ]

    def _prepare_dgi_informacion_interes(self, move):
        """Plain text for HKA (narration is HTML); line breaks as U+2028 LINE SEPARATOR."""
        move.ensure_one()
        line_sep = '\u2028'
        parts = []
        ref = (move.ref or '').strip()
        narration = (move.narration or '').strip()
        if ref:
            parts.append('Customer Reference: ' + html2plaintext(ref).strip())
        if narration:
            marked = narration.replace('</p>', '</p>\n').replace('<br>', '\n').replace('<br/>', '\n').replace('<br />', '\n')
            parts.append(html2plaintext(marked).strip())
        if not parts:
            return ''
        plain = '\n\n'.join((p for p in parts if p))
        plain = plain.replace('\r\n', '\n').replace('\r', '\n')
        plain = plain.replace('\n', line_sep)
        return plain.strip()[:5000]

    def _hka_normalize_lista_item_descripcion(self, raw, max_len=500, truncate=True):
        """Description text for listaItems; newlines -> U+2028 (invoice line names are plain)."""
        if not raw:
            return ''
        plain = str(raw).strip()
        if not plain:
            return ''
        plain = plain.replace('\r\n', '\n').replace('\r', '\n')
        plain = plain.replace('\n', '\u2028')
        if truncate and max_len:
            return plain[:max_len]
        return plain

    def _hka_itbms_amount_from_base(self, move, precio_item, tasa):
        """HKA validates valorITBMS against precioItem * official ITBMS rate."""
        rate = HKA_ITBMS_RATES.get(tasa or '00', 0.0)
        return move.currency_id.round(float(precio_item) * rate)

    def _hka_sync_item_valor_total(self, move, item):
        """valorTotal must match precioItem + valorITBMS + valorISC (HKA)."""
        base = float(item['precioItem'])
        itbms = float(item.get('valorITBMS') or 0)
        isc = float(item.get('valorISC') or 0)
        item['valorTotal'] = '{:.2f}'.format(move.currency_id.round(base + itbms + isc))

    def _hka_parse_tax_totals_for_hka(self, move):
        """Book base and tax of the invoice per ITBMS tasa (00–03) and per ISC rate.

        Taken per tax, with the same rounding as the invoice totals. Odoo's
        ``tax_totals`` adds taxes up per tax group, and one group often holds
        several rates (the stock chart has a single "ITBMS 7%" group), so it
        cannot tell which part of a group belongs to which rate.
        ISC (04) taxes pointing at the same rate share one row.
        """
        move.ensure_one()
        cur = move.currency_id
        itbms_acc = defaultdict(lambda: [0.0, 0.0])
        isc_acc = defaultdict(lambda: [0.0, 0.0])
        unmapped = []
        empty = {'itbms_rows': [], 'isc_rows': [], 'total_itbms': 0.0, 'total_isc': 0.0}
        if not move.is_invoice(include_receipts=True):
            return empty
        AccountTax = self.env['account.tax']
        base_lines, _tax_lines = move._get_rounded_base_and_tax_lines()
        per_tax = AccountTax._aggregate_base_lines_aggregated_values(
            AccountTax._aggregate_base_lines_tax_details(
                base_lines,
                lambda base_line, tax_data: tax_data['tax'] if tax_data else None,
            )
        )
        for tax, values in per_tax.items():
            if not tax:
                continue
            base = float(values['base_amount_currency'] or 0.0)
            tax_amt = float(values['tax_amount_currency'] or 0.0)
            if cur.is_zero(base) and cur.is_zero(tax_amt):
                continue
            code = tax.hka_tax_code
            if not code:
                unmapped.append(_("Tax '%(tax)s' has no HKA code (base=%(base).2f, tax=%(amount).2f)") % {'tax': tax.display_name, 'base': base, 'amount': tax_amt})
            elif code in ('00', '01', '02', '03'):
                itbms_acc[code][0] += base
                itbms_acc[code][1] += tax_amt
            elif code == '04':
                if not tax.hka_tax_isc_id:
                    unmapped.append(_("ISC tax '%s' is missing HKA ISC rate configuration") % tax.display_name)
                    continue
                rate_key = round(float(tax.hka_tax_isc_id.rate), 6)
                isc_acc[rate_key][0] += base
                isc_acc[rate_key][1] += tax_amt
            else:
                unmapped.append(_("Tax '%s' uses unsupported HKA code '%s'") % (tax.display_name, code))
        if unmapped:
            raise UserError(_('Cannot build HKA payload — fix tax mapping:\n%s') % '\n'.join(('- %s' % m for m in unmapped)))
        itbms_rows = [(tasa, cur.round(pair[0]), cur.round(pair[1])) for tasa, pair in sorted(itbms_acc.items())]
        isc_rows = [(rate_key, cur.round(pair[0]), cur.round(pair[1])) for rate_key, pair in sorted(isc_acc.items(), key=lambda kv: kv[0])]
        total_itbms = cur.round(sum((t for _, _, t in itbms_rows)))
        total_isc = cur.round(sum((t for _, _, t in isc_rows)))
        return {'itbms_rows': itbms_rows, 'isc_rows': isc_rows, 'total_itbms': total_itbms, 'total_isc': total_isc}

    def _hka_validate_merged_items_match_books(self, move, items, tax_parsed):
        """Merged line taxes keep the HKA formula; header must still match Odoo books."""
        move.ensure_one()
        if not items:
            raise UserError(_('Cannot send to DGI: merged invoice has no line items.'))
        cur = move.currency_id
        rnd = cur.rounding or 0.01
        sum_itbms = cur.round(sum(float(item.get('valorITBMS') or 0.0) for item in items))
        sum_isc = cur.round(sum(float(item.get('valorISC') or 0.0) for item in items))
        sum_total = cur.round(sum(float(item.get('valorTotal') or 0.0) for item in items))
        checks = [
            (sum_itbms, tax_parsed['total_itbms'], _('ITBMS')),
            (sum_isc, tax_parsed['total_isc'], _('ISC')),
            (sum_total, move.amount_total, _('total with tax')),
        ]
        for payload_amount, move_amount, label in checks:
            if float_compare(payload_amount, move_amount, precision_rounding=rnd) != 0:
                raise UserError(
                    _(
                        "Merged HKA payload does not match invoice %(label)s: "
                        "payload=%(payload).2f, move=%(move_amount).2f. "
                        "Turn off Merge DGI Lines for this invoice."
                    )
                    % {
                        'label': label,
                        'payload': payload_amount,
                        'move_amount': move_amount,
                    }
                )

    def _hka_validate_line_items_match_books(self, move, items, tax_parsed):
        """One row per invoice line: the rows must add up to the header."""
        cur = move.currency_id
        checks = [
            (sum(float(item.get('valorITBMS') or 0.0) for item in items), tax_parsed['total_itbms'], _('ITBMS')),
            (sum(float(item.get('valorISC') or 0.0) for item in items), tax_parsed['total_isc'], _('ISC')),
        ]
        for payload_amount, move_amount, label in checks:
            if not cur.is_zero(cur.round(payload_amount - move_amount)):
                raise UserError(
                    _(
                        "The e-factura lines do not add up to the invoice %(label)s: "
                        "lines=%(payload).2f, invoice=%(move_amount).2f."
                    )
                    % {'label': label, 'payload': payload_amount, 'move_amount': move_amount}
                )

    def _hka_validate_consolidated_items(self, move, items, tax_parsed):
        """Ensure consolidated listaItems match the move after rounding adjustments."""
        move.ensure_one()
        if not items:
            raise UserError(_('Cannot send to DGI: consolidated invoice has no line items.'))
        cur = move.currency_id
        rnd = cur.rounding or 0.01
        sum_b = cur.round(sum((float(x['precioItem']) for x in items)))
        sum_ib = cur.round(sum((float(x.get('valorITBMS') or 0) for x in items)))
        sum_isc = cur.round(sum((float(x.get('valorISC') or 0) for x in items)))
        sum_tot = cur.round(sum((float(x['valorTotal']) for x in items)))
        if move.move_type == 'out_invoice':
            for it in items:
                b = float(it['precioItem'])
                if float_compare(b, 0.0, precision_rounding=rnd) < 0:
                    raise UserError(_('Cannot send this customer invoice to DGI: consolidated detail has negative net amount (%(amt).2f). Check down payment / tax lines.') % {'amt': b})
        checks = [(sum_b, move.amount_untaxed, _('untaxed total')), (sum_ib, tax_parsed['total_itbms'], _('ITBMS')), (sum_isc, tax_parsed['total_isc'], _('ISC')), (sum_tot, move.amount_total, _('total with tax'))]
        for a, b, label in checks:
            if float_compare(a, b, precision_rounding=rnd) != 0:
                raise UserError(_('HKA consolidated payload does not match invoice %(label)s: payload=%(a).2f, move=%(b).2f') % {'label': label, 'a': a, 'b': b})

    def _hka_reconcile_lista_items_itbms(self, move, lista_items, tax_parsed):
        """Bring the valorITBMS of each rate to the invoice's tax for that rate.

        With "round per line" every row already carries the tax Odoo booked
        for its line and nothing changes. With "round globally" (or a tax
        amount edited by hand) the rows of a rate can be cents away from the
        books; the difference is then spread over the rows of that same rate,
        never over another rate.
        """
        move.ensure_one()
        cur = move.currency_id
        targets = {tasa: tax for tasa, _base, tax in tax_parsed['itbms_rows']}
        by_tasa = defaultdict(list)
        for it in lista_items:
            if 'valorITBMS' in it and 'tasaITBMS' in it:
                by_tasa[it['tasaITBMS']].append(it)
        for tasa, items_g in by_tasa.items():
            target = cur.round(targets.get(tasa, 0.0))
            sum_g = sum((float(it['valorITBMS']) for it in items_g))
            if not cur.is_zero(cur.round(sum_g - target)):
                if cur.is_zero(target):
                    for it in items_g:
                        it['valorITBMS'] = '{:.2f}'.format(0.0)
                elif cur.is_zero(sum_g):
                    # Every row rounds to zero but the books do not (many
                    # tiny lines, round globally): one cent per row, biggest
                    # rows first, keeps each row closest to its rate.
                    unit = cur.rounding or 0.01
                    ranked = sorted(items_g, key=lambda it: -float(it['precioItem']))
                    extra = defaultdict(float)
                    left = target
                    index = 0
                    while left > unit / 2.0:
                        extra[index % len(ranked)] += unit
                        left -= unit
                        index += 1
                    for position, amount in extra.items():
                        ranked[position]['valorITBMS'] = '{:.2f}'.format(cur.round(amount))
                elif sum_g > 0:
                    acc = 0.0
                    for idx, it in enumerate(items_g):
                        if idx == len(items_g) - 1:
                            v = cur.round(target - acc)
                        else:
                            v = cur.round(float(it['valorITBMS']) * target / sum_g)
                            acc += v
                        it['valorITBMS'] = '{:.2f}'.format(v)
            for it in items_g:
                self._hka_sync_item_valor_total(move, it)

    def _hka_itbms_tasa_for_line(self, move, line):
        """First ITBMS HKA tasa (00–03) on the line's taxes; default 00 if none."""
        move.ensure_one()
        for tax in line.tax_ids:
            if tax.hka_tax_code in ('00', '01', '02', '03'):
                return tax.hka_tax_code
        return '00'

    def _hka_group_item_lines_by_itbms_tasa(self, move, item_lines):
        """Positive product lines bucketed by their ITBMS HKA code."""
        buckets = defaultdict(lambda: self.env['account.move.line'])
        for line in item_lines:
            tasa = self._hka_itbms_tasa_for_line(move, line)
            buckets[tasa] |= line
        return buckets

    def _hka_group_item_lines_by_isc_rate(self, move, item_lines):
        """Positive lines that carry ISC (04), keyed by rounded ``hka_tax_isc_id.rate`` (tasaISC)."""
        buckets = defaultdict(lambda: self.env['account.move.line'])
        for line in item_lines:
            for tax in line.tax_ids:
                if tax.hka_tax_code == '04' and tax.hka_tax_isc_id:
                    rate_key = round(float(tax.hka_tax_isc_id.rate), 6)
                    buckets[rate_key] |= line
                    break
        return buckets

    def _hka_isc_base_per_rate_from_lines(self, move, product_lines):
        """Per rounded tasaISC: sum of Odoo ISC bases (``raw_base_amount_currency``) on product lines."""
        move.ensure_one()
        per_rate = defaultdict(float)
        for line in product_lines:
            if not line.tax_ids:
                continue
            base_line = move._prepare_product_base_line_for_taxes_computation(line)
            self.env['account.tax']._add_tax_details_in_base_line(base_line, move.company_id)
            for tax_data in base_line.get('tax_details', {}).get('taxes_data', []):
                tax = tax_data.get('tax')
                if tax and tax.hka_tax_code == '04' and tax.hka_tax_isc_id:
                    rate_key = round(float(tax.hka_tax_isc_id.rate), 6)
                    per_rate[rate_key] += float(tax_data.get('raw_base_amount_currency') or 0.0)
        return dict(per_rate)

    def _hka_join_descriptions_for_lines(self, move, lines, fallback):
        """U+2028-joined line names for listaItems descripcion (max 500)."""
        move.ensure_one()
        name_chunks = []
        for n in lines.mapped('name'):
            if not n:
                continue
            t = self._hka_normalize_lista_item_descripcion(n, truncate=False)
            if t:
                name_chunks.append(t)
        if name_chunks:
            return '\u2028'.join(name_chunks)[:500]
        return self._hka_normalize_lista_item_descripcion(fallback)

    def _hka_cpbs_fields(self, move, product, uom_code):
        """CPBS fields for government receivers. Requires a mapped product DGI code."""
        move.ensure_one()
        if move.partner_id.dgi_tipo_cliente_fe != '03':
            return {}
        if not product or not product.dgi_code_id or (not product.dgi_code_id.code):
            raise UserError(_('Product DGI/CPBS code is required when the receiver is a government entity (%s).') % (product.display_name if product else _('Unknown product')))
        code = product.dgi_code_id.code
        return {'codigoCPBS': code, 'codigoCPBSAbrev': code[:2], 'unidadMedidaCPBS': uom_code}

    def _hka_prepare_consolidated_invoice_items(self, move, item_lines, tax_parsed):
        """Build listaItems: one row per merged ITBMS tasa / ISC rate (net of all lines).

        Product descriptions are grouped by HKA tax: each row lists only lines sharing
        that ITBMS tasa or the same ISC ``tasaISC`` (rate).

        ``tax_parsed`` is returned by :meth:`_hka_parse_tax_totals_for_hka`.
        """
        move.ensure_one()
        default_ref = item_lines[0]
        names_all_fallback = default_ref.name or default_ref.product_id.name or _('Invoice')
        names_desc_all = self._hka_join_descriptions_for_lines(move, item_lines, names_all_fallback)
        itbms_line_buckets = self._hka_group_item_lines_by_itbms_tasa(move, item_lines)
        isc_line_buckets = self._hka_group_item_lines_by_isc_rate(move, item_lines)
        isc_base_from_lines = self._hka_isc_base_per_rate_from_lines(move, item_lines)

        def base_item_dict(ref_line):
            uom = ref_line.product_uom_id.dgi_code_id.code or 'und'
            it = {'cantidad': '1.00', 'unidadMedida': uom}
            if ref_line.product_id and ref_line.product_id.default_code:
                it['codigo'] = ref_line.product_id.default_code
            it.update(self._hka_cpbs_fields(move, ref_line.product_id, uom))
            return it
        itbms_rows = list(tax_parsed['itbms_rows'])
        isc_rows = list(tax_parsed['isc_rows'])
        total_itbms = tax_parsed['total_itbms']
        total_isc = tax_parsed['total_isc']
        isc_carry_net_only = not itbms_rows and isc_rows and move.currency_id.is_zero(total_itbms) and (not move.currency_id.is_zero(move.amount_untaxed))
        if not itbms_rows and (not move.currency_id.is_zero(move.amount_untaxed)):
            if not isc_carry_net_only:
                b0 = move.currency_id.round(move.amount_untaxed)
                itbms_rows = [('00', b0, 0.0)]
                total_itbms = 0.0
        items = []
        for tasa, base_raw, tax_raw in itbms_rows:
            lines_t = itbms_line_buckets.get(tasa, self.env['account.move.line'])
            ref_line = lines_t[:1] or default_ref
            fallback_lbl = '%s — %s' % (names_all_fallback, _('ITBMS %s') % tasa)
            desc = self._hka_join_descriptions_for_lines(move, lines_t, fallback_lbl).strip()
            if not desc:
                desc = (names_desc_all or _('ITBMS %s') % tasa)[:500]
            it = base_item_dict(ref_line)
            it['descripcion'] = desc[:500]
            b = move.currency_id.round(base_raw)
            tx = move.currency_id.round(tax_raw)
            it['precioUnitario'] = '{:.2f}'.format(b)
            it['precioItem'] = '{:.2f}'.format(b)
            it['tasaITBMS'] = tasa
            it['valorITBMS'] = '{:.2f}'.format(tx)
            it['valorTotal'] = '{:.2f}'.format(move.currency_id.round(b + tx))
            items.append(it)
        for rate_key, base_raw, isc_raw in isc_rows:
            rate_str = str(rate_key)
            lines_r = isc_line_buckets.get(rate_key, self.env['account.move.line'])
            ref_line = lines_r[:1] or default_ref
            isc_lbl = _('ISC %s') % rate_str
            fallback_lbl = '%s — %s' % (names_all_fallback, isc_lbl)
            desc = self._hka_join_descriptions_for_lines(move, lines_r, fallback_lbl).strip()
            if not desc:
                desc = (names_desc_all or isc_lbl)[:500]
            it = base_item_dict(ref_line)
            it['descripcion'] = desc[:500]
            b = move.currency_id.round(base_raw)
            if isc_carry_net_only and move.currency_id.is_zero(b):
                bline = isc_base_from_lines.get(rate_key)
                if bline and (not move.currency_id.is_zero(bline)):
                    b = move.currency_id.round(bline)
            isc_amt = move.currency_id.round(isc_raw)
            it['precioUnitario'] = '{:.2f}'.format(b)
            it['precioItem'] = '{:.2f}'.format(b)
            it['tasaITBMS'] = '00'
            it['valorITBMS'] = '{:.2f}'.format(0.0)
            it['tasaISC'] = rate_str
            it['valorISC'] = '{:.2f}'.format(isc_amt)
            it['valorTotal'] = '{:.2f}'.format(move.currency_id.round(b + isc_amt))
            items.append(it)
        if not items:
            it = base_item_dict(default_ref)
            it['descripcion'] = names_desc_all
            b = move.currency_id.round(move.amount_untaxed)
            t = move.currency_id.round(total_itbms)
            it['precioUnitario'] = it['precioItem'] = '{:.2f}'.format(b)
            it['tasaITBMS'] = '00'
            it['valorITBMS'] = '{:.2f}'.format(t)
            it['valorTotal'] = '{:.2f}'.format(move.currency_id.round(b + t))
            items.append(it)
        sum_b = sum((float(x['precioItem']) for x in items))
        sum_ib = sum((float(x.get('valorITBMS') or 0) for x in items))
        sum_isc = sum((float(x.get('valorISC') or 0) for x in items))
        db = move.currency_id.round(move.amount_untaxed - sum_b)
        dit = move.currency_id.round(total_itbms - sum_ib)
        dis = move.currency_id.round(total_isc - sum_isc)
        if items and (not move.currency_id.is_zero(db) or not move.currency_id.is_zero(dit) or (not move.currency_id.is_zero(dis))):
            _logger.debug('HKA consolidated drift adjustment move=%s db=%s dit=%s dis=%s', move.id, db, dit, dis)
            last = items[-1]
            b = move.currency_id.round(float(last['precioItem']) + db)
            last['precioUnitario'] = last['precioItem'] = '{:.2f}'.format(b)
            if 'valorITBMS' in last:
                vi = move.currency_id.round(float(last['valorITBMS']) + dit)
                last['valorITBMS'] = '{:.2f}'.format(vi)
            if 'valorISC' in last:
                vs = move.currency_id.round(float(last['valorISC']) + dis)
                last['valorISC'] = '{:.2f}'.format(vs)
            last['valorTotal'] = '{:.2f}'.format(move.currency_id.round(float(last['precioItem']) + float(last.get('valorITBMS') or 0) + float(last.get('valorISC') or 0)))
        self._hka_validate_consolidated_items(move, items, tax_parsed)
        return items

    def _check_mapping_codes(self, move):
        """Check if all mapping codes are present - collects all errors before raising"""
        move.ensure_one()
        errors = []
        if not move.invoice_date:
            errors.append(_('Invoice date is required before sending to DGI'))
        if not move.currency_id.dgi_code_id:
            errors.append(_('Currency DGI code is not set for currency %s') % move.currency_id.name)
        if not move.partner_id.country_id.dgi_code_id:
            errors.append(_('Country DGI code is not set for country %s') % move.partner_id.country_id.name)
        if move.move_type in ('out_invoice', 'out_refund'):
            if not move.partner_id.dgi_tipo_cliente_fe:
                errors.append(_('Partner DGI Customer Type is not set for partner %s') % move.partner_id.name)
        if not move.invoice_line_ids:
            errors.append(_('Invoice must have at least one line before sending to DGI'))
        errors.extend(self._dgi_product_line_tax_errors(move))
        for line in move.invoice_line_ids.filtered(lambda l: l.display_type == 'product' and l.product_uom_id):
            if move.partner_id.dgi_tipo_cliente_fe == '03' and (not line.product_id.dgi_code_id):
                errors.append(_("Product DGI/CPBS code is not set for product '%s' (line: %s). Required for government receivers.") % (line.product_id.name or _('Unknown'), line.name or line.id))
            if not line.product_uom_id.dgi_code_id:
                errors.append(_("UOM DGI code is not set for UOM '%s' (line: %s)") % (line.product_uom_id.name or _('Unknown'), line.name or line.id))
        if not move.journal_id.dgi_codigo_sucursal_emisor:
            errors.append(_('Journal Branch Code is not configured for journal %s') % move.journal_id.name)
        if not move.journal_id.dgi_punto_facturacion_fiscal:
            errors.append(_('Journal Fiscal Point is not configured for journal %s') % move.journal_id.name)
        elif move.journal_id.dgi_punto_facturacion_fiscal == '000':
            errors.append(_('Journal Fiscal Point cannot be 000'))
        number = (move.name or '').strip()
        if number and number != '/' and (not (number.isdigit() and len(number) == 10)):
            errors.append(_('Fiscal document number must be exactly 10 digits (0000000001 to 9999999999). Current value: %s') % number)
        pais = ''
        if move.partner_id.country_id and move.partner_id.country_id.dgi_code_id:
            pais = move.partner_id.country_id.dgi_code_id.code or ''
        elif move.partner_id.country_id:
            pais = 'ZZ'
        if move.hka_destino_operacion == '1' and pais and (pais != 'PA'):
            errors.append(_('Destination is Panama but the receiver country code is %s. Set Destination to Foreign or use a Panama partner.') % pais)
        if move.hka_destino_operacion == '2' and pais == 'PA':
            errors.append(_('Destination is Foreign but the receiver country code is PA. Set Destination to Panama or use a foreign partner.'))
        for line in move.invoice_line_ids.filtered(lambda l: l.display_type == 'product'):
            desc = (line.name or line.product_id.name or '').strip()
            if desc and len(desc) < 2:
                errors.append(_('Line description must be at least 2 characters (HKA). Line: %s') % desc)
        if errors:
            error_message = _('Cannot send invoice to DGI. Please fix the following issues:\n- %s') % '\n- '.join(errors)
            raise UserError(error_message)

    @api.model
    def validate_for_send(self, move):
        """Validate invoice before sending to DGI - common validation logic"""
        move.ensure_one()
        combo_errors = move._hka_combination_errors()
        if combo_errors:
            raise UserError('\n'.join(combo_errors))
        if move.move_type == 'out_invoice':
            if move.hka_tipo_documento in ('04', '05', '06', '07'):
                raise UserError(_("Invalid document type for customer invoice: '%s'. Customer invoices must use document types 01, 03, 08, 09, or 10.") % move.hka_tipo_documento)
        if not move.journal_id.use_dgi_electronic_invoicing:
            raise UserError(_('DGI Electronic Invoicing is not enabled for this journal'))
        if move.dgi_sent:
            raise UserError(_('This document has already been sent to DGI'))
        if move.state != 'posted':
            raise UserError(_('Only posted invoices can be sent to DGI'))
        self._check_mapping_codes(move)
        ref_errors = self._dgi_referenced_cufe_errors(move)
        if ref_errors:
            raise UserError('\n'.join(ref_errors))
        credit_errors = self._dgi_credit_note_total_errors(move)
        if credit_errors:
            raise UserError('\n'.join(credit_errors))
        plazo_errors = self._dgi_credit_payment_errors(move)
        if plazo_errors:
            raise UserError('\n'.join(plazo_errors))

    def _hka_merge_strategy(self, move):
        """Grouping used for this invoice.

        Government receivers need one CPBS code per line, so "everything with
        the same tax" falls back to grouping by DGI code for them.
        """
        strategy = move.hka_merge_strategy or HKA_MERGE_STRATEGY_DEFAULT
        if strategy == 'tax' and move.partner_id.dgi_tipo_cliente_fe == '03':
            return 'code_tax'
        return strategy

    def _hka_generic_uom_code(self, move):
        """Unit sent on a line merged regardless of unit."""
        return move.company_id.hka_generic_uom_id.code or HKA_GENERIC_UOM

    def _hka_dgi_code_merge_key(self, move, line):
        """Group key for merging. Unmapped products stay on their own line,
        except with the "same tax" strategy, which ignores the product."""
        move.ensure_one()
        strategy = self._hka_merge_strategy(move)
        isc_rate = None
        for tax in line.tax_ids:
            if tax.hka_tax_code == '04' and tax.hka_tax_isc_id:
                isc_rate = round(float(tax.hka_tax_isc_id.rate), 6)
                break
        tasa = self._hka_itbms_tasa_for_line(move, line)
        if strategy == 'tax':
            return ('tax', tasa, isc_rate)
        product = line.product_id
        dgi = product.dgi_code_id if product else False
        if not dgi:
            return ('line', line.id)
        if strategy == 'code_tax':
            return ('code', dgi.id, tasa, isc_rate, 0)
        uom_id = line.product_uom_id.id if line.product_uom_id else 0
        return ('code', dgi.id, tasa, isc_rate, uom_id)

    def _hka_line_tax_amounts(self, move, line):
        """Signed ITBMS/ISC amounts for one product line."""
        move.ensure_one()
        itbms_tasa = None
        itbms = 0.0
        isc_rate = None
        isc = 0.0
        if not line.tax_ids:
            return (itbms_tasa, itbms, isc_rate, isc)
        base_line = move._prepare_product_base_line_for_taxes_computation(line)
        self.env['account.tax']._add_tax_details_in_base_line(base_line, move.company_id)
        for tax_data in base_line.get('tax_details', {}).get('taxes_data', []):
            tax = tax_data.get('tax')
            if not tax or not tax.hka_tax_code:
                continue
            amount = tax_data.get('raw_tax_amount_currency', 0.0)
            if tax.hka_tax_code in ('00', '01', '02', '03'):
                itbms_tasa = tax.hka_tax_code
                itbms += amount
            elif tax.hka_tax_code == '04' and tax.hka_tax_isc_id:
                isc_rate = tax.hka_tax_isc_id.rate
                isc += amount
        return (itbms_tasa, itbms, isc_rate, isc)

    def _hka_prepare_line_item(self, move, line):
        """One HKA listaItems row from a single positive invoice line."""
        move.ensure_one()
        item = {'descripcion': self._hka_normalize_lista_item_descripcion(line.name or line.product_id.name or ''), 'cantidad': '{:.2f}'.format(line.quantity), 'precioUnitario': '{:.2f}'.format(line.price_unit), 'precioItem': '{:.2f}'.format(line.price_subtotal), 'valorTotal': '{:.2f}'.format(line.price_total)}
        if line.discount > 0:
            discount_amount = line.price_unit * (line.discount / 100)
            item['precioUnitarioDescuento'] = '{:.2f}'.format(discount_amount)
        if line.product_id and line.product_id.default_code:
            item['codigo'] = line.product_id.default_code[:20]
        # A line without product has no unit of measure in Odoo.
        item['unidadMedida'] = line.product_uom_id.dgi_code_id.code or HKA_GENERIC_UOM
        if getattr(line, 'is_downpayment', False):
            item['unidadMedida'] = 'und'
        item.update(self._hka_cpbs_fields(move, line.product_id, item.get('unidadMedida')))
        if line.tax_ids:
            mapped_hka = False
            base_line = move._prepare_product_base_line_for_taxes_computation(line)
            self.env['account.tax']._add_tax_details_in_base_line(base_line, move.company_id)
            for tax_data in base_line.get('tax_details', {}).get('taxes_data', []):
                tax = tax_data.get('tax')
                if tax and tax.hka_tax_code:
                    mapped_hka = True
                    tax_amount = move.currency_id.round(
                        abs(tax_data.get('raw_tax_amount_currency', 0.0))
                    )
                    if tax.hka_tax_code in ('00', '01', '02', '03'):
                        item['tasaITBMS'] = tax.hka_tax_code
                        item['valorITBMS'] = '{:.2f}'.format(tax_amount)
                    elif tax.hka_tax_code == '04':
                        item['tasaISC'] = str(tax.hka_tax_isc_id.rate)
                        item['valorISC'] = '{:.2f}'.format(tax_amount)
            if not mapped_hka:
                raise UserError(
                    _(
                        "Cannot build HKA payload: line '%s' has taxes but none "
                        "have an HKA tax code."
                    )
                    % (line.name or line.product_id.name or line.id)
                )
            if 'tasaITBMS' not in item:
                item['tasaITBMS'] = '00'
        else:
            item['tasaITBMS'] = '00'
        item.setdefault('valorITBMS', '0.00')
        self._hka_ensure_item_formula(move, item)
        return item

    def _hka_item_formula_holds(self, move, item):
        """HKA rejects items where cantidad * (precioUnitario - descuento) != precioItem.

        Strict on purpose: the raw product must round to precioItem whatever
        rounding mode the validator uses, so a half-cent difference (2.5 x
        3.33 = 8.325 vs 8.33) does not pass.
        """
        qty = float(item.get('cantidad') or 0)
        unit = float(item.get('precioUnitario') or 0)
        discount = float(item.get('precioUnitarioDescuento') or 0)
        precio = float(item.get('precioItem') or 0)
        half_unit = (move.currency_id.rounding or 0.01) / 2.0
        return abs(qty * (unit - discount) - precio) < half_unit - 1e-9

    def _hka_ensure_item_formula(self, move, item):
        """Fall back to quantity 1 x net price when the 2-decimal unit values drift.

        Unit prices with more decimals than the currency, fractional discounts
        (33.33 %) or 3-decimal quantities all round independently, so the HKA
        identity can miss by a cent. The merged path already sends quantity 1;
        do the same here instead of letting HKA reject the invoice.
        """
        if self._hka_item_formula_holds(move, item):
            return item
        item['cantidad'] = '1.00'
        item['precioUnitario'] = item['precioItem']
        item.pop('precioUnitarioDescuento', None)
        return item

    def _hka_positive_qty_lines_for_merge(self, move, lines):
        """Positive lines that can back a merged e-factura item."""
        move.ensure_one()
        rnd = move.currency_id.rounding or 0.01
        return lines.filtered(lambda line: line.quantity > 0 and float_compare(line.price_subtotal, 0.0, precision_rounding=rnd) >= 0)

    def _hka_prepare_merged_item_from_lines(self, move, lines):
        """Net one HKA item from lines that share a DGI code. None if the net is invalid.

        Merged rows are always quantity 1 with the net total as unit price so
        HKA's ``cantidad * precioUnitario == precioItem`` cannot drift.
        """
        move.ensure_one()
        rnd = move.currency_id.rounding or 0.01
        pos_lines = self._hka_positive_qty_lines_for_merge(move, lines)
        precio_item = move.currency_id.round(sum(lines.mapped('price_subtotal')))
        if not pos_lines or float_compare(precio_item, 0.0, precision_rounding=rnd) < 0:
            return None
        ref = pos_lines[:1] or lines[:1]
        fallback = ref.name or ref.product_id.name or _('Invoice')
        total_str = '{:.2f}'.format(precio_item)
        item = {'descripcion': self._hka_join_descriptions_for_lines(move, lines, fallback), 'cantidad': '1.00', 'precioUnitario': total_str, 'precioItem': total_str, 'valorTotal': total_str}
        strategy = self._hka_merge_strategy(move)
        codes = {product.default_code for product in lines.mapped('product_id') if product.default_code}
        if len(codes) == 1:
            item['codigo'] = codes.pop()[:20]
        elif strategy == 'tax':
            # Different products in one row: no single internal code applies.
            pass
        elif ref.product_id and ref.product_id.default_code:
            item['codigo'] = ref.product_id.default_code[:20]
        if any((getattr(line, 'is_downpayment', False) for line in lines)):
            item['unidadMedida'] = 'und'
        elif strategy != 'code_tax_unit' and len(lines) > 1:
            # Quantity is 1 for the whole group, so the lines' own units no
            # longer describe it: send the configured generic unit.
            item['unidadMedida'] = self._hka_generic_uom_code(move)
        else:
            uoms = {line.product_uom_id.dgi_code_id.code for line in pos_lines if line.product_uom_id.dgi_code_id}
            if len(uoms) == 1:
                item['unidadMedida'] = uoms.pop()
            elif ref.product_uom_id.dgi_code_id:
                item['unidadMedida'] = ref.product_uom_id.dgi_code_id.code
            else:
                item['unidadMedida'] = 'und'
        item.update(self._hka_cpbs_fields(move, ref.product_id, item.get('unidadMedida')))
        itbms_tasa = None
        isc_rate = None
        isc = 0.0
        for line in lines:
            line_tasa, _line_itbms, line_isc_rate, line_isc = self._hka_line_tax_amounts(move, line)
            if line_tasa:
                itbms_tasa = line_tasa
            if line_isc_rate is not None:
                isc_rate = line_isc_rate
                isc += line_isc
        item['tasaITBMS'] = itbms_tasa or '00'
        itbms = self._hka_itbms_amount_from_base(move, precio_item, item['tasaITBMS'])
        item['valorITBMS'] = '{:.2f}'.format(itbms)
        if isc_rate is not None:
            item['tasaISC'] = str(isc_rate)
            item['valorISC'] = '{:.2f}'.format(move.currency_id.round(isc))
        self._hka_sync_item_valor_total(move, item)
        return item

    def _hka_merge_groups(self, move, product_lines):
        """Invoice lines grouped by the merge strategy, in invoice order."""
        groups = defaultdict(lambda: self.env['account.move.line'])
        for line in product_lines:
            groups[self._hka_dgi_code_merge_key(move, line)] |= line
        return [lines for _key, lines in sorted(groups.items(), key=lambda kv: min(kv[1].ids))]

    def _hka_merge_group_text_key(self, move, lines):
        """Stable name of the merge group of ``lines``; a custom text of the
        invoice is attached to it (see ``account.move.dgi.line``)."""
        key = self._hka_dgi_code_merge_key(move, lines[:1])
        return '|'.join(str(part) for part in key)

    def _hka_item_text_keys(self, move, items, mode, groups=None):
        """Per listaItems row: the merge group it was built from, or None for
        a row that is a single invoice line."""
        if mode == 'merged':
            # A group split for tax rounding gives several rows: the first
            # keeps the group's key, the others get a numbered one, so each
            # row has a text of its own.
            keys = []
            seen = defaultdict(int)
            for lines in groups:
                if self._hka_group_is_single_line_item(lines):
                    keys.append(None)
                    continue
                key = self._hka_merge_group_text_key(move, lines)
                seen[key] += 1
                keys.append(key if seen[key] == 1 else '%s#%s' % (key, seen[key]))
            return keys
        if mode == 'consolidated':
            return [
                'tax|isc|%s' % item['tasaISC'] if item.get('tasaISC')
                else 'tax|itbms|%s' % (item.get('tasaITBMS') or '00')
                for item in items
            ]
        return [None] * len(items)

    def _hka_apply_custom_item_texts(self, move, items, item_keys):
        """Replace the description of merged rows the user renamed."""
        if not move.hka_rename_merged_lines or self.env.context.get('dgi_default_texts'):
            return
        texts = {
            line.group_key: line.custom_text.strip()
            for line in move.dgi_line_ids
            if line.group_key and (line.custom_text or '').strip()
        }
        for item, key in zip(items, item_keys):
            if key and key in texts:
                item['descripcion'] = self._hka_normalize_lista_item_descripcion(texts[key])

    def _hka_group_is_single_line_item(self, lines):
        return len(lines) == 1 and (not self._hka_line_requires_consolidated_payload(lines))

    def _hka_group_can_split(self, move, lines):
        """Only plain groups are split: positive lines without ISC."""
        if len(lines) < 2:
            return False
        if any(self._hka_line_requires_consolidated_payload(line) for line in lines):
            return False
        return not any(tax.hka_tax_code == '04' for tax in lines.tax_ids)

    def _hka_split_merge_groups_for_books(self, move, groups, tax_parsed):
        """Split merged groups until their ITBMS adds up to the invoice.

        HKA wants ``valorITBMS = precioItem * rate`` on every row, while Odoo
        rounds the tax per invoice line. One merged row can therefore be a
        cent away from the sum of its lines (12.5 h x 75 + 8 h x 75 ...).
        A group is split in two where that moves the total towards the books;
        when no single split helps, the groups of that tax are sent line by
        line. A tax rate that cannot be brought to the books keeps its groups
        as they were, and :meth:`_hka_validate_merged_items_match_books`
        reports it. Returns ``(groups, changed)``.
        """
        cur = move.currency_id
        half_unit = (cur.rounding or 0.01) / 2.0
        # Tax details are computed once per line; the search below is plain
        # arithmetic on these figures.
        line_tasa = {}
        line_tax = {}
        subtotal = {}
        for line in groups and self.env['account.move.line'].union(*groups):
            tasa, itbms, _isc_rate, _isc = self._hka_line_tax_amounts(move, line)
            line_tasa[line.id] = tasa or self._hka_itbms_tasa_for_line(move, line)
            line_tax[line.id] = cur.round(itbms)
            subtotal[line.id] = line.price_subtotal

        def chunk_itbms(ids, single_line_item):
            """valorITBMS of the row built from these lines."""
            if single_line_item:
                return abs(line_tax[ids[0]])
            base = cur.round(sum(subtotal[line_id] for line_id in ids))
            return self._hka_itbms_amount_from_base(move, base, line_tasa[ids[0]])

        # Book ITBMS per rate, from the lines. It is only trusted when it adds
        # up to the invoice (it does not under "round globally").
        target = defaultdict(float)
        for line_id, tax in line_tax.items():
            target[line_tasa[line_id]] += tax
        if not cur.is_zero(cur.round(sum(target.values()) - tax_parsed['total_itbms'])):
            return (groups, False)

        chunks = {}
        by_tasa = defaultdict(list)
        for position, lines in enumerate(groups):
            ids = tuple(lines.sorted('id').ids)
            chunks[position] = [(
                ids,
                self._hka_group_is_single_line_item(lines),
                self._hka_group_can_split(move, lines),
            )]
            by_tasa[line_tasa[ids[0]]].append(position)

        def total(candidate, positions):
            return sum(
                chunk_itbms(ids, single)
                for position in positions
                for ids, single, _can_split in candidate[position]
            )

        def best_split(ids, remaining):
            """Two pieces whose ITBMS moves one cent towards the books."""
            whole = chunk_itbms(ids, False)
            count = len(ids)
            cuts = [(ids[:size], ids[size:]) for size in sorted(
                range(1, count), key=lambda size: min(size, count - size)
            )]
            cuts += [((line_id,), tuple(i for i in ids if i != line_id)) for line_id in ids[1:-1]]
            for first, second in cuts:
                delta = cur.round(
                    chunk_itbms(first, len(first) == 1)
                    + chunk_itbms(second, len(second) == 1)
                    - whole
                )
                if cur.is_zero(delta) or (delta > 0) != (remaining > 0):
                    continue
                if abs(delta) <= abs(remaining) + half_unit:
                    return (first, second)
            return None

        changed = False
        for tasa, positions in by_tasa.items():
            goal = cur.round(target[tasa])
            trial = {position: list(chunks[position]) for position in positions}
            remaining = cur.round(goal - total(trial, positions))
            while not cur.is_zero(remaining):
                found = False
                for position in positions:
                    for index, (ids, _single, can_split) in enumerate(trial[position]):
                        pieces = can_split and len(ids) > 1 and best_split(ids, remaining)
                        if pieces:
                            trial[position][index:index + 1] = [
                                (piece, len(piece) == 1, True) for piece in pieces
                            ]
                            found = True
                            break
                    if found:
                        break
                if not found:
                    break
                # Every split moves the total by at least one cent, so this ends.
                remaining = cur.round(goal - total(trial, positions))
            if not cur.is_zero(remaining):
                # No combination of splits fits: try these groups line by line.
                trial = {
                    position: [
                        piece
                        for ids, single, can_split in chunks[position]
                        for piece in (
                            [((line_id,), True, True) for line_id in ids]
                            if can_split else [(ids, single, can_split)]
                        )
                    ]
                    for position in positions
                }
                if not cur.is_zero(cur.round(goal - total(trial, positions))):
                    continue
            if any(len(trial[position]) > 1 for position in positions):
                chunks.update(trial)
                changed = True
        Line = self.env['account.move.line']
        split_groups = [
            Line.browse(ids)
            for position in sorted(chunks)
            for ids, _single, _can_split in chunks[position]
        ]
        return (split_groups, changed)

    def _hka_prepare_merged_items_by_dgi_code(self, move, product_lines, groups=None):
        """One listaItems row per merge group. None if a group cannot be sent as-is."""
        move.ensure_one()
        if groups is None:
            groups = self._hka_merge_groups(move, product_lines)
        items = []
        for lines in groups:
            if self._hka_group_is_single_line_item(lines):
                items.append(self._hka_prepare_line_item(move, lines))
                continue
            item = self._hka_prepare_merged_item_from_lines(move, lines)
            if item is None:
                return None
            items.append(item)
        return items

    def _hka_line_requires_consolidated_payload(self, line):
        """Line cannot be sent as-is to HKA: negative quantity or negative untaxed subtotal."""
        move = line.move_id
        rnd = move.currency_id.rounding or 0.01
        if line.quantity < 0:
            return True
        return float_compare(line.price_subtotal, 0.0, precision_rounding=rnd) < 0

    @api.model
    def _hka_prepare_lista_items(self, move):
        """Build ``listaItems`` and the totals that depend on how it was built.

        Shared by :meth:`prepare` and the invoice preview so both always show
        the same lines. ``mode`` tells which path produced them: ``merged``
        (one row per DGI code), ``consolidated`` (one row per tax, used when a
        line is negative) or ``lines`` (one row per invoice line).
        """
        move.ensure_one()
        product_lines = move.invoice_line_ids.filtered(lambda l: l.display_type == 'product')
        item_lines = product_lines.filtered(lambda l: l.quantity > 0)
        consolidate_lines = product_lines.filtered(lambda l: self._hka_line_requires_consolidated_payload(l))
        if consolidate_lines and (not item_lines):
            raise UserError(_('Cannot send to DGI: invoice has no product line with positive quantity. At least one such line is required when other lines have negative quantity or negative subtotal.'))
        if consolidate_lines and any(
            len(line.tax_ids.filtered('hka_tax_code')) > 1
            and any(tax.hka_tax_code == '04' for tax in line.tax_ids)
            for line in product_lines
        ):
            # One row per tax would count the net of such a line twice.
            raise UserError(_(
                'Cannot send to DGI: this invoice has a negative line and a line '
                'that carries both ISC and ITBMS. Replace the negative line by a '
                'discount on the invoice lines, or put it on a credit note.'
            ))
        tax_parsed = self._hka_parse_tax_totals_for_hka(move)
        total_itbms = tax_parsed['total_itbms']
        total_isc = tax_parsed['total_isc']
        lista_items = []
        merged_items = None
        merge_split = False
        groups = None
        mode = 'lines'
        # Strategy "none" sends every line on its own. HKA takes no negative
        # line, so an invoice that has one still goes out consolidated per tax.
        if move.hka_merge_same_dgi_code and self._hka_merge_strategy(move) != 'none':
            groups, merge_split = self._hka_split_merge_groups_for_books(
                move, self._hka_merge_groups(move, product_lines), tax_parsed
            )
            merged_items = self._hka_prepare_merged_items_by_dgi_code(
                move, product_lines, groups=groups
            )
        if merged_items:
            lista_items = merged_items
            mode = 'merged'
            self._hka_validate_merged_items_match_books(move, lista_items, tax_parsed)
        elif consolidate_lines:
            lista_items = self._hka_prepare_consolidated_invoice_items(move, item_lines, tax_parsed)
            mode = 'consolidated'
        else:
            lista_items = [self._hka_prepare_line_item(move, line) for line in item_lines]
            self._hka_reconcile_lista_items_itbms(move, lista_items, tax_parsed)
            self._hka_validate_line_items_match_books(move, lista_items, tax_parsed)
        if not lista_items:
            raise UserError(_('Cannot send to DGI: invoice has no product lines for e-factura items.'))
        item_keys = self._hka_item_text_keys(move, lista_items, mode, groups=groups)
        self._hka_apply_custom_item_texts(move, lista_items, item_keys)
        hka_total = (
            move.currency_id.round(move.amount_total)
            if merged_items
            else move.currency_id.round(move.amount_untaxed + total_itbms + total_isc)
        )
        return {
            'items': lista_items,
            # Merge group behind each row, None for a single invoice line.
            'item_keys': item_keys,
            'mode': mode,
            'strategy': self._hka_merge_strategy(move),
            # Some merge groups were split so the tax matches the invoice.
            'merge_split': bool(merged_items) and merge_split,
            'total_itbms': total_itbms,
            'total_isc': total_isc,
            'hka_total': hka_total,
            'invoice_line_count': len(product_lines),
        }

    @api.model
    def prepare(self, move):
        """Prepare document data for HKA API Enviar method"""
        move.ensure_one()
        punto_facturacion = move.journal_id.dgi_punto_facturacion_fiscal
        datos_transaccion = {'tipoEmision': move.hka_tipo_emision, 'tipoDocumento': move.hka_tipo_documento, 'numeroDocumentoFiscal': move.name, 'puntoFacturacionFiscal': punto_facturacion, 'fechaEmision': self._format_dgi_datetime(move.invoice_date), 'naturalezaOperacion': move.hka_naturaleza_operacion, 'tipoOperacion': move.hka_tipo_operacion, 'destinoOperacion': move.hka_destino_operacion, 'formatoCAFE': move.hka_formato_cafe, 'entregaCAFE': move.hka_entrega_cafe, 'envioContenedor': move.hka_envio_contenedor, 'procesoGeneracion': move.hka_proceso_generacion, 'tipoSucursal': move.hka_tipo_sucursal, 'cliente': move.partner_id._prepare_dgi_cliente_data()}
        if move.hka_tipo_emision in HKA_CONTINGENCY_EMISSION:
            datos_transaccion['fechaInicioContingencia'] = self._format_dgi_datetime(move.hka_fecha_inicio_contingencia)
            datos_transaccion['motivoContingencia'] = (move.hka_motivo_contingencia or '').strip()
        if move.move_type == 'out_invoice' and move.hka_tipo_documento in HKA_TIPO_VENTA_DOCUMENTS and move.hka_tipo_venta:
            datos_transaccion['tipoVenta'] = move.hka_tipo_venta
        interes = self._prepare_dgi_informacion_interes(move)
        if interes:
            datos_transaccion['informacionInteres'] = interes
        items_data = self._hka_prepare_lista_items(move)
        lista_items = items_data['items']
        total_itbms = items_data['total_itbms']
        total_isc = items_data['total_isc']
        hka_total = items_data['hka_total']
        tiempo_pago = '2' if move.hka_forma_pago == '01' else '1'
        plazos = (
            self._hka_prepare_lista_pago_plazo(move, hka_total)
            if tiempo_pago == '2' else None
        )
        totales_sub_totales = {
            'totalPrecioNeto': '{:.2f}'.format(move.amount_untaxed),
            'totalITBMS': '{:.2f}'.format(total_itbms),
            'totalMontoGravado': '{:.2f}'.format(total_itbms + total_isc),
            'totalFactura': '{:.2f}'.format(hka_total),
            'totalValorRecibido': '{:.2f}'.format(hka_total),
            'totalTodosItems': '{:.2f}'.format(hka_total),
            'tiempoPago': tiempo_pago,
            'nroItems': str(len(lista_items)),
            'listaFormaPago': self._hka_prepare_lista_forma_pago(move, hka_total, plazos),
        }
        if plazos:
            totales_sub_totales['listaPagoPlazo'] = plazos
        if total_isc > 0:
            totales_sub_totales['totalISC'] = '{:.2f}'.format(total_isc)
        if move.hka_destino_operacion == '2' or move.partner_id.dgi_tipo_cliente_fe == '04':
            if not move.invoice_incoterm_id or not move.invoice_incoterm_id.dgi_code_id:
                raise UserError(_('Incoterm DGI code is not set for incoterm %s') % (move.invoice_incoterm_id.name if move.invoice_incoterm_id else ''))
            export_vals = {'condicionesEntrega': move.invoice_incoterm_id.dgi_code_id.code, 'monedaOperExportacion': move.currency_id.dgi_code_id.code}
            if move.currency_id.name != 'USD':
                usd = self.env.ref('base.USD')
                rate = move.currency_id._convert(1.0, usd, move.company_id, move.invoice_date or fields.Date.context_today(move))
                export_vals['tipoDeCambio'] = '{:.4f}'.format(rate)
                export_vals['montoMonedaExtranjera'] = '{:.4f}'.format(rate * move.amount_total)
            datos_transaccion['datosFacturaExportacion'] = export_vals
        if move.hka_tipo_documento == '04':
            ref_errors = self._dgi_referenced_cufe_errors(move)
            if ref_errors:
                raise UserError('\n'.join(ref_errors))
            original_invoice = move.reversed_entry_id
            datos_transaccion['listaDocsFiscalReferenciados'] = [{
                'fechaEmisionDocFiscalReferenciado': self._format_dgi_datetime(original_invoice.invoice_date),
                'cufeFEReferenciada': original_invoice.dgi_cufe,
            }]
        documento = {'codigoSucursalEmisor': move.journal_id.dgi_codigo_sucursal_emisor, 'datosTransaccion': datos_transaccion, 'listaItems': lista_items, 'totalesSubTotales': totales_sub_totales}
        return {'documento': documento}

    def _dgi_requires_product_line_taxes(self, move):
        """Customer invoices/refunds on a DGI journal must have a tax on every product line."""
        move.ensure_one()
        return move.journal_id.use_dgi_electronic_invoicing and move.move_type in ('out_invoice', 'out_refund')

    def _dgi_hka_tax_mapping_errors(self, tax):
        """HKA codes must be set and match the Odoo tax rate (00/01/02/03)."""
        if not tax.hka_tax_code:
            return [_("Tax '%s' has no HKA tax code. Map it to 00, 01, 02, 03, or 04 before confirming a DGI invoice.") % tax.display_name]
        if tax.hka_tax_code in HKA_ITBMS_RATES:
            expected = HKA_ITBMS_RATES[tax.hka_tax_code] * 100.0
            if tax.amount_type != 'percent' or float_compare(tax.amount, expected, precision_digits=2):
                return [_("Tax '%(tax)s' is HKA code %(code)s (%(expected)g%%) but its Odoo rate is %(actual)g%%.") % {'tax': tax.display_name, 'code': tax.hka_tax_code, 'expected': expected, 'actual': tax.amount}]
            return []
        if tax.hka_tax_code == '04' and (not tax.hka_tax_isc_id):
            return [_("Tax '%s' is HKA ISC (04) but has no HKA ISC rate.") % tax.display_name]
        return []

    def _dgi_product_line_tax_errors(self, move):
        move.ensure_one()
        errors = []
        for line in move.invoice_line_ids.filtered(lambda line: line.display_type == 'product'):
            if not line.tax_ids:
                errors.append(_("Tax is required on invoice line '%s'. Use a 0%% tax for exempt lines.") % (line.name or line.product_id.name or line.id))
                continue
            for tax in line.tax_ids:
                errors.extend(self._dgi_hka_tax_mapping_errors(tax))
        return errors

    def _dgi_referenced_cufe_errors(self, move):
        """Electronic credit notes (04) must reference a 66-character CUFE."""
        move.ensure_one()
        if move.hka_tipo_documento != '04':
            return []
        origin = move.reversed_entry_id
        if not origin:
            return [
                _(
                    "Document type 04 requires the original e-factura. "
                    "Create this credit note from the posted invoice."
                )
            ]
        cufe = origin.dgi_cufe or ''
        if len(cufe) != 66:
            return [
                _(
                    "Cannot send credit note: referenced CUFE must be 66 characters "
                    "(HKA cufeFEReferenciada). Current length: %s"
                )
                % len(cufe)
            ]
        if not origin.invoice_date:
            return [
                _("Cannot send credit note: Original invoice date is missing for invoice %s")
                % origin.name
            ]
        return []

    def _dgi_credit_note_total_errors(self, move):
        """Tipo 04 cannot exceed the referenced invoice total (DGI B606h)."""
        move.ensure_one()
        if move.hka_tipo_documento != '04' or not move.reversed_entry_id:
            return []
        origin = move.reversed_entry_id
        rounding = move.currency_id.rounding or 0.01
        if float_compare(move.amount_total, origin.amount_total, precision_rounding=rounding) > 0:
            return [
                _(
                    "Credit note total %(credit).2f exceeds referenced invoice "
                    "%(origin)s total %(origin_total).2f."
                )
                % {
                    "credit": move.amount_total,
                    "origin": origin.name,
                    "origin_total": origin.amount_total,
                }
            ]
        return []

    def _dgi_credit_payment_errors(self, move):
        """HKA tiempoPago 2 requires listaPagoPlazo from receivable installments."""
        move.ensure_one()
        if move.hka_forma_pago != '01':
            return []
        lines = self._hka_receivable_installment_lines(move)
        if lines:
            if any(not line.date_maturity for line in lines):
                return [
                    _("Each credit installment needs a due date when Payment Method is 01 (Credit).")
                ]
            return []
        if not move.invoice_date_due:
            return [_("Invoice due date is required when Payment Method is 01 (Credit).")]
        return []

    def _check_dgi_product_line_taxes(self, move):
        move.ensure_one()
        errors = self._dgi_product_line_tax_errors(move)
        if errors:
            raise UserError('\n'.join(errors))

    def _check_dgi_credit_payment(self, move):
        move.ensure_one()
        errors = self._dgi_credit_payment_errors(move)
        if errors:
            raise UserError('\n'.join(errors))
