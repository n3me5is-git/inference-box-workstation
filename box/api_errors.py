import json
import re

from fastapi import HTTPException


CONTEXT_CODE = "context_length_exceeded"
CONTEXT_CODES = {CONTEXT_CODE, "exceed_context_size_error", "context_length_error"}
STRATA_OVERFLOW = re.compile(r"^request exceeds the context window:", re.I)
DETAILS = {
    "prompt_tokens": ("prompt_tokens", "n_prompt_tokens", "prompt"),
    "context_length": ("context_length", "n_ctx", "context", "max_context"),
}
ERROR_BODY_BYTES = 16384


class ContextLengthError(HTTPException):
    def __init__(self, *, prompt_tokens=None, context_length=None):
        super().__init__(400, "The request exceeds the model's context window. Shorten the input or use a larger context.")
        self.details = {key: value for key, value in {
            "prompt_tokens": prompt_tokens, "context_length": context_length,
        }.items() if type(value) is int and 0 < value <= 10_000_000}


def error_data(exc, *, responses=False):
    result = {"message": str(exc.detail), "code": str(exc.status_code)}
    if not responses:
        result["type"] = "server_error" if exc.status_code >= 500 else "invalid_request_error"
    if isinstance(exc, ContextLengthError):
        result.update(code=CONTEXT_CODE, **exc.details)
    return result


async def context_error(response):
    if response.status_code not in (400, 413):
        return None
    raw = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=ERROR_BODY_BYTES):
        raw.extend(chunk)
        if len(raw) >= ERROR_BODY_BYTES:
            return None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error", body)
    if not isinstance(error, dict):
        return None
    message = error.get("message", "")
    code = error.get("code")
    kind = error.get("type")
    is_context_error = any(isinstance(value, str) and value in CONTEXT_CODES for value in (code, kind))
    if not is_context_error and not (isinstance(message, str) and STRATA_OVERFLOW.match(message)):
        return None
    details = {}
    for field, names in DETAILS.items():
        value = next((error[name] for name in names if type(error.get(name)) is int), None)
        if value is not None:
            details[field] = value
    if isinstance(message, str):
        prompt = re.search(r"\bprompt \((\d{1,8}) tokens\)", message)
        context = re.search(r"\bcontext \((\d{1,8})\)|\b(\d{1,8})-token context", message)
        if prompt:
            details.setdefault("prompt_tokens", int(prompt[1]))
        if context:
            details.setdefault("context_length", int(context[1] or context[2]))
    return ContextLengthError(**details)
