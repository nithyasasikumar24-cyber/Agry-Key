"""Security regression tests for invoice PDF markup handling."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services import invoice_generator
from app.services.invoice_generator import InvoiceGenerator


@pytest.mark.parametrize(
    "value",
    [
        "Müller & Sons <East Farm>",
        '<b>Injected</b><br/><img src="file:///should-not-be-read" width="1" height="1"/>',
    ],
)
def test_invoice_renders_dynamic_text_without_parsing_markup(monkeypatch, value):
    order = SimpleNamespace(
        id=1,
        buyer_id=2,
        farmer_id=3,
        product_name=value,
        quantity=1,
        unit=value,
        price_per_unit=10,
        total_amount=10,
        delivery_address=value,
        status=SimpleNamespace(value="PENDING"),
        created_at=datetime.now(timezone.utc),
        confirmed_at=None,
    )
    buyer = SimpleNamespace(full_name=value, phone_number=value)
    farmer = SimpleNamespace(full_name=value, phone_number=value)

    paragraphs = []
    original_paragraph = invoice_generator.Paragraph

    def capture_paragraph(text, style):
        paragraph = original_paragraph(text, style)
        paragraphs.append((text, paragraph))
        return paragraph

    monkeypatch.setattr(invoice_generator, "Paragraph", capture_paragraph)

    pdf = InvoiceGenerator.generate_order_invoice_pdf(
        order=order,
        buyer=buyer,
        farmer=farmer,
        merkle_seal=value,
    )

    assert pdf.startswith(b"%PDF")
    markup = "\n".join(text for text, _ in paragraphs)
    rendered_text = "\n".join(paragraph.getPlainText() for _, paragraph in paragraphs)
    assert rendered_text.count(value) == 8
    if "<img " in value:
        assert "&lt;img " in markup
        assert value not in markup
