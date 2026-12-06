# Panama Electronic Invoicing (l10n_pa_edi)

Simple, all-in-one module for Panama electronic invoicing with The Factory HKA API.

## Features

- **RUC Validation**: Validate customer RUC with DGI Panama using the ConsultaRucDv endpoint
- **Electronic Invoice Sending**: Send invoices to DGI using the Enviar endpoint
- **Customer Management**: Extend partners with DGI-specific fields
- **Branch Configuration**: Configure branch codes (Código Sucursal Emisor) per journal
- **Integration with l10n_pa_location**: Uses Panama's official location codes

## Installation

1. Install dependencies:
   - `l10n_pa` (Panama localization)
   - `l10n_pa_location` (Panama locations)
   - `l10n_pa_dgi_code_mapping` (DGI catalogs)

2. Install this module: `l10n_pa_edi`

HKA credentials are stored per company under **Settings > Panama Electronic Invoicing**.

## Configuration

Go to **Settings > General Settings > Panama Electronic Invoicing** and configure:

- **HKA API URL**: API endpoint, no default (demo: https://demointegracion.thefactoryhka.com.pa)
- **HKA Usuario**: Your HKA API username/token
- **HKA Clave**: Your HKA API password
- **API Timeout**: Request timeout in seconds (default: 30)
- **Verify SSL**: Enable/disable SSL verification
- **Merge DGI Lines**: Default for new invoices; group e-factura lines that share the same DGI product/service code into one line sent as quantity 1 with the net total as unit price. Override on each invoice's Electronic Invoice (DGI) tab.
- **Merge Strategy**: Which lines are merged when line merging is on, as a company default that each invoice can override on its Electronic Invoice (DGI) tab: *Same product DGI code, same tax and same unit* (default), *Same product DGI code and same tax, any unit*, *Everything with the same tax, any product or unit*, or *No merge, except invoices with negative lines* (every line is sent on its own; HKA accepts no negative line, so an invoice that has one is still sent as one line per tax). For government receivers the last one still keeps DGI codes apart, because each line needs its CPBS code.
- **Tax rounding when merging**: HKA requires the ITBMS of every line to be its net amount times the rate, while Odoo rounds the tax per invoice line. When a merged line would be a cent away from the invoice, that group is split (or, if no split fits, sent line by line) so the e-factura always adds up to the invoice. The preview tab says when this happened. Each of the split lines can be renamed on its own. An invoice that has a negative line together with a line carrying both ISC and ITBMS cannot be sent; use a line discount or a credit note instead.
- **Generic Unit for Merged Lines**: DGI unit sent on lines merged with an "any unit" strategy (default `und`). The DGI catalog has no "global" unit, so pick a catalog unit.
- **Sale Type (`tipoVenta`)**: Required on customer invoices (giro, asset, real estate, or service). Not sent on credit notes.

- **Send Invoices to DGI**: *Automatically when the invoice is confirmed* (default) or *Manually with the Send to DGI button*. The mode is recorded on each invoice when it is confirmed, so changing the setting only affects invoices confirmed afterwards.

Posted DGI invoices use Odoo's `account.edi` format **Panama DGI (HKA)**. In automatic mode sending is queued on post and processed by **Process now** or the electronic invoicing cron (the cron is triggered right after the post). In manual mode the invoice waits, untouched by the cron, until a user clicks **Send to DGI** on it. The invoice list filter **Not Sent to DGI** shows every confirmed DGI invoice or credit note that has not been accepted yet.

Upgrading from 18.0.1.0.0 attaches that format to existing DGI journals and backfills EDI documents. Invoices that already have a CUFE become `sent` (or `cancelled` if anulado). Posted invoices that were never sent are queued with a blocking error so the cron does not call Enviar; use **Retry** to send them.

## Usage

### 1. Configure Journal

Go to **Accounting > Configuration > Journals** and set:
- **Código Sucursal Emisor**: Branch code (0000 = main, 0001+ = branches)
- **Punto de Facturación Fiscal** and a 10-digit no-gap sequence without prefix or suffix

The **DGI Panama** tab is only shown on sales journals. Invoices of other journals show no DGI tab.

### 2. Validate Customer RUC

1. Open a partner (customer)
2. Go to **DGI Panama** tab
3. Enter **Tipo RUC** and **RUC Number**
4. Click **Validate RUC**
5. System will validate with DGI and populate:
   - DV (Dígito Verificador)
   - Razón Social
   - Taxpayer Status

### 3. Preview the DGI Lines

The **DGI Lines** tab of a customer invoice or credit note shows the lines exactly as DGI will receive them (description, quantity, net, ITBMS, ISC, total), including lines merged by DGI code. It is available on drafts and until the document is accepted by DGI; save the invoice to refresh it after a change.

**Rename merged lines.** A merged line is sent with the names of its invoice lines joined together. To send a text of your own instead, tick **Rename Merged Lines** in the **DGI Lines** tab (company default under Settings) and save. The tab then lists the DGI lines; type the text on a merged line (2 to 500 characters), or clear it to go back to the line names. Lines that are not merged take their text from the invoice line. The text stays with its merge group when invoice lines are added or removed, and is locked once DGI accepts the invoice. Switching the option off sends the line names again and keeps the typed texts.

### 4. Send Invoice to DGI

1. Create and post an invoice
2. Go to **Electronic Invoice (DGI)** tab
3. Review/configure electronic invoice settings
4. Automatic mode: click **Process now** on the electronic invoicing banner, or wait for the EDI cron. Manual mode: click **Send to DGI** in the invoice header
5. System will send the invoice and display:
   - CUFE (Unique Electronic Invoice Code)
   - QR Code
   - Authorization Protocol
   - DGI Reception Date

### 5. Cancel an Invoice in DGI

Use **Request Cancel** on a sent invoice and give the reason (20 to 500 characters). Only accounting managers can cancel in DGI, and DGI accepts a cancellation only within 182 hours of the invoice date. Before anything is sent to HKA, Odoo checks that it can cancel the invoice itself (lock dates, secured journals); if not, it stops and tells you what to fix, because a DGI cancellation cannot be undone. If HKA accepted the cancellation but Odoo did not finish (for example the server was restarted), run **Request Cancel** again: Odoo completes the cancellation from the HKA log without calling HKA a second time. If HKA did not answer the cancellation at all (timeout, dropped connection), the attempt is logged as **Pending** and nobody knows whether DGI canceled the document. The next **Request Cancel** then shows a warning: check the document in the HKA portal, and if it is canceled there, tick **DGI already shows this invoice as canceled** so Odoo finishes without calling HKA again; otherwise leave it empty and the request is sent again.

### Lost replies

If HKA does not answer an Enviar (timeout, dropped connection, server error), the attempt is logged with status **Pending** in the HKA API logs. HKA may have authorised the document anyway. On the next attempt HKA then answers "duplicate" (code 102) and Odoo takes the CUFE from that reply, provided the earlier unanswered attempt sent exactly the same document and the CUFE carries this invoice's number and date. A duplicate without such an unanswered attempt stays an error, since the number may belong to another system's document. The same applies when HKA accepted the document but Odoo lost the transaction afterwards: the CUFE is taken from the logged reply, as long as the invoice is still the identical document.

While HKA holds, or may hold, a document for which Odoo has no CUFE yet (an accepted or unanswered send in the log), the invoice cannot be reset to draft or cancelled. Send it again first; an error answer from HKA lifts the block.

## API Documentation

- HKA API Docs: https://felwiki.thefactoryhka.com.pa/
- ConsultaRucDv: https://felwiki.thefactoryhka.com.pa/consultarucdv_english
- Enviar: https://felwiki.thefactoryhka.com.pa/enviar_english

## Technical Details

### Models

- `l10n_pa_edi.hka_api`: HKA API client (abstract model)
- `l10n.pa.edi.payload`: HKA Enviar payload builder (abstract model)
- `res.partner`: Extended with DGI fields and RUC validation
- `account.journal`: Extended with branch code
- `account.move`: Fiscal identity (CUFE/QR/status) and combination fields
- `account.edi.document`: Send/cancel queue for format `pa_dgi_hka`

### Key Methods

- `hka_api.validate_ruc(ruc, tipo_ruc)`: Validate RUC with DGI
- `hka_api.enviar(document_data)`: Send document to DGI
- `l10n.pa.edi.payload.prepare(move)`: Build the Enviar JSON
- `res.partner.action_validate_ruc()`: Validate partner's RUC
- `account.edi.format` `pa_dgi_hka`: post/cancel HKA documents via the standard EDI cron
- `account.move.action_send_to_dgi()`: Process the queued HKA EDI document now
- `account.move._prepare_dgi_document_data()`: Wrapper around `payload.prepare`

## Support

For issues and questions, refer to the HKA API documentation or contact The Factory HKA support.

## License

LGPL-3

