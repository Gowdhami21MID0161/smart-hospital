"""Tiny dependency-free PDF writer for itemised invoices."""
from __future__ import annotations


def _esc(t: str) -> str:
    return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def invoice_pdf(inv: dict) -> bytes:
    lines = [
        "CityCare Multi-Specialty Hospital (fictional) - Itemised Invoice",
        f"Invoice: {inv['id']}    Patient: {inv['patient_id']}    Type: {inv['type'].upper()}",
        f"Date: {inv.get('created_at', '')[:19]}",
        "",
        f"{'Code':<12}{'Description':<40}{'Qty':>6}{'Unit':>10}{'Amount':>12}",
    ]
    for it in inv["items"]:
        lines.append(f"{(it.get('code') or '-'):<12}{it['description'][:38]:<40}{it['quantity']:>6g}"
                     f"{it['unit_price']:>10.2f}{it['amount']:>12.2f}")
    lines += ["", f"{'Total (INR)':<68}{inv['total']:>12.2f}", "", "Synthetic data - training exercise only."]
    text = ["BT", "/F1 9 Tf", "40 800 Td", "12 TL"]
    for ln in lines:
        text.append(f"({_esc(ln)}) Tj T*")
    text.append("ET")
    stream = "\n".join(text).encode("latin-1", "replace")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)
