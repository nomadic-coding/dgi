# -*- coding: utf-8 -*-

import json
import logging
import time
from datetime import datetime, timedelta

import requests
from odoo import _, api, models
from odoo.exceptions import AccessError, UserError

_logger = logging.getLogger(__name__)


class HkaReplyLostError(UserError):
    """The request left for HKA but no usable reply came back.

    HKA may or may not have processed it, so the outcome is unknown. Raised
    instead of a plain UserError so Enviar can log the attempt as unanswered.
    """


class HkaApi(models.AbstractModel):
    """HKA API Client for Panama Electronic Invoicing"""

    _name = "l10n_pa_edi.hka_api"
    _description = "HKA API Client"

    @api.model
    def _auto_map_defaults(self):
        """Idempotent catalog/tax mapping, also run on module update."""
        from odoo.addons.l10n_pa_edi.hooks import (
            _auto_map_dgi_catalogs,
            _auto_map_l10n_pa_taxes,
        )

        _auto_map_dgi_catalogs(self.env)
        _auto_map_l10n_pa_taxes(self.env)

    def _check_hka_user_access(self):
        if not self.env.user.has_group("account.group_account_invoice"):
            raise AccessError(
                _("You need invoicing rights to call the HKA electronic invoice API.")
            )

    @api.model
    def _company_from_move(self, move_id=None):
        if move_id:
            move = self.env["account.move"].browse(move_id)
            if move.exists():
                return move.company_id
        return self.env.company

    @api.model
    def _get_company(self, company=None):
        return (company or self.env.company).sudo()

    @api.model
    def _get_config(self, company=None):
        """Get HKA configuration from the company (not database-wide ICP)."""
        company = self._get_company(company)
        return {
            "api_url": (company.hka_api_url or "").strip(),
            "usuario": company.hka_usuario or "",
            "clave": company.hka_clave or "",
            "timeout": int(company.hka_timeout or 30),
            "verify_ssl": bool(company.hka_verify_ssl),
            "company_name": company.name,
        }

    @api.model
    def _check_config(self, config):
        """Fail early with a clear message instead of a requests URL error."""
        missing = []
        if not config.get("api_url"):
            missing.append(_("HKA API URL"))
        if not config.get("usuario"):
            missing.append(_("HKA Usuario"))
        if not config.get("clave"):
            missing.append(_("HKA Clave"))
        if missing:
            raise UserError(
                _(
                    "HKA electronic invoicing is not configured for company "
                    "%(company)s. Missing: %(fields)s. Set them under "
                    "Settings > Panama Electronic Invoicing."
                )
                % {
                    "company": config.get("company_name") or "",
                    "fields": ", ".join(missing),
                }
            )

    @api.model
    def _get_access_token(self, company=None):
        """Get a JWT cached on the company, or authenticate for a new one."""
        company = self._get_company(company)
        token = company.hka_auth_token or ""
        expiry_str = company.hka_auth_token_expiry or ""

        if token and expiry_str:
            try:
                expiry = datetime.fromisoformat(expiry_str)
                if expiry > datetime.now():
                    _logger.debug("Using cached HKA token for company %s", company.id)
                    return token
            except ValueError:
                pass

        _logger.info("Authenticating with HKA to get new JWT token")
        token = self._authenticate(company=company)

        expiry = datetime.now() + timedelta(minutes=55)
        company.write({
            "hka_auth_token": token,
            "hka_auth_token_expiry": expiry.isoformat(),
        })

        return token

    @api.model
    def _clear_access_token(self, company=None):
        company = self._get_company(company)
        company.write({
            "hka_auth_token": False,
            "hka_auth_token_expiry": False,
        })

    @api.model
    def _authenticate(self, company=None):
        """
        Authenticate with HKA API to obtain JWT token

        HKA authentication pattern (from API docs):
        POST /api/Autenticacion
        Header: Authorization: {usuario} (NOT Bearer)
        Body: {"usuario": "{usuario}", "clave": "{clave}"}

        Returns: JWT token as string
        """
        config = self._get_config(company=company)
        self._check_config(config)
        auth_url = f"{config['api_url'].rstrip('/')}/api/Autenticacion"

        # During authentication, Authorization header is just the usuario (no "Bearer")
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Authorization": config["usuario"],
        }

        data = {
            "usuario": config["usuario"],
            "clave": config["clave"],
        }

        _logger.info("Authenticating with HKA API for company %s", config["company_name"])

        try:
            response = requests.post(
                auth_url,
                headers=headers,
                json=data,
                timeout=config["timeout"],
                verify=config["verify_ssl"],
            )
            response.raise_for_status()

            # HKA returns JWT token - try multiple extraction methods
            auth_token = None
            try:
                result = response.json()
                if isinstance(result, str):
                    auth_token = result
                elif isinstance(result, dict):
                    # Try different possible token field names
                    auth_token = (
                        result.get("token")
                        or result.get("access_token")
                        or result.get("authToken")
                        or result.get("jwt")
                        or (
                            result.get("data", {}).get("token")
                            if isinstance(result.get("data"), dict)
                            else None
                        )
                    )
            except ValueError:
                # Response is not JSON, might be plain text token
                auth_token = response.text.strip()

            if not auth_token or not isinstance(auth_token, str):
                _logger.error("HKA authentication returned no JWT token")
                raise UserError(
                    _("Authentication successful but no valid JWT token received")
                )

            _logger.info("HKA authentication successful, JWT token received")
            return auth_token

        except requests.exceptions.HTTPError as exc:
            error_msg = _("HKA Authentication failed (HTTP %s)") % (
                response.status_code if "response" in locals() else "?"
            )
            _logger.error(error_msg)
            raise UserError(error_msg) from exc
        except Exception as exc:
            error_msg = _("HKA Authentication error: %s") % str(exc)
            _logger.exception(error_msg)
            raise UserError(error_msg) from exc

    @api.model
    def _http_request(self, method, url, headers, data, config):
        timeout = config["timeout"]
        verify = config["verify_ssl"]
        if method == "GET":
            return requests.get(
                url, headers=headers, params=data, timeout=timeout, verify=verify
            )
        if method == "POST":
            return requests.post(
                url, headers=headers, json=data, timeout=timeout, verify=verify
            )
        if method == "PUT":
            return requests.put(
                url, headers=headers, json=data, timeout=timeout, verify=verify
            )
        if method == "DELETE":
            return requests.delete(url, headers=headers, timeout=timeout, verify=verify)
        raise ValueError("Unsupported HTTP method: %s" % method)

    @api.model
    def _make_request(
        self, endpoint, method="POST", data=None, company=None, _retried=False
    ):
        """
        Make HTTP request to HKA API

        For API requests (after authentication), use Bearer token format

        Returns:
            tuple: (http_status_code, response_data)
        """
        config = self._get_config(company=company)
        self._check_config(config)
        token = self._get_access_token(company=company)

        url = f"{config['api_url'].rstrip('/')}/{endpoint.lstrip('/')}"

        # For API requests, use "Bearer {token}" format (different from authentication)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }

        _logger.info("HKA API Request: %s %s", method, url)

        try:
            response = self._http_request(method, url, headers, data, config)
        except requests.exceptions.ConnectTimeout as exc:
            # The connection was never opened: HKA did not get the request.
            error_msg = _("HKA API request error: %s") % str(exc)
            _logger.error(error_msg)
            raise UserError(error_msg) from exc
        except requests.exceptions.RequestException as exc:
            error_msg = _("HKA API request error: %s") % str(exc)
            _logger.exception(error_msg)
            raise HkaReplyLostError(error_msg) from exc
        except Exception as exc:
            error_msg = _("HKA API request error: %s") % str(exc)
            _logger.exception(error_msg)
            raise UserError(error_msg) from exc

        status_code = response.status_code
        _logger.info("HKA API Response: HTTP %s", status_code)
        if status_code == 401 and not _retried:
            _logger.info("HKA token rejected (401); refreshing and retrying")
            self._clear_access_token(company)
            return self._make_request(
                endpoint,
                method=method,
                data=data,
                company=company,
                _retried=True,
            )
        if status_code >= 400:
            error_msg = _("HKA API request failed (HTTP %s)") % status_code
            body = (response.text or "").strip()[:1000] if response.content else ""
            if body:
                error_msg = "%s: %s" % (error_msg, body)
            _logger.error(error_msg)
            if status_code >= 500:
                # A server error can come after HKA processed the request.
                raise HkaReplyLostError(error_msg)
            raise UserError(error_msg)
        if not response.content:
            return status_code, {}
        try:
            return status_code, response.json()
        except ValueError as exc:
            error_msg = _("HKA API request error: %s") % str(exc)
            _logger.error(error_msg)
            raise HkaReplyLostError(error_msg) from exc

    @api.model
    @api.private
    def validate_ruc(self, ruc, tipo_ruc="02", company=None):
        """
        Validate RUC with DGI via HKA API

        API: POST /api/ConsultaRucDv
        Doc: https://felwiki.thefactoryhka.com.pa/consultarucdv_english

        Args:
            ruc: RUC number (e.g., "E-8-182965")
            tipo_ruc: Type of taxpayer ("01"=Person, "02"=Business)

        Returns:
            dict with validation result
        """
        self._check_hka_user_access()
        data = {
            "tipoRuc": str(tipo_ruc),
            "ruc": str(ruc),
        }

        start_time = time.time()
        response = None
        http_status_code = None
        status = "error"
        error_message = None
        result = {"valid": False, "ruc": ruc}

        try:
            _logger.info("Validating RUC %s with HKA API", ruc)
            http_status_code, response = self._make_request(
                "api/ConsultaRucDv",
                method="POST",
                data=data,
                company=company or self.env.company,
            )

            codigo = str(response.get("codigo") or "")
            is_valid = codigo == "200"
            info_ruc = response.get("infoRuc", {})
            status = "success"

            result = {
                "valid": is_valid,
                "tipo_ruc": info_ruc.get("tipoRuc", ""),
                "razonSocial": info_ruc.get("razonSocial", ""),
                "ruc": info_ruc.get("ruc", ""),
                "dv": info_ruc.get("dv", ""),
                "status": info_ruc.get("afiliadoFE", ""),
                "message": response.get("mensaje", ""),
                "codigo": codigo,
            }

        except Exception as exc:
            _logger.error("RUC validation failed: %s", str(exc))
            error_message = str(exc)
            result = {
                "valid": False,
                "message": str(exc),
                "ruc": ruc,
            }

        finally:
            # Log API call (automatically uses new cursor to survive transaction rollback)
            duration = (time.time() - start_time) * 1000  # Convert to ms
            self.env["hka.api.log"].log_api_call(
                api_method="consulta_ruc_dv",
                request_data=data,
                response_data=response or result,
                status=status,
                error_message=error_message,
                http_status_code=http_status_code,
                duration_ms=duration,
            )

        return result

    def _parse_enviar_response(self, response, move=None):
        """Turn an HKA Enviar JSON body into the structured result Process now stores.

        Code 102 (duplicate) is always a failure. HKA may still return a CUFE
        for the already-accepted number; do not store it or mark the invoice sent.
        """
        response = response or {}
        codigo = str(response.get("codigo") or "")
        mensaje = response.get("mensaje") or ""
        resultado = response.get("resultado") or ""
        cufe = response.get("cufe") or False
        payload = {
            "dgi_cufe": cufe,
            "dgi_qr": response.get("qr") or False,
            "dgi_fecha_recepcion": response.get("fechaRecepcionDGI") or False,
            "dgi_protocolo_autorizacion": response.get("nroProtocoloAutorizacion")
            or False,
            "codigo": codigo,
            "mensaje": mensaje,
        }
        if codigo == "200":
            if not cufe:
                return {
                    "success": False,
                    "status": "Error: 200",
                    "error_message": _(
                        "Code: 200, Message: %(mensaje)s. HKA accepted the "
                        "request but did not return a CUFE."
                    )
                    % {"mensaje": mensaje},
                    **payload,
                }
            return {
                "success": True,
                "status": (resultado or "procesado").strip().lower(),
                "error_message": False,
                **payload,
            }
        if codigo == "102":
            return {
                "success": False,
                "status": "Error: 102",
                "error_message": _(
                    "Code: 102, Message: %(mensaje)s"
                ) % {
                    "mensaje": mensaje or _("The document is duplicated"),
                },
                **payload,
                "dgi_cufe": False,
                "dgi_qr": False,
                "dgi_fecha_recepcion": False,
                "dgi_protocolo_autorizacion": False,
            }
        return {
            "success": False,
            "status": resultado or ("Error: %s" % codigo if codigo else "Exception"),
            "error_message": "Code: %s, Message: %s" % (codigo, mensaje),
            **payload,
        }

    @api.model
    @api.private
    def enviar(self, document_data, move_id=None):
        """
        Send electronic document to DGI via HKA API

        API: POST /api/Enviar
        Doc: https://felwiki.thefactoryhka.com.pa/enviar_english

        Args:
            document_data: dict with documento structure
            move_id: ID of related account.move (invoice)

        Returns:
            dict with structured result:
            {
                "success": bool,
                "status": str,  # DGI status/resultado or error indicator
                "error_message": str or False,
                "dgi_cufe": str or False,
                "dgi_qr": str or False,
                "dgi_fecha_recepcion": str or False,
                "dgi_protocolo_autorizacion": str or False,
                "codigo": str,  # DGI response code
                "mensaje": str,  # DGI response message
            }
        """
        start_time = time.time()
        response = None
        http_status_code = None
        status = "error"
        error_message = None
        result = {
            "success": False,
            "status": "Exception",
            "error_message": False,
            "dgi_cufe": False,
            "dgi_qr": False,
            "dgi_fecha_recepcion": False,
            "dgi_protocolo_autorizacion": False,
            "codigo": "",
            "mensaje": "",
        }

        self._check_hka_user_access()
        Log = self.env["hka.api.log"]
        company = self._company_from_move(move_id)
        document_key = Log._document_key_from_payload(document_data)
        log_note = None
        try:
            _logger.info("Sending electronic document to HKA API")
            http_status_code, response = self._make_request(
                "api/Enviar",
                method="POST",
                data=document_data,
                company=company,
            )

            parsed = self._parse_enviar_response(response)
            if parsed.get("codigo") == "102":
                recovered = self._recover_enviar_from_receipt(
                    document_data, company, move_id=move_id
                )
                if recovered:
                    log_note = _(
                        "HKA 102 (duplicate): CUFE recovered from HKA API log #%s."
                    ) % recovered["recovered_from_log_id"]
                else:
                    recovered = self._recover_enviar_from_duplicate(
                        response, document_data, company, move_id=move_id
                    )
                    if recovered:
                        log_note = _(
                            "HKA 102 (duplicate): HKA already holds this document "
                            "from the unanswered attempt in HKA API log #%s. "
                            "CUFE taken from the duplicate reply."
                        ) % recovered["recovered_from_log_id"]
                if recovered:
                    parsed = recovered
            status = "success" if parsed["success"] else "error"
            error_message = parsed["error_message"] or None
            result = parsed

        except Exception as exc:
            _logger.exception("Failed to send electronic document")
            error_message = str(exc)
            if isinstance(exc, HkaReplyLostError):
                # Outcome unknown: HKA may hold the document. A later 102 for
                # the same document is then recovered from its reply.
                status = "pending"
            result = {
                "success": False,
                "status": "Exception",
                "error_message": error_message,
                "dgi_cufe": False,
                "dgi_qr": False,
                "dgi_fecha_recepcion": False,
                "dgi_protocolo_autorizacion": False,
                "codigo": "",
                "mensaje": str(exc),
            }

        finally:
            # Committed on an independent cursor before the caller continues:
            # if the sending transaction is rolled back afterwards, this row is
            # the receipt that lets a retry recover the CUFE (HKA 102).
            duration = (time.time() - start_time) * 1000  # Convert to ms
            Log.log_api_call(
                api_method="enviar",
                request_data=document_data,
                response_data=response,
                status=status,
                error_message=error_message or log_note,
                http_status_code=http_status_code,
                duration_ms=duration,
                move_id=move_id,
                document_key=document_key,
                dgi_cufe=result.get("dgi_cufe") if result.get("success") else False,
            )

        return result

    @api.model
    def _enviar_payload_total(self, document_data):
        documento = (document_data or {}).get("documento") or {}
        totales = documento.get("totalesSubTotales") or {}
        return str(totales.get("totalFactura") or "").strip()

    @api.model
    def _recover_enviar_from_receipt(self, document_data, company, move_id=None):
        """HKA 102 (duplicate): reuse the CUFE of an Enviar HKA already accepted.

        This happens when the transaction that received code 200 was rolled
        back after the call (the detached log row is the only trace left).
        Only recovers when the receipt is for the same document key and the
        identical document, and no other invoice already holds that CUFE.
        Returns a result dict like ``_parse_enviar_response`` or None.
        """
        Log = self.env["hka.api.log"]
        document_key = Log._document_key_from_payload(document_data)
        receipt = Log._find_enviar_receipt(company, document_key)
        if not receipt:
            return None
        sent_request, sent_response = receipt._enviar_receipt_payloads()
        # The CUFE belongs to the document HKA accepted, not to an invoice
        # that was edited afterwards, even with the same total.
        current_request = json.loads(
            json.dumps(Log._redact_payload(document_data), ensure_ascii=False)
        )
        if sent_request != current_request:
            _logger.warning(
                "HKA 102 for %s but receipt log #%s is for a different document; not recovering",
                document_key,
                receipt.id,
            )
            return None
        cufe = sent_response.get("cufe") or receipt.dgi_cufe
        if not cufe:
            return None
        if self._cufe_held_by_other_move(cufe, company, move_id):
            _logger.warning(
                "HKA 102 for %s: CUFE from receipt log #%s belongs to another invoice",
                document_key,
                receipt.id,
            )
            return None
        _logger.info(
            "HKA 102 for %s: recovering CUFE from receipt log #%s",
            document_key,
            receipt.id,
        )
        return {
            "success": True,
            "status": (sent_response.get("resultado") or "procesado").strip().lower(),
            "error_message": False,
            "dgi_cufe": cufe,
            "dgi_qr": sent_response.get("qr") or False,
            "dgi_fecha_recepcion": sent_response.get("fechaRecepcionDGI") or False,
            "dgi_protocolo_autorizacion": sent_response.get("nroProtocoloAutorizacion")
            or False,
            "codigo": "102",
            "mensaje": sent_response.get("mensaje") or "",
            "recovered_from_log_id": receipt.id,
        }

    @api.model
    def _cufe_held_by_other_move(self, cufe, company, move_id=None):
        domain = [("company_id", "=", company.id), ("dgi_cufe", "=", cufe)]
        if move_id:
            domain.append(("id", "!=", move_id))
        return bool(self.env["account.move"].sudo().search_count(domain))

    @api.model
    def _cufe_matches_document(self, cufe, document_data):
        """A CUFE embeds the emission date (YYYYMMDD) followed by the 10-digit
        document number. Check that this one was issued for this payload."""
        documento = (document_data or {}).get("documento") or {}
        datos = documento.get("datosTransaccion") or {}
        number = str(datos.get("numeroDocumentoFiscal") or "").strip()
        emitted = str(datos.get("fechaEmision") or "")[:10].replace("-", "")
        if len(cufe or "") != 66 or len(number) != 10 or len(emitted) != 8:
            return False
        return (emitted + number) in cufe

    @api.model
    def _recover_enviar_from_duplicate(
        self, response, document_data, company, move_id=None
    ):
        """HKA 102 (duplicate) after an Enviar whose reply never arrived.

        A timeout or a dropped connection leaves no receipt, yet HKA may have
        authorised the document. The 102 reply carries the CUFE of the document
        HKA holds. It is adopted only when all of this is true:

        * an earlier Enviar for the same document key is logged as unanswered
          (status ``pending``) and sent exactly this document,
        * the CUFE was issued for this document number and emission date,
        * no other invoice holds that CUFE.

        Without an unanswered attempt the duplicate may be someone else's
        document with the same number, so it stays an error.
        Returns a result dict like ``_parse_enviar_response`` or None.
        """
        response = response or {}
        cufe = str(response.get("cufe") or "").strip()
        Log = self.env["hka.api.log"]
        document_key = Log._document_key_from_payload(document_data)
        if not cufe or not document_key:
            return None
        attempt = Log._find_enviar_unanswered(company, document_key)
        if not attempt:
            return None
        sent_request, _sent_response = attempt._enviar_receipt_payloads()
        # The whole document must be the one that went unanswered: an invoice
        # edited since then is not what HKA holds, even with the same total.
        current_request = json.loads(
            json.dumps(Log._redact_payload(document_data), ensure_ascii=False)
        )
        if sent_request != current_request:
            _logger.warning(
                "HKA 102 for %s but unanswered log #%s sent a different document; not recovering",
                document_key,
                attempt.id,
            )
            return None
        if not self._cufe_matches_document(cufe, document_data):
            _logger.warning(
                "HKA 102 for %s: CUFE in the reply is not for this document; not recovering",
                document_key,
            )
            return None
        if self._cufe_held_by_other_move(cufe, company, move_id):
            _logger.warning(
                "HKA 102 for %s: CUFE in the reply belongs to another invoice",
                document_key,
            )
            return None
        _logger.info(
            "HKA 102 for %s: adopting CUFE after unanswered attempt log #%s",
            document_key,
            attempt.id,
        )
        return {
            "success": True,
            "status": "procesado",
            "error_message": False,
            "dgi_cufe": cufe,
            "dgi_qr": response.get("qr") or False,
            "dgi_fecha_recepcion": response.get("fechaRecepcionDGI") or False,
            "dgi_protocolo_autorizacion": response.get("nroProtocoloAutorizacion")
            or False,
            "codigo": "102",
            "mensaje": response.get("mensaje") or "",
            "recovered_from_log_id": attempt.id,
        }

    @api.model
    @api.private
    def anular(self, anulacion_data, move_id=None):
        """
        Cancel electronic invoice in DGI via HKA API

        API: POST /api/Anular
        Doc: https://felwiki.thefactoryhka.com.pa/anular_english

        Args:
            anulacion_data: dict with cancellation structure:
                {
                    "motivoAnulacion": "string",
                    "datosDocumento": {
                        "codigoSucursalEmisor": "string",
                        "numeroDocumentoFiscal": "string",
                        "puntoFacturacionFiscal": "string",
                        "serialDispositivo": "string",
                        "tipoDocumento": "string",
                        "tipoEmision": "string"
                    }
                }
            move_id: ID of related account.move (invoice)

        Returns:
            dict with result:
            {
                "success": bool,
                "status": str,
                "error_message": str or False,
                "codigo": str,
                "mensaje": str,
            }
        """
        start_time = time.time()
        response = None
        http_status_code = None
        status = "error"
        error_message = None

        result = {
            "success": False,
            "status": "Exception",
            "error_message": False,
            "codigo": "",
            "mensaje": "",
        }

        self._check_hka_user_access()
        try:
            _logger.info("Canceling electronic document via HKA API")
            http_status_code, response = self._make_request(
                "api/Anulacion",
                method="POST",
                data=anulacion_data,
                company=self._company_from_move(move_id),
            )

            # Parse response
            codigo = str(response.get("codigo") or "")
            resultado = response.get("resultado", "")
            mensaje = response.get("mensaje", "")

            # Check if API returned success code
            if codigo == "200":
                status = "success"
                result = {
                    "success": True,
                    "status": resultado or "Anulado",
                    "error_message": False,
                    "codigo": codigo,
                    "mensaje": mensaje,
                }
            else:
                # API returned error code
                status = "error"
                error_message = f"Code: {codigo}, Message: {mensaje}"
                result = {
                    "success": False,
                    "status": resultado or f"Error: {codigo}",
                    "error_message": error_message,
                    "codigo": codigo,
                    "mensaje": mensaje,
                }

        except Exception as exc:
            _logger.exception("Failed to cancel electronic document")
            error_message = str(exc)
            if isinstance(exc, HkaReplyLostError):
                # Outcome unknown: DGI may have canceled the document. The
                # cancel wizard then lets a manager confirm it from the portal.
                status = "pending"
            result = {
                "success": False,
                "status": "Exception",
                "error_message": error_message,
                "codigo": "",
                "mensaje": str(exc),
            }

        finally:
            # Logged on an independent cursor so the row survives the wizard's
            # UserError rollback when HKA rejects the anulación.
            duration = (time.time() - start_time) * 1000  # Convert to ms
            self.env["hka.api.log"].log_api_call(
                api_method="anular",
                request_data=anulacion_data,
                response_data=response,
                status=status,
                error_message=error_message,
                http_status_code=http_status_code,
                duration_ms=duration,
                move_id=move_id,
            )

        return result

    @api.model
    @api.private
    def _descargar_file_name(self, numero_documento, tipo_archivo):
        """HKA tipoArchivo is PDF/XML; Odoo adds the mimetype suffix, so keep one lowercase ext."""
        ext = (tipo_archivo or "pdf").strip().lstrip(".").lower()
        if ext not in ("pdf", "xml"):
            ext = "pdf"
        return "%s.%s" % (numero_documento, ext)

    @api.model
    @api.private
    def descargar(self, cufe, numero_documento, tipo_archivo="pdf", move_id=None):
        """
        Download electronic invoice from DGI via HKA API

        API: POST /api/Descarga
        Doc: https://felwiki.thefactoryhka.com.pa/descarga_english

        Args:
            cufe: CUFE code from the invoice
            numero_documento: Document number
            tipo_archivo: File type ("PDF" or "XML")
            move_id: ID of related account.move (invoice)

        Returns:
            dict with result:
            {
                "success": bool,
                "file_content": bytes or False,  # Base64 decoded content
                "file_name": str,
                "error_message": str or False,
            }
        """
        start_time = time.time()
        response = None
        http_status_code = None
        status = "error"
        error_message = None

        data = {
            "cufe": cufe,
            "tipoArchivo": tipo_archivo.upper(),
        }

        file_name = self._descargar_file_name(numero_documento, tipo_archivo)
        result = {
            "success": False,
            "file_content": False,
            "file_name": file_name,
            "error_message": False,
        }

        self._check_hka_user_access()
        try:
            _logger.info("Downloading e-invoice from HKA API: %s", numero_documento)
            http_status_code, response = self._make_request(
                "api/Descarga",
                method="POST",
                data=data,
                company=self._company_from_move(move_id),
            )

            # Check if download was successful
            codigo = response.get("Codigo", "")
            resultado = response.get("Resultado", False)
            if resultado == "Procesado":
                status = "success"
                # Get the file content (usually base64 encoded)
                file_content = response.get("Archivo", "")
                if file_content:
                    import base64

                    result = {
                        "success": True,
                        "file_content": base64.b64decode(file_content),
                        "file_name": file_name,
                        "error_message": False,
                    }
                else:
                    status = "error"
                    error_message = "No file content in response"
                    result["error_message"] = error_message
            else:
                # API returned error code
                status = "error"
                mensaje = response.get("Mensaje", "Unknown error")
                error_message = f"Code: {codigo}, Message: {mensaje}"
                result["error_message"] = error_message

        except Exception as exc:
            _logger.exception("Failed to download electronic document")
            error_message = str(exc)
            result["error_message"] = error_message

        finally:
            # Log API call (automatically uses new cursor to survive transaction rollback)
            duration = (time.time() - start_time) * 1000  # Convert to ms
            logged_response = response
            if isinstance(response, dict) and response.get("Archivo"):
                logged_response = dict(response)
                logged_response["Archivo"] = "***"
            self.env["hka.api.log"].log_api_call(
                api_method="descarga",
                request_data=data,
                response_data=logged_response,
                status=status,
                error_message=error_message,
                http_status_code=http_status_code,
                duration_ms=duration,
                move_id=move_id,
            )

        return result
