"""REST transliteration endpoints.

Both endpoints delegate to ``app.services.transliteration_service`` (shared with
the WebSocket endpoints): validation, size limits, cache, bounded concurrency,
timeouts, metrics and sanitized errors are identical on every interface.
The PDF endpoint (added upstream) extracts text per page and transliterates each
line through the same service.
"""

import io
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse

from app.core.telemetry import telemetry
from app.schemas.request import BatchTransliterationRequest, TransliterationRequest
from app.schemas.response import TransliterationResponse
from app.services import transliteration_service as service

router = APIRouter()

ERROR_RESPONSES = {
    413: {"description": "Text longer than NEXUS_MAX_INPUT_CHARS"},
    422: {"description": "Invalid input (type, empty, malformed Unicode)"},
    503: {"description": "At capacity or shutting down (see Retry-After)"},
    504: {"description": "Processing timed out"},
}


def error_response(error: service.ServiceError, request_id: str) -> JSONResponse:
    headers = {"X-Request-ID": request_id}
    if error.retry_after:
        headers["Retry-After"] = str(error.retry_after)
    return JSONResponse(status_code=error.status, content=error.payload(request_id), headers=headers)


def _emit(data: dict, session_id=None) -> None:
    telemetry.emit_transliteration_metric(
        input_text=data.get("input_text", ""), detected_lang=data.get("detected_language"),
        confidence=data.get("confidence", 0.0), confidence_tier=data.get("confidence_tier"),
        latency_ms=data.get("latency_ms", 0.0), cache_hit=bool(data.get("cache_hit")), session_id=session_id,
    )


@router.post(
    "/transliterate",
    response_model=TransliterationResponse,
    summary="Transliterate text to Kannada",
    status_code=status.HTTP_200_OK,
    responses=ERROR_RESPONSES,
)
async def transliterate_endpoint(payload: TransliterationRequest, request: Request):
    """Main transliteration endpoint (cached; Kannada text is preserved, Latin words transliterated)."""
    request_id = getattr(request.state, "request_id", service.new_request_id())
    try:
        data = await service.transliterate(payload.text, payload.source_language, "rest", request_id)
    except service.ServiceError as error:
        return error_response(error, request_id)
    _emit(data, payload.session_id)
    return data


@router.post(
    "/transliterate/batch",
    response_model=List[TransliterationResponse],
    summary="Batch transliteration",
    status_code=status.HTTP_200_OK,
    responses=ERROR_RESPONSES,
)
async def batch_transliterate_endpoint(payload: BatchTransliterationRequest, request: Request):
    """Processes up to NEXUS_MAX_BATCH_ITEMS texts in order (each validated and cached like a single request)."""
    request_id = getattr(request.state, "request_id", service.new_request_id())
    results = []
    for index, text in enumerate(payload.texts):
        try:
            data = await service.transliterate(text, payload.source_language, "rest_batch", f"{request_id}.{index}")
        except service.ServiceError as error:
            error.message = f"Item {index}: {error.message}"
            return error_response(error, request_id)
        _emit(data)
        results.append(data)
    return results


def _extract_pdf_pages(pdf_bytes: bytes) -> List[str]:
    """Extracts text per page from PDF bytes using pypdf, falling back to PyMuPDF."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        return [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception:
        try:
            import pymupdf
            doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
            return [page.get_text("text").strip() for page in doc]
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Could not parse PDF file: {str(exc)}"
            )


@router.post(
    "/transliterate/pdf",
    summary="Extract and transliterate text from a PDF document",
    status_code=status.HTTP_200_OK,
)
async def pdf_transliterate_endpoint(
    request: Request,
    file: UploadFile = File(...),
    source_language: Optional[str] = Form(None),
) -> Dict[str, Any]:
    """Extracts text page-by-page from an uploaded PDF and transliterates it to Kannada."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf") and file.content_type != "application/pdf":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only PDF files (.pdf) are supported."
        )

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded PDF file is empty."
        )

    if len(pdf_bytes) > 20 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="PDF file exceeds the 20 MB size limit."
        )

    request_id = getattr(request.state, "request_id", service.new_request_id())
    start_t = time.perf_counter()
    raw_pages = _extract_pdf_pages(pdf_bytes)

    page_results: List[Dict[str, Any]] = []
    confidences: List[float] = []

    for idx, page_text in enumerate(raw_pages, start=1):
        if not page_text:
            page_results.append({
                "page": idx,
                "input_text": "",
                "transliterated_text": "",
                "confidence": 0.0,
                "latency_ms": 0.0,
            })
            continue

        lines = [line.strip() for line in page_text.splitlines() if line.strip()]
        line_outputs: List[str] = []
        line_confs: List[float] = []
        page_latency = 0.0

        for line_no, line in enumerate(lines):
            try:
                res = await service.transliterate(line, source_language, "rest_pdf", f"{request_id}.p{idx}.{line_no}")
            except service.ServiceError as error:
                error.message = f"Page {idx}, line {line_no + 1}: {error.message}"
                return error_response(error, request_id)
            line_outputs.append(res["primary_output"])
            line_confs.append(res["confidence"])
            page_latency += res["latency_ms"]

        page_conf = round(sum(line_confs) / len(line_confs), 2) if line_confs else 0.0
        confidences.append(page_conf)
        page_results.append({
            "page": idx,
            "input_text": page_text,
            "transliterated_text": "\n".join(line_outputs),
            "confidence": page_conf,
            "latency_ms": round(page_latency, 2),
        })

    total_latency_ms = round((time.perf_counter() - start_t) * 1000, 2)
    avg_conf = round(sum(confidences) / len(confidences), 2) if confidences else 0.0

    return {
        "filename": filename,
        "total_pages": len(raw_pages),
        "pages_with_text": sum(1 for p in page_results if p["input_text"]),
        "full_input_text": "\n\n".join(p["input_text"] for p in page_results if p["input_text"]),
        "full_transliterated_text": "\n\n".join(p["transliterated_text"] for p in page_results if p["transliterated_text"]),
        "average_confidence": avg_conf,
        "total_latency_ms": total_latency_ms,
        "pages": page_results,
    }
