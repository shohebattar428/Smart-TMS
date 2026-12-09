import io
from xml.sax.saxutils import escape as xml_escape
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def build_invoice_pdf(invoice):
    """Generate a clean professional PDF for an Invoice using ReportLab."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=18 * mm, leftMargin=18 * mm, topMargin=15 * mm, bottomMargin=15 * mm)
    styles = getSampleStyleSheet()
    elements = []

    org = invoice.organization
    cust = invoice.customer

    # Header
    elements.append(Paragraph(f"<b>{xml_escape(org.name)}</b>", styles['Title']))
    org_meta = xml_escape(org.address or '')
    if org.gst_number:
        org_meta += f" | GSTIN: {xml_escape(org.gst_number)}"
    org_meta += f" | Ph: {xml_escape(org.phone or '')}"
    elements.append(Paragraph(org_meta, styles['Normal']))
    elements.append(Spacer(1, 6 * mm))

    title_str = "TAX INVOICE" if invoice.is_gst else "TRANSPORT INVOICE"
    elements.append(Paragraph(f"<b>{title_str}</b>", styles['Heading2']))
    elements.append(Spacer(1, 3 * mm))

    meta_data = [
        ['Invoice No:', invoice.invoice_number, 'Invoice Date:', str(invoice.invoice_date)],
        ['LR Number:', invoice.lr_number, 'Due Date:', str(invoice.due_date or '-')],
        ['Booking ID:', invoice.booking.booking_id if invoice.booking else '-', 'E-Way Bill:', invoice.eway_bill_number or '-'],
        ['Status:', invoice.get_status_display(), 'Customer GSTIN:', cust.gst_number or '-'],
    ]
    meta_table = Table(meta_data, colWidths=[28 * mm, 58 * mm, 32 * mm, 56 * mm])
    meta_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTNAME', (2, 0), (2, -1), 'Helvetica-Bold'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(meta_table)
    elements.append(Spacer(1, 4 * mm))

    elements.append(Paragraph(f"<b>Bill To:</b> {xml_escape(cust.name)} ({xml_escape(cust.mobile)})", styles['Normal']))
    elements.append(Paragraph(xml_escape(cust.billing_address or cust.address or ''), styles['Normal']))
    if invoice.booking:
        elements.append(Paragraph(
            f"<b>Route:</b> {xml_escape(invoice.booking.pickup_address)} -&gt; {xml_escape(invoice.booking.delivery_address)} | "
            f"<b>Material:</b> {xml_escape(invoice.booking.material_description)} ({invoice.booking.weight} {xml_escape(invoice.booking.weight_unit)})",
            styles['Normal'],
        ))
    elements.append(Spacer(1, 6 * mm))

    # Charges Table
    rows = [
        ['Description', 'Amount (Rs.)'],
        ['Transportation Charges', f"{invoice.transport_charges:.2f}"],
        ['Loading Charges', f"{invoice.loading_charges:.2f}"],
        ['Unloading Charges', f"{invoice.unloading_charges:.2f}"],
        ['Additional Charges', f"{invoice.additional_charges:.2f}"],
        ['Discount', f"-{invoice.discount:.2f}"],
        ['Taxable Subtotal', f"{invoice.subtotal:.2f}"],
    ]
    if invoice.is_gst:
        if invoice.is_interstate:
            rows.append([f'IGST ({invoice.gst_rate}%)', f"{invoice.igst_amount:.2f}"])
        else:
            half_rate = invoice.gst_rate / 2
            rows.append([f'CGST ({half_rate:.2f}%)', f"{invoice.cgst_amount:.2f}"])
            rows.append([f'SGST ({half_rate:.2f}%)', f"{invoice.sgst_amount:.2f}"])
    rows.extend([
        ['Grand Total', f"{invoice.total_amount:.2f}"],
        ['Paid / Advance Received', f"{invoice.paid_amount:.2f}"],
        ['Pending Balance', f"{invoice.pending_amount:.2f}"],
    ])

    t = Table(rows, colWidths=[125 * mm, 49 * mm])
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0d3b66')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('FONTNAME', (0, -3), (-1, -1), 'Helvetica-Bold'),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f1f5f9')),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    elements.append(t)
    elements.append(Spacer(1, 6 * mm))

    if org.invoice_terms:
        elements.append(Paragraph("<b>Terms &amp; Conditions:</b>", styles['Normal']))
        elements.append(Paragraph(xml_escape(org.invoice_terms).replace('\n', '<br/>'), styles['Normal']))

    doc.build(elements)
    return buf.getvalue()


def build_payment_receipt_pdf(payment):
    """Generate a PDF payment receipt."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=20 * mm, leftMargin=20 * mm, topMargin=20 * mm, bottomMargin=20 * mm)
    styles = getSampleStyleSheet()
    elements = []

    org = payment.organization
    elements.append(Paragraph(f"<b>{xml_escape(org.name)}</b>", styles['Title']))
    elements.append(Paragraph(f"{xml_escape(org.address or '')} | Ph: {xml_escape(org.phone or '')}", styles['Normal']))
    elements.append(Spacer(1, 6 * mm))
    elements.append(Paragraph("<b>PAYMENT RECEIPT</b>", styles['Heading2']))
    elements.append(Spacer(1, 4 * mm))

    party_name = '-'
    if payment.customer:
        party_name = payment.customer.name
    elif payment.driver:
        party_name = payment.driver.full_name
    elif payment.vehicle:
        party_name = f"{payment.vehicle.owner_name or payment.vehicle.registration_number} ({payment.vehicle.registration_number})"

    rows = [
        ['Receipt Number', payment.receipt_number],
        ['Payment Date', str(payment.payment_date)],
        ['Party Type', payment.get_party_type_display()],
        ['Party Name', party_name],
        ['Category', payment.get_payment_category_display()],
        ['Payment Method', payment.get_payment_method_display()],
        ['Reference Number', payment.reference_number or '-'],
        ['Invoice Number', payment.invoice.invoice_number if payment.invoice else '-'],
        ['Booking ID', payment.booking.booking_id if payment.booking else '-'],
        ['Status', payment.get_status_display()],
        ['Amount (Rs.)', f"{payment.amount:.2f}"],
        ['Notes', payment.notes or '-'],
    ]
    t = Table(rows, colWidths=[55 * mm, 115 * mm])
    t.setStyle(TableStyle([
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('BACKGROUND', (0, 10), (-1, 10), colors.HexColor('#e2e8f0')),
        ('FONTNAME', (0, 10), (-1, 10), 'Helvetica-Bold'),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.append(t)
    doc.build(elements)
    return buf.getvalue()
