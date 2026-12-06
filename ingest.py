"""Extract diagnostic records from Schneider ATV digital manuals."""

import re
from dataclasses import dataclass, field
from io import BytesIO

from pypdf import PdfReader
from pypdf.errors import PdfReadError


MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 40

_HEADING = re.compile(r"\[([^\[\]]{1,120})\]\s+([A-Za-z0-9][A-Za-z0-9 \t]{1,29})")
_ALARM_CODE = re.compile(r"[A-Z][A-Z0-9]{2,5}")
_CAUSE_HEADING = re.compile(r"^Probable\s+Cause\b\s*:?\s*", re.IGNORECASE)
_END_OF_CAUSE = re.compile(r"^(?:Remedy|Clearing\s+the\s+Error\s+Code)\b", re.IGNORECASE)
_PAGE_FOOTER = re.compile(r"(?:\d+NVE\d+\.\d+|NVE\d+\.\d+\d+)", re.IGNORECASE)
_SPLIT_WORDS = str.maketrans({"\xa0": " ", "\x02": " ", "\x00": " "})


class PdfTooLarge(ValueError):
    pass


class PdfExtractionError(ValueError):
    pass


def _clean(text: str) -> str:
    text = " ".join(text.translate(_SPLIT_WORDS).split())
    for broken, joined in (
        ("T ransfer", "Transfer"), ("T ransient", "Transient"), ("T orque", "Torque"),
        ("Error 1 1", "Error 11"), ("ef fect", "effect"), ("of f", "off"),
    ):
        text = text.replace(broken, joined)
    return re.sub(r"\s+([.,;:])", r"\1", text).strip(" \uf0b7•●▪")


def _fault_header(line: str) -> tuple[str, str] | None:
    heading = _HEADING.fullmatch(line)
    if heading is None:
        return None
    title, shown_code = heading.groups()
    code = "".join(shown_code.split()).upper()
    # In the v06 PDF the seven-segment display font paints each glyph twice.
    if 6 <= len(code) <= 12 and len(code) % 2 == 0 and all(
        left == right for left, right in zip(code[::2], code[1::2], strict=True)
    ):
        code = code[::2]
    title = _clean(title)
    # The PDF maps the displayed 5 in SCF5 to the same text glyph as S.
    # The fault table on p. 403 and rendered heading on p. 417 agree on SCF5.
    if (code, title.casefold()) == ("SCFS", "motor short circuit"):
        code = "SCF5"
    return (code, title) if title and _ALARM_CODE.fullmatch(code) else None


@dataclass
class _FaultBlock:
    code: str
    excerpt: str
    page: int
    description: list[str] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)
    saw_cause: bool = False
    cause_complete: bool = False

    def accept_line(self, line: str) -> None:
        if self.cause_complete:
            return
        if _END_OF_CAUSE.match(line):
            self.cause_complete = True
            return
        marker = _CAUSE_HEADING.match(line)
        if marker:
            self.saw_cause = True
            line = line[marker.end():]
        line = _clean(line)
        if line:
            target = self.causes if self.saw_cause else self.description
            target.append(line)

    def as_row(self) -> dict | None:
        if not (self.saw_cause and self.causes):
            return None
        description = " ".join(self.description).strip()
        cause = " ".join(self.causes).strip()
        summary = f"{description or self.excerpt}\nProbable Cause: {cause}"
        if len(summary) > 2000:
            raise PdfExtractionError(f"报警码 {self.code} 的原文超过 2000 字符，请核对 PDF 版式。")
        return {
            "code": self.code,
            "excerpt": self.excerpt,
            "summary": summary,
            "page": self.page,
            "pdf_page": self.page,
            "keywords": [],
        }


def extract_manual(pdf_bytes: bytes, first_page: int, last_page: int) -> list[dict]:
    """Extract headings, diagnostic descriptions and probable causes with PDF page anchors."""
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise PdfTooLarge("PDF 文件大小不能超过 25 MiB。")
    if first_page < 1 or last_page < first_page:
        raise PdfExtractionError("请填写有效的 PDF 起止页，页码从 1 开始。")
    if last_page - first_page + 1 > MAX_PDF_PAGES:
        raise PdfExtractionError(f"一次最多解析 {MAX_PDF_PAGES} 页 PDF。")
    if not pdf_bytes.startswith(b"%PDF-"):
        raise PdfExtractionError("无法读取 PDF，请选择带文本层的 PDF 文件。")
    try:
        reader = PdfReader(BytesIO(pdf_bytes))
        if reader.is_encrypted:
            raise PdfExtractionError("暂不支持加密 PDF。")
        page_count = len(reader.pages)
        if last_page > page_count:
            raise PdfExtractionError(f"结束页超过 PDF 总页数（{page_count} 页）。")
        blocks: list[_FaultBlock] = []
        block = None
        stop = False
        for page_number in range(first_page, last_page + 1):
            page_text = reader.pages[page_number - 1].extract_text() or ""
            page_text.encode("utf-8")
            for raw_line in page_text.splitlines():
                line = raw_line.strip()
                compact = "".join(line.casefold().split())
                if compact.startswith("errordetectioncodesdisplayedontheremotedisplay"):
                    # The remote display messages use another table with different codes.
                    stop = True
                    break
                if (
                    not line
                    or _PAGE_FOOTER.fullmatch(compact)
                    or compact.startswith("variablespeeddrivesforasynchronous")
                    or compact in {"motors", "diagnosticsandtroubleshooting", "motorsdiagnosticsandtroubleshooting"}
                ):
                    continue
                heading = _fault_header(line)
                if heading:
                    block = _FaultBlock(*heading, page_number)
                    blocks.append(block)
                elif block is not None:
                    block.accept_line(line)
            if stop:
                break
    except PdfExtractionError:
        raise
    except (PdfReadError, OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        raise PdfExtractionError("无法读取 PDF，请核对文件格式。") from error

    rows = []
    seen_codes = set()
    for block in blocks:
        row = block.as_row()
        if row is None:
            continue
        if block.code in seen_codes:
            raise PdfExtractionError(f"所选页出现重复的 {block.code} 报警码，请检查 PDF 页范围或手册版式。")
        seen_codes.add(block.code)
        rows.append(row)
    if not rows:
        raise PdfExtractionError("这些页未识别到数字版 Schneider ATV 故障章节中的报警表。请检查页范围或手册版式。")
    if len(rows) > 500:
        raise PdfExtractionError("一份手册最多登记 500 个报警条目，请缩小 PDF 页范围。")
    return rows
