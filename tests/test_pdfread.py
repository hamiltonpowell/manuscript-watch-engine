"""PDF catalogues: reading, and splitting into items. The PDFs here are made up."""
import io

import pytest

pytest.importorskip("pypdfium2")
from engine import pdfread   # noqa: E402

HEAD = "Example Rare Books Catalogue 12"


def pdf(pages: list[list[str]], password: str | None = None) -> bytes:
    """A tiny PDF writer: one text line per entry (no extra library needed)."""
    objs, kids = [], []
    font = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    objs += ["<< /Type /Catalog /Pages 2 0 R >>", None, font]
    for lines in pages:
        esc = [ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for ln in lines]
        body = "BT /F1 10 Tf 50 780 Td 14 TL " + " ".join(f"({e}) Tj T*" for e in esc) + " ET"
        objs.append(f"<< /Length {len(body.encode('cp1252'))} >>\nstream\n{body}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {len(objs)} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offs = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, 1):
        offs.append(out.tell())
        out.write(f"{i} 0 obj\n{o}\nendobj\n".encode("cp1252"))
    x = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for o in offs:
        out.write(f"{o:010d} 00000 n \n".encode())
    out.write(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF".encode())
    return out.getvalue()


NUMBERED = [
    [HEAD, "1. ARROW, Kenneth (b. 1921). Typed letter signed.", "One page.", "\xa3200", "An economist.",
     "2. NEWTON, John (1725-1807). Autograph letter signed to William Cow-", "per, Olney,",
     "1780. 3 pages, in his own hand.", "\xa34,500", "1"],
    [HEAD, "Newton writes about the Olney Hymns.", "3. SPURGEON, C. H. Autograph sermon notes for", "Psalm 23.",
     "\xa31,850", "4. A Victorian menu, printed.", "\xa325", "2"],
    [HEAD, "5. RYLE, J. C. Autograph postcard signed, Liverpool,", "1889, to a curate.", "\xa395", "3"]]


def test_numbered_catalogue_splits_at_its_own_numbers():
    items = pdfread.split_items(pdfread.read_pages(pdf(NUMBERED)))
    got = [(i.number, i.page) for i in items if i.number]
    assert got == [("1", 1), ("2", 1), ("3", 2), ("4", 2), ("5", 3)]
    newton = next(i for i in items if i.number == "2")
    assert "Cowper" in newton.text and "Olney Hymns" in newton.text      # over the page, hyphen joined
    assert "Spurgeon" not in newton.text.title() and HEAD not in newton.text
    assert newton.price and "4,500" in newton.price


def test_single_item_sheet_is_one_item():
    pages = [["JOHN NEWTON", "Autograph letter signed to a friend, London, 1790."],
             ["Newton (1725-1807) was rector of St Mary Woolnoth.", "1790 was the year his wife died."],
             ["Price: $6,500", "Condition: good."]]
    items = pdfread.split_items(pdfread.read_pages(pdf(pages)))
    assert len(items) == 1 and "Autograph letter" in items[0].text and "6,500" in items[0].price


def test_surname_headings_without_numbers():
    pages = [["BONAR, Horatius. Autograph hymn manuscript, 1865, two pages in ink.", "$1,200",
              "Bonar wrote more than six hundred hymns in his lifetime.",
              "CHALMERS, Thomas. Autograph letter signed, Edinburgh, 1843.", "$900", "On the Disruption of the Church."]
             for _ in range(1)] + [["MOODY, Dwight L. Autograph letter signed, Northfield 1889.", "$750", "To a friend."]]
    items = pdfread.split_items(pdfread.read_pages(pdf(pages)))
    assert [i.text.split(",")[0] for i in items] == ["BONAR", "CHALMERS", "MOODY"]
    assert "Disruption" in items[1].text and items[2].page == 2


def test_years_at_line_starts_do_not_split():
    pages = [["1. OWEN, John. Autograph sermon, written at Coggeshall,", "1647. Two leaves, folio.", "\xa39,000",
              "2. BAXTER, Richard. Autograph letter, Kidderminster,", "1650. One page.", "\xa38,000",
              "3. WATTS, Isaac. Autograph note.", "\xa3700"]]
    items = pdfread.split_items(pdfread.read_pages(pdf(pages)))
    assert [i.number for i in items] == ["1", "2", "3"]


def test_scan_has_no_text_and_can_be_pictured():
    data = pdf([[], ["Some words on this page which are long enough to count as text."]])
    pages = pdfread.read_pages(data)
    assert len(pages[0].strip()) < pdfread.MIN_PAGE_TEXT < len(pages[1])
    pytest.importorskip("PIL")
    pic = pdfread.render_pages(data, [0])[0]
    assert pic[:2] == b"\xff\xd8"


def test_bad_files_say_why():
    with pytest.raises(pdfread.Unreadable, match="not a real PDF"):
        pdfread.read_pages(b"<html>sign in</html>")
    with pytest.raises(pdfread.Unreadable, match="damaged"):
        pdfread.read_pages(b"%PDF-1.4\n garbage")


def test_long_text_is_kept_whole():
    items = pdfread.split_items(["Letter about the revival. " * 1000])
    assert len(items) > 1 and sum(len(i.text) for i in items) >= 25000
