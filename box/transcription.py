from contextlib import asynccontextmanager
from tempfile import SpooledTemporaryFile

from fastapi import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from .native import temporary_input_directory


class UploadTooLarge(MultiPartException):
    pass


class StagedAudioParser(MultiPartParser):
    def __init__(self, headers, stream, directory):
        super().__init__(headers, stream, max_files=1, max_fields=50, max_part_size=65536)
        self.directory = directory

    def on_headers_finished(self):
        super().on_headers_finished()
        upload = self._current_part.file
        if upload is not None:
            # Starlette creates an empty spool before any bytes of the part arrive.
            previous = upload.file
            spool = SpooledTemporaryFile(max_size=self.spool_max_size, dir=self.directory)
            self._files_to_close_on_error[-1] = spool
            upload.file = spool
            previous.close()


@asynccontextmanager
async def upload_form(request, limit, root, *, label="Transcription"):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(400, "Attach an audio file as multipart form data")
    length = request.headers.get("content-length", "")
    if length.isdecimal() and int(length) > limit:
        raise HTTPException(413, f"{label} upload exceeds the configured limit")

    async def chunks():
        received = 0
        async for part in request.stream():
            received += len(part)
            if received > limit:
                # The multipart parser also closes its partially written uploads on this error.
                raise UploadTooLarge(f"{label} upload exceeds the configured limit")
            yield part

    with temporary_input_directory(root) as directory:
        parser = StagedAudioParser(request.headers, chunks(), directory)
        try:
            form = await parser.parse()
        except UploadTooLarge as error:
            raise HTTPException(413, error.message) from error
        except MultiPartException as error:
            raise HTTPException(400, error.message) from error
        try:
            yield form
        finally:
            await form.close()
