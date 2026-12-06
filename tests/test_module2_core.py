from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import ingest
from answering import ModelReply, ModelUnavailable, Ollama, answer_question
from catalog import Catalog


ROOT = Path(__file__).resolve().parents[1]


def digital_pdf(*pages: tuple[str, ...], password: str | None = None) -> bytes:
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for lines in pages:
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        commands = ["BT /F1 10 Tf 10 820 Td", *(f"({line}) Tj 0 -12 Td" for line in lines), "ET"]
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode("ascii"))
        page.replace_contents(stream)
    if password is not None:
        writer.encrypt(password)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_extracts_original_diagnostics_with_one_based_page_anchor():
    pdf = digital_pdf(
        ("Intro only",),
        ("[Supply Mains UnderV] UU SS FF", "Mains voltage too low.", "Probable Cause", "Voltage fell"),
        ("Diagnostics and Troubleshooting", "below the limit.", "Remedy Ignore this line."),
    )
    (entry,) = ingest.extract_manual(pdf, 2, 3)
    assert entry == {
        "code": "USF", "excerpt": "Supply Mains UnderV", "page": 2, "pdf_page": 2, "keywords": [],
        "summary": "Mains voltage too low.\nProbable Cause: Voltage fell below the limit.",
    }


def test_extraction_limits_and_unreadable_source(monkeypatch):
    pdf = digital_pdf(("An unsupported unstructured page",))
    with pytest.raises(ingest.PdfExtractionError, match="最多解析 40 页"):
        ingest.extract_manual(pdf, 1, 41)
    with pytest.raises(ingest.PdfExtractionError, match="超过 PDF 总页数"):
        ingest.extract_manual(pdf, 1, 2)
    with pytest.raises(ingest.PdfExtractionError, match="未识别到"):
        ingest.extract_manual(pdf, 1, 1)
    with pytest.raises(ingest.PdfExtractionError, match="加密 PDF"):
        ingest.extract_manual(digital_pdf(("Encrypted",), password="test"), 1, 1)
    with pytest.raises(ingest.PdfExtractionError, match="无法读取 PDF"):
        ingest.extract_manual(b"not a PDF", 1, 1)
    monkeypatch.setattr(ingest, "MAX_PDF_BYTES", len(pdf) - 1)
    with pytest.raises(ingest.PdfTooLarge):
        ingest.extract_manual(pdf, 1, 1)


@pytest.mark.parametrize(("filename", "first", "last", "count", "obf_page"), [
    ("ATV320_NVE41295_06.pdf", 404, 420, 60, 412),
    ("ATV340_NVE61643_11.pdf", 585, 624, 115, 609),
])
def test_official_schneider_pdfs(filename, first, last, count, obf_page):
    manual = ROOT / ".runtime" / "vendor-test-pdfs" / filename
    if not manual.is_file():
        pytest.skip("the optional PDF fixture is missing from .runtime/vendor-test-pdfs")
    entries = ingest.extract_manual(manual.read_bytes(), first, last)
    assert len(entries) == count
    obf = next(entry for entry in entries if entry["code"] == "OBF")
    assert obf["pdf_page"] == obf_page
    assert "Probable Cause:" in obf["summary"]


class StubModel:
    model = "stub-local"

    def __init__(self, *citations, answer="这是手册里的欠压报警。"):
        self.citations = citations
        self.answer = answer

    def ask(self, question, matches):
        assert matches[0].code == "USF"
        if not self.citations:
            raise ModelUnavailable
        return ModelReply.model_validate({
            "answerable": True, "answer": self.answer, "citations": list(self.citations),
        })


@pytest.fixture
def catalog():
    return Catalog.load(ROOT / "data" / "manuals.json")


def test_exact_answer_respects_model_and_keeps_same_code_sources_separate(catalog):
    stub = StubModel()
    atv320 = answer_question(catalog, "atv320-v06", "ＯＢＦ 是什么意思？", stub)
    atv12 = answer_question(catalog, "atv12-2018", "OBF 是什么意思？", stub)
    assert atv320.status == atv12.status == "exact"
    assert [result.sources[0].source.page for result in (atv320, atv12)] == [412, 110]
    assert "DC Bus Overvoltage" in atv320.quotes[0]
    assert answer_question(catalog, "atv320-v06", "ATV12 OBF 是什么意思？", stub).status == "clarify"
    assert answer_question(catalog, "atv320-v06", "SPIF 是什么意思？", stub).status == "insufficient"


def test_model_citations_resolve_against_server_quotes_and_fall_back(catalog):
    question = "供电电压偏低是什么问题？"
    reply = answer_question(catalog, "atv320-v06", question, StubModel({"id": 1, "span": 2}))
    assert reply.status == "answered"
    assert reply.quotes == ["设备检测到供电电压不足。"]
    assert reply.sources[0].source.page == 420
    for stub in (
        StubModel({"id": 2, "span": 1}),
        StubModel({"id": 1, "span": 10}),
        StubModel({"id": 1, "span": 1}, answer="请查看第 999 页。"),
    ):
        reply = answer_question(catalog, "atv320-v06", question, stub)
        assert reply.status == "insufficient"
        assert reply.quotes == []

    reply = answer_question(catalog, "atv320-v06", question, StubModel())
    assert reply.status == "model_unavailable"
    assert reply.sources[0].code == "USF"
    assert answer_question(catalog, "atv320-v06", "给我一份咖啡菜单").status == "insufficient"


def test_ollama_only_uses_configured_literal_loopback_http():
    assert Ollama("local:9b", "http://localhost:11434/").url == "http://127.0.0.1:11434"
    assert Ollama("local:9b", "http://[::1]:11434").url == "http://[::1]:11434"
    for url in (
        "http://example.com:11434", "http://127.0.0.1@example.com", "http://example.com@127.0.0.1",
        "https://127.0.0.1", "http://127.0.0.1/proxy", "http://127.0.0.1?endpoint=cloud",
    ):
        with pytest.raises(ValueError):
            Ollama("local:9b", url)
    with pytest.raises(ValueError):
        Ollama("remote:9b-cloud")
