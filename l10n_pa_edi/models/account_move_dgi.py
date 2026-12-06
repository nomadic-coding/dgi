# -*- coding: utf-8 -*-

import base64
import logging

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import formatLang

from odoo.addons.l10n_pa_edi.models.dgi_payload import HKA_ITBMS_RATES

_logger = logging.getLogger(__name__)


class AccountMoveDgi(models.Model):
    _inherit = "account.move"

    def _prepare_dgi_document_data(self):
        return self.env["l10n.pa.edi.payload"].prepare(self)

    def _validate_before_send_to_dgi(self):
        return self.env["l10n.pa.edi.payload"].validate_for_send(self)

    def _dgi_referenced_cufe_errors(self):
        return self.env["l10n.pa.edi.payload"]._dgi_referenced_cufe_errors(self)

    def _dgi_product_line_tax_errors(self):
        return self.env["l10n.pa.edi.payload"]._dgi_product_line_tax_errors(self)

    def _dgi_requires_product_line_taxes(self):
        return self.env["l10n.pa.edi.payload"]._dgi_requires_product_line_taxes(self)

    def _check_dgi_product_line_taxes(self):
        return self.env["l10n.pa.edi.payload"]._check_dgi_product_line_taxes(self)

    def _dgi_hka_tax_mapping_errors(self, tax):
        return self.env["l10n.pa.edi.payload"]._dgi_hka_tax_mapping_errors(tax)

    def _dgi_credit_payment_errors(self):
        return self.env["l10n.pa.edi.payload"]._dgi_credit_payment_errors(self)

    def _check_dgi_credit_payment(self):
        return self.env["l10n.pa.edi.payload"]._check_dgi_credit_payment(self)

    def _l10n_pa_hka_edi_documents(self):
        return self.edi_document_ids.filtered(
            lambda doc: doc.edi_format_id.code == "pa_dgi_hka"
        )

    def _send_to_dgi_internal(self, document_data=None):
        """Send the invoice payload to HKA and persist the DGI response fields."""
        self.ensure_one()

        # Do not FOR UPDATE this move here. account.edi already locks the EDI
        # document, and an exclusive lock deadlocks the independent HKA log /
        # CUFE cursors that insert against this row.
        self.invalidate_recordset(["dgi_status", "dgi_cufe"])
        if self.dgi_cufe and self._dgi_status_is("procesado", "anulado"):
            raise UserError(_("This document has already been sent to DGI"))

        hka_api = self.env["l10n_pa_edi.hka_api"]
        if document_data is None:
            document_data = self._prepare_dgi_document_data()
        result = hka_api.enviar(document_data, move_id=self.id)
        if result.get("success") and not result.get("dgi_cufe"):
            result = dict(result)
            result["success"] = False
            result["status"] = "Error: missing CUFE"
            result["error_message"] = result.get("error_message") or _(
                "HKA accepted the request but did not return a CUFE."
            )

        fields_to_write = {
            "dgi_status": result["status"],
            "dgi_error_message": result["error_message"],
        }
        if result["success"]:
            fields_to_write.update({
                "dgi_sent_date": fields.Datetime.now(),
                "dgi_cufe": result["dgi_cufe"],
                "dgi_qr": result["dgi_qr"],
                "dgi_fecha_recepcion": result["dgi_fecha_recepcion"],
                "dgi_protocolo_autorizacion": result["dgi_protocolo_autorizacion"],
            })
            self._dgi_commit_api_fields(fields_to_write)
        else:
            self._dgi_write_api_fields(fields_to_write)

        return result

    def action_send_to_dgi(self):
        """Send the queued HKA EDI document now (Send to DGI button)."""
        self.ensure_one()
        if self.state != "posted":
            raise UserError(_("Only posted invoices can be sent to DGI"))
        if self.dgi_sent:
            raise UserError(_("This document has already been sent to DGI"))
        documents = self._l10n_pa_hka_edi_documents().filtered(
            lambda doc: doc.state == "to_send"
        )
        if not documents:
            raise UserError(
                _("DGI Electronic Invoicing is not enabled for this journal")
            )
        # The user asked for the send: from here on the document behaves like
        # any queued one, so a failed attempt can use the standard Retry.
        held = documents.filtered("dgi_manual_send")
        if held:
            # Fail fast on a double click instead of queueing behind the first
            # request for the whole HKA call.
            try:
                with self.env.cr.savepoint(flush=False):
                    self.env.cr.execute(
                        "SELECT id FROM account_edi_document WHERE id IN %s "
                        "FOR UPDATE NOWAIT",
                        [tuple(held.ids)],
                    )
            except psycopg2.errors.LockNotAvailable:
                raise UserError(
                    _("This document is being sent by another process already.")
                ) from None
            held.sudo().dgi_manual_send = False
        self.action_process_edi_web_services(with_commit=False)
        return True

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        moves._dgi_sync_lines()
        return moves

    # Changes that can alter the DGI lines of an invoice.
    _DGI_LINES_SOURCE_FIELDS = frozenset({
        "invoice_line_ids",
        "line_ids",
        "partner_id",
        "currency_id",
        "journal_id",
        "fiscal_position_id",
        "hka_rename_merged_lines",
        "hka_merge_same_dgi_code",
        "hka_merge_strategy",
    })

    def write(self, vals):
        res = super().write(vals)
        if self._DGI_LINES_SOURCE_FIELDS & set(vals):
            self._dgi_sync_lines()
        return res

    def _dgi_line_values(self):
        """Values of the DGI lines of this invoice, without custom texts."""
        self.ensure_one()
        data = self.env["l10n.pa.edi.payload"].with_context(
            dgi_default_texts=True
        )._hka_prepare_lista_items(self)
        rows = []
        for sequence, (item, key) in enumerate(
            zip(data["items"], data["item_keys"]), start=1
        ):
            rate = HKA_ITBMS_RATES.get(item.get("tasaITBMS") or "00", 0.0)
            rows.append({
                "sequence": sequence,
                "group_key": key or False,
                "is_merged": bool(key),
                "default_text": (item.get("descripcion") or "").replace(
                    "\u2028", "\n"
                ),
                "quantity": item.get("cantidad") or "",
                "uom": item.get("unidadMedida") or "",
                "amount_net": float(item.get("precioItem") or 0.0),
                "itbms_rate": "%g%%" % (rate * 100.0),
                "amount_itbms": float(item.get("valorITBMS") or 0.0),
                "amount_total": float(item.get("valorTotal") or 0.0),
            })
        return rows

    def _dgi_sync_lines(self):
        """Rebuild the editable DGI lines of invoices that rename merged lines.

        Runs when such an invoice is saved. A custom text is carried over to
        the row with the same merge group; texts of groups that no longer
        exist are dropped. Invoices with the option off are left alone, so
        texts typed earlier come back if it is switched on again.
        """
        # Derived rows: whoever may save the invoice gets them rebuilt.
        Line = self.env["account.move.dgi.line"].sudo()
        for move in self:
            if not (
                move.hka_rename_merged_lines
                and move.move_type in ("out_invoice", "out_refund")
                and move.journal_id.use_dgi_electronic_invoicing
                and move.state != "cancel"
                and not move.dgi_sent
            ):
                continue
            try:
                rows = move._dgi_line_values()
            except UserError:
                # The preview shows why; keep the texts until it builds again.
                continue
            except psycopg2.Error:
                # Never hide a database error: the transaction is unusable.
                raise
            except Exception:  # pylint: disable=broad-except
                _logger.warning(
                    "DGI lines could not be built for move %s", move.id, exc_info=True
                )
                continue
            existing = move.sudo().dgi_line_ids.sorted("sequence")
            custom = {
                line.group_key: line.custom_text
                for line in existing
                if line.group_key and line.custom_text
            }
            for row in rows:
                row["custom_text"] = custom.get(row["group_key"]) or False
            keys = list(rows[0]) if rows else []
            current = [{key: line[key] for key in keys} for line in existing]
            if rows == current:
                continue
            existing.unlink()
            Line.create([dict(row, move_id=move.id) for row in rows])

    def _dgi_items_preview_values(self):
        """Rendering values for the DGI lines preview of one saved invoice."""
        self.ensure_one()
        currency = self.currency_id

        def money(amount):
            return formatLang(self.env, amount, currency_obj=currency)

        try:
            data = self.env["l10n.pa.edi.payload"]._hka_prepare_lista_items(self)
        except UserError as err:
            return {"error": str(err)}
        except Exception:  # pylint: disable=broad-except
            # Display only: a draft with half-entered data must still open.
            _logger.warning(
                "DGI lines preview failed for move %s", self.id, exc_info=True
            )
            return {"error": _("The DGI lines cannot be built for this invoice yet.")}

        rows = []
        totals = {"net": 0.0, "itbms": 0.0, "isc": 0.0, "total": 0.0}
        for number, item in enumerate(data["items"], start=1):
            net = float(item.get("precioItem") or 0.0)
            itbms = float(item.get("valorITBMS") or 0.0)
            isc = float(item.get("valorISC") or 0.0)
            total = float(item.get("valorTotal") or 0.0)
            discount = float(item.get("precioUnitarioDescuento") or 0.0)
            totals["net"] += net
            totals["itbms"] += itbms
            totals["isc"] += isc
            totals["total"] += total
            rate = HKA_ITBMS_RATES.get(item.get("tasaITBMS") or "00", 0.0)
            rows.append({
                "number": number,
                "code": item.get("codigo") or "",
                # HKA joins merged names with U+2028; show one name per row.
                "description": (item.get("descripcion") or "").replace(
                    "\u2028", "\n"
                ),
                "quantity": item.get("cantidad") or "",
                "uom": item.get("unidadMedida") or "",
                "price_unit": money(float(item.get("precioUnitario") or 0.0)),
                "discount": money(discount) if discount else "",
                "net": money(net),
                "itbms_rate": "%g%%" % (rate * 100.0),
                "itbms": money(itbms),
                "isc_rate": item.get("tasaISC") or "",
                "isc": money(isc) if item.get("valorISC") else "",
                "total": money(total),
            })
        return {
            "error": False,
            "mode": data["mode"],
            "strategy": data["strategy"],
            "merge_split": data["merge_split"],
            "rename": self.hka_rename_merged_lines,
            "invoice_line_count": data["invoice_line_count"],
            "rows": rows,
            "has_discount": any(row["discount"] for row in rows),
            "has_isc": any(row["isc"] for row in rows),
            "total_net": money(totals["net"]),
            "total_itbms": money(totals["itbms"]),
            "total_isc": money(totals["isc"]),
            "total": money(totals["total"]),
        }

    def _compute_dgi_items_preview(self):
        """HTML table of the e-factura lines as they will be sent to DGI.

        Built from the saved invoice with the same code that builds the HKA
        payload, so unsaved edits show up after saving. Empty when nothing
        will be sent: other journals, already sent, or no product line yet.
        """
        for move in self:
            saved = move._origin
            if (
                not saved
                or saved.move_type not in ("out_invoice", "out_refund")
                or not saved.journal_id.use_dgi_electronic_invoicing
                or saved.dgi_sent
                or not saved.invoice_line_ids.filtered(
                    lambda line: line.display_type == "product"
                )
            ):
                move.dgi_items_preview = False
                continue
            move.dgi_items_preview = self.env["ir.qweb"]._render(
                "l10n_pa_edi.dgi_items_preview_table",
                saved._dgi_items_preview_values(),
            )

    def _need_cancel_request(self):
        """Block direct cancel of a procesado e-factura; allow it after DGI anulación."""
        if self._dgi_status_is("anulado"):
            return False
        if self._dgi_status_is("procesado") and self.dgi_sent:
            return True
        return super()._need_cancel_request()

    def button_request_cancel(self):
        """Override to open DGI cancellation wizard when invoice is sent to DGI"""
        # If invoice is sent to DGI, use DGI cancellation wizard
        if self.dgi_sent and self._dgi_status_is("procesado"):
            return self.action_cancel_dgi()
        return super().button_request_cancel()

    def action_cancel_dgi(self):
        """Open wizard to cancel invoice in DGI"""
        self.ensure_one()
        if not self.env.user.has_group("account.group_account_manager"):
            raise UserError(_("Only accounting managers can cancel invoices in DGI."))
        if self._is_dgi_anulado():
            raise UserError(
                _(
                    "This invoice has already been canceled in DGI and cannot be modified."
                )
            )
        if not self.dgi_sent:
            raise UserError(_("This invoice has not been sent to DGI yet."))
        if not self.dgi_cufe:
            raise UserError(
                _(
                    "Cannot cancel invoice: CUFE not available. The invoice may not have been successfully sent to DGI."
                )
            )

        return {
            "type": "ir.actions.act_window",
            "name": _("Cancel Invoice in DGI"),
            "res_model": "dgi.anulacion.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"active_id": self.id},
        }

    def button_cancel_posted_moves(self):
        """Collect the HKA motivo before requesting EDI cancellation."""
        dgi_moves = self.filtered(
            lambda move: move.dgi_sent and move._dgi_status_is("procesado")
        )
        if dgi_moves:
            if len(self) > 1:
                raise UserError(
                    _("Cancel DGI invoices one at a time so each can have its own reason.")
                )
            return self.action_cancel_dgi()
        return super().button_cancel_posted_moves()

    def button_force_cancel(self):
        for move in self:
            if move.dgi_sent and move._dgi_status_is("procesado"):
                raise UserError(
                    _(
                        "Cannot cancel: Invoice %s is processed in DGI. "
                        "Use Request Cancel on the invoice first."
                    )
                    % move.display_name
                )
        return super().button_force_cancel()

    def _dgi_check_not_held_by_hka(self):
        """Refuse to take back an invoice HKA holds, or may hold, while Odoo
        has no CUFE for it: an Enviar was accepted but its transaction was
        lost, or the reply never arrived. Sending again settles it."""
        Log = self.env["hka.api.log"]
        for move in self:
            if (
                move.dgi_cufe
                or not move.name
                or move.name == "/"
                or move.move_type not in ("out_invoice", "out_refund")
                or not move.journal_id.use_dgi_electronic_invoicing
            ):
                continue
            log = Log._enviar_outcome_unknown(
                move.company_id, Log._document_key_from_move(move)
            )
            if log:
                raise UserError(
                    _(
                        "Invoice %(invoice)s may already be registered in DGI: "
                        "HKA API log #%(log)s shows a send that was accepted "
                        "or got no answer. Send it to DGI again first; Odoo "
                        "then takes over the result from HKA."
                    )
                    % {"invoice": move.display_name, "log": log.id}
                )

    def button_draft(self):
        """Block reset to draft after DGI anulación, except the EDI cancel postprocess."""
        self._dgi_check_not_held_by_hka()
        for move in self:
            if not move._is_dgi_anulado():
                continue
            if move.state == "posted" and move.edi_state == "cancelled":
                continue
            raise UserError(
                _(
                    "Cannot reset to draft: Invoice %s has been canceled in DGI and cannot be modified."
                )
                % move.display_name
            )
        return super().button_draft()

    def button_cancel(self):
        """Block cancel of a live DGI invoice; allow Odoo cancel after DGI anulación."""
        self._dgi_check_not_held_by_hka()
        for move in self:
            if move.dgi_sent and move._dgi_status_is("procesado"):
                raise UserError(
                    _(
                        "Cannot cancel: Invoice %s is processed in DGI. "
                        "Use Request Cancel on the invoice first."
                    )
                    % move.display_name
                )
        return super().button_cancel()

    def action_reverse(self):
        """Override to prevent creating credit note if canceled in DGI"""
        for move in self:
            if move._is_dgi_anulado():
                raise UserError(
                    _(
                        "Cannot create credit note: Invoice %s has been canceled in DGI and cannot be modified."
                    )
                    % move.display_name
                )
        return super().action_reverse()

    def _dgi_download_efactura_file(self, tipo_archivo, mimetype):
        """Fetch the CAFE PDF/XML from HKA and return a download action.

        The file is stored once per invoice and file name; repeated clicks
        refresh that attachment instead of piling up duplicates.
        """
        self.ensure_one()

        if not self.dgi_cufe:
            raise UserError(_("Cannot download e-factura: CUFE not available"))

        if not self.name:
            raise UserError(
                _("Cannot download e-factura: Document number not available")
            )

        hka_api = self.env["l10n_pa_edi.hka_api"]
        result = hka_api.descargar(
            cufe=self.dgi_cufe,
            numero_documento=self.name,
            tipo_archivo=tipo_archivo,
            move_id=self.id,
        )

        if not result["success"]:
            raise UserError(
                _("Failed to download e-factura %(type)s: %(error)s")
                % {"type": tipo_archivo, "error": result["error_message"]}
            )

        Attachment = self.env["ir.attachment"]
        values = {
            "name": result["file_name"],
            "datas": base64.b64encode(result["file_content"]),
            "res_model": "account.move",
            "res_id": self.id,
            "mimetype": mimetype,
        }
        attachment = Attachment.search(
            [
                ("res_model", "=", "account.move"),
                ("res_id", "=", self.id),
                ("name", "=", result["file_name"]),
            ],
            order="id desc",
            limit=1,
        )
        if attachment:
            attachment.write(values)
        else:
            attachment = Attachment.create(values)

        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{attachment.id}?download=true",
            "target": "self",
        }

    def action_download_efactura(self):
        """Download E-Factura PDF from DGI"""
        return self._dgi_download_efactura_file("PDF", "application/pdf")

    def action_download_efactura_xml(self):
        """Download E-Factura XML from DGI"""
        return self._dgi_download_efactura_file("XML", "application/xml")

    def _post(self, soft=True):
        for move in self.filtered(lambda move: move._dgi_requires_product_line_taxes()):
            move._check_dgi_product_line_taxes()
            move._check_dgi_credit_payment()
        posted = super()._post(soft=soft)
        posted._dgi_apply_send_mode()
        return posted

    def _dgi_apply_send_mode(self):
        """Stamp the company send mode on the HKA documents queued by this post.

        The mode is stored per document, so switching the company setting later
        neither holds nor releases invoices that are already confirmed.
        """
        held = released = self.env["account.edi.document"]
        for move in self:
            documents = move._l10n_pa_hka_edi_documents().filtered(
                lambda doc: doc.state == "to_send"
            )
            # A re-posted invoice that already has a CUFE is not sent again; it
            # only needs the EDI run to mark its document as sent.
            if move.company_id.dgi_send_mode == "manual" and not move.dgi_cufe:
                held |= documents
            else:
                released |= documents
        held.filtered(lambda doc: not doc.dgi_manual_send).sudo().dgi_manual_send = True
        released.filtered("dgi_manual_send").sudo().dgi_manual_send = False

    def _set_next_sequence(self):
        """Override to use DGI sequence for electronic invoices."""
        self.ensure_one()

        # Check if we should use DGI sequence
        if self._should_use_dgi_sequence():
            return self._set_dgi_sequence()

        # Otherwise use standard Odoo sequence logic
        return super()._set_next_sequence()

    def _should_use_dgi_sequence(self):
        """Determine if DGI sequence should be used for this move."""
        return (
            self.journal_id.use_dgi_electronic_invoicing
            and self.journal_id.dgi_sequence_id
            and self.move_type in ("out_invoice", "out_refund")
            and self.state == "posted"
        )

    def _set_dgi_sequence(self):
        """Generate invoice name using DGI sequence."""
        self.ensure_one()
        sequence = self.journal_id.dgi_sequence_id

        if not sequence:
            raise UserError(
                _(
                    "No DGI sequence configured for journal '%(journal)s'. "
                    "Please configure one in the journal settings."
                )
                % {"journal": self.journal_id.name}
            )

        # Generate the next sequence number using the invoice date
        new_name = sequence.with_context(ir_sequence_date=self.date).next_by_id()

        if not new_name:
            raise UserError(
                _(
                    "Could not generate invoice number from DGI sequence '%(sequence)s'. "
                    "Please check the sequence configuration."
                )
                % {"sequence": sequence.name}
            )

        # Set the name
        self.name = new_name
        return True

    def action_view_hka_api_logs(self):
        """Open the API logs for this invoice."""
        self.ensure_one()
        if not self.env.user.has_group("account.group_account_manager"):
            raise UserError(_("Only accounting managers can open HKA API logs."))
        return {
            "type": "ir.actions.act_window",
            "name": _("HKA API Logs"),
            "res_model": "hka.api.log",
            "view_mode": "list,form",
            "domain": self._hka_api_log_domain(),
            "context": {"default_move_id": self.id},
        }

