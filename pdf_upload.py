from fastapi import Request
from pydantic import ValidationError
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from errors import ApiError
from ingest import MAX_PDF_BYTES
from schemas import PdfImportInput


MAX_MULTIPART_BYTES = MAX_PDF_BYTES + 64 * 1024


class UploadTooLarge(MultiPartException):
    pass


def _size_error() -> ApiError:
    return ApiError(413, "pdf_too_large", "单份 PDF 不能超过 25 MiB。")


async def read_upload(request: Request) -> tuple[PdfImportInput, bytes]:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        raise ApiError(415, "invalid_content_type", "PDF 导入需要 multipart/form-data 表单。")
    length = request.headers.get("content-length", "").strip()
    if length.isdigit() and (len(length) > 12 or int(length) > MAX_MULTIPART_BYTES):
        raise _size_error()

    async def limited_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_MULTIPART_BYTES:
                raise UploadTooLarge("Multipart body is too large.")
            yield chunk

    parser = MultiPartParser(
        request.headers, limited_stream(), max_files=1, max_fields=7, max_part_size=8192,
    )
    try:
        form = await parser.parse()
    except UploadTooLarge as error:
        raise _size_error() from error
    except (MultiPartException, MultipartParseError, ValueError) as error:
        raise ApiError(422, "validation_error", "PDF 表单格式有误，请重新选择文件。") from error

    try:
        parts = form.multi_items()
        values = dict(parts)
        file = values.pop("file", None)
        if len(parts) != len(form) or not isinstance(file, UploadFile):
            raise ApiError(422, "validation_error", "请提供一份 PDF 文件和唯一的手册字段。")
        try:
            metadata = PdfImportInput.model_validate(values)
        except ValidationError as error:
            details = [
                {"field": ".".join(map(str, item["loc"])), "reason": item["msg"]}
                for item in error.errors(include_input=False, include_url=False)
            ]
            raise ApiError(422, "validation_error", "手册导入参数校验失败。", details) from error
        if file.size is not None and file.size > MAX_PDF_BYTES:
            raise _size_error()
        pdf = await file.read(MAX_PDF_BYTES + 1)
        if len(pdf) > MAX_PDF_BYTES:
            raise _size_error()
        return metadata, pdf
    finally:
        await form.close()
