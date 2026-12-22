"""Credit note PDF. A credit note settles a post-invoice discount: it references the
original invoice and reduces what the client owes. It does not reverse GST, so no tax
lines appear here — the original invoice's tax stands."""
import io
import os

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from invoicing import COMPANY, _LOGO_PATH, _addr_block, _esc, _parse_ts, amount_in_words
from order_engine import REGION_HEAD_ROLES, _client_region_role, _require_order_in_region, _sb


def build_credit_note_pdf(cn_id: int, role: str | None = None) -> tuple[io.BytesIO, str]:
    sb = _sb()
    res = (sb.schema("sales").from_("credit_notes")
           .select("id, cn_no, order_id, client_id, cn_type, scheme_month, base_amount, discount_pct, amount, reason, status, created_at")
           .eq("id", cn_id).limit(1).execute())
    if not res.data:
        raise ValueError("Credit note not found")
    cn = res.data[0]
    scheme = cn.get("cn_type") == "scheme"
    invoices = []
    if scheme:
        order = {}
        client = (sb.schema("sales").from_("clients").select("business_name, gstin, city, addresses(locality, city, is_default)")
                  .eq("id", cn["client_id"]).limit(1).execute().data[0])
        if role in REGION_HEAD_ROLES and _client_region_role(client) != role:
            raise ValueError("Credit note not found")
        links = (sb.schema("sales").from_("credit_note_orders").select("order_id, billing_amount")
                 .eq("cn_id", cn_id).order("order_id").execute().data or [])
        if links:
            ords = {o["id"]: o for o in sb.schema("sales").from_("orders").select("id, order_no, created_at")
                    .in_("id", [l["order_id"] for l in links]).execute().data}
            invoices = [(ords.get(l["order_id"], {}), float(l["billing_amount"])) for l in links]
        addr_rows = (sb.schema("sales").from_("addresses").select("*").eq("client_id", cn["client_id"])
                     .order("is_default", desc=True).limit(1).execute().data)
        billing = addr_rows[0] if addr_rows else None
    else:
        order = (sb.schema("sales").from_("orders")
                 .select("id, order_no, created_at, billing_address_id, shipping_address_id")
                 .eq("id", cn["order_id"]).limit(1).execute().data[0])
        _require_order_in_region(sb, order, role, "download this credit note")
        client = (sb.schema("sales").from_("clients").select("business_name, gstin")
                  .eq("id", cn["client_id"]).limit(1).execute().data[0])
        billing = None
        if order.get("billing_address_id"):
            rows = sb.schema("sales").from_("addresses").select("*").eq("id", order["billing_address_id"]).limit(1).execute().data
            billing = rows[0] if rows else None

    amount = float(cn["amount"])
    pct = cn.get("discount_pct")
    pct_txt = f" ({float(pct):g}% of {float(cn['base_amount']):,.2f})" if pct is not None else ""
    cn_date = _parse_ts(cn["created_at"]).strftime("%d-%b-%y")
    inv_date = _parse_ts(order["created_at"]).strftime("%d-%b-%y") if order.get("created_at") else ""
    month_txt = _parse_ts(str(cn["scheme_month"]) + "T00:00:00+05:30").strftime("%B %Y") if scheme and cn.get("scheme_month") else ""

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=10 * mm, bottomMargin=10 * mm,
                            leftMargin=10 * mm, rightMargin=10 * mm)
    st = {
        "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=13, alignment=TA_CENTER),
        "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8, leading=10),
        "cell": ParagraphStyle("cell", fontName="Helvetica", fontSize=9, leading=12),
        "cellB": ParagraphStyle("cellB", fontName="Helvetica-Bold", fontSize=9, leading=12, alignment=TA_RIGHT),
    }
    title = "Credit Note" + ("  (CANCELLED)" if cn["status"] == "cancelled" else "")
    story = [Paragraph(title, st["title"]), Spacer(1, 4)]
    logo = Image(_LOGO_PATH, width=24 * mm, height=24 * mm * 456 / 539) if os.path.exists(_LOGO_PATH) else ""
    story.append(Table([[logo, Paragraph(
        f"<b>{COMPANY['name']}</b><br/>{COMPANY['address']}, Mob : {COMPANY['mobile']}<br/>GSTIN : {COMPANY['gstin']}",
        st["small"])]], colWidths=[26 * mm, 164 * mm],
        style=TableStyle([("BOX", (0, 0), (-1, -1), 0.75, colors.black), ("TOPPADDING", (0, 0), (-1, -1), 6),
                          ("BOTTOMPADDING", (0, 0), (-1, -1), 6), ("LEFTPADDING", (0, 0), (-1, -1), 8),
                          ("VALIGN", (0, 0), (-1, -1), "MIDDLE")])))
    party = Paragraph(
        f"<b>Party</b><br/><b>{_esc(client['business_name'])}</b><br/>{_addr_block(billing)}<br/>"
        f"GSTIN No : {_esc((billing or {}).get('gstin') or client.get('gstin') or '—')}", st["small"])
    against = (f"Against Invoices of<br/><b>{month_txt}</b>" if scheme
               else f"Against Invoice<br/><b>{_esc(order['order_no'])}</b> dated {inv_date}")
    meta = Paragraph(
        f"Credit Note No<br/><b>{_esc(cn['cn_no'])}</b><br/>Dated<br/><b>{cn_date}</b><br/>{against}", st["small"])
    story.append(Table([[party, meta]], colWidths=[120 * mm, 70 * mm],
                       style=TableStyle([("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                                         ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.grey),
                                         ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 5),
                                         ("LEFTPADDING", (0, 0), (-1, -1), 6)])))
    body = [[Paragraph("<b>Description</b>", st["cell"]), Paragraph("<b>Amount</b>", st["cellB"])],
            [Paragraph((f"Prompt-payment scheme discount for {month_txt}{pct_txt}" if scheme
                        else f"Discount allowed on Invoice {_esc(order['order_no'])}{pct_txt}")
                       + f"<br/><i>{_esc(cn['reason'])}</i>", st["cell"]), Paragraph(f"{amount:,.2f}", st["cellB"])],
            [Paragraph("<b>Total credit</b>", st["cell"]), Paragraph(f"<b>{amount:,.2f}</b>", st["cellB"])]]
    story.append(Table(body, colWidths=[150 * mm, 40 * mm],
                       style=TableStyle([("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                                         ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
                                         ("LINEABOVE", (0, -1), (-1, -1), 0.75, colors.black),
                                         ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                                         ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)])))
    if invoices:
        rows = [[Paragraph("<b>Invoice</b>", st["cell"]), Paragraph("<b>Date</b>", st["cell"]),
                 Paragraph("<b>Taxable value</b>", st["cellB"])]]
        for o, b in invoices:
            rows.append([Paragraph(_esc(o.get("order_no", "")), st["cell"]),
                         Paragraph(_parse_ts(o["created_at"]).strftime("%d-%b-%y") if o.get("created_at") else "", st["cell"]),
                         Paragraph(f"{b:,.2f}", st["cellB"])])
        story.append(Spacer(1, 6))
        story.append(Paragraph("Calculated on these invoices", st["small"]))
        story.append(Table(rows, colWidths=[90 * mm, 50 * mm, 50 * mm],
                           style=TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.grey), ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.grey),
                                             ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)])))
        story.append(Spacer(1, 6))
    story.append(Table([[Paragraph(f"Amount (in words)<br/><b>{amount_in_words(amount)}</b>", st["small"])]],
                       colWidths=[190 * mm],
                       style=TableStyle([("BOX", (0, 0), (-1, -1), 0.75, colors.black), ("TOPPADDING", (0, 0), (-1, -1), 5),
                                         ("LEFTPADDING", (0, 0), (-1, -1), 6)])))
    story.append(Spacer(1, 6))
    story.append(Paragraph(
        ("This credit note is a discount under the prompt-payment scheme. It is adjusted against future invoices; "
         "no cash is paid. It does not change the GST charged on the invoices listed."
         if scheme else
         "This credit note adjusts the amount payable against the invoice above. "
         "It does not change the GST charged on that invoice."), st["small"]))
    story.append(Spacer(1, 10))
    story.append(Paragraph(f"For {COMPANY['name']}<br/><br/><br/>Authorised Signature",
                           ParagraphStyle("sig", fontName="Helvetica", fontSize=9, alignment=TA_RIGHT)))
    doc.build(story)
    buf.seek(0)
    return buf, cn["cn_no"].replace("/", "-") + ".pdf"
