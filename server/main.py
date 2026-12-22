"""ClipGrab API. Vercel runs this as one function and serves public/ from its CDN."""

import re
import shutil
from typing import Annotated, Literal

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AfterValidator, BaseModel, Field, model_validator
from starlette.background import BackgroundTask

from .clipper import ClipError, fetch, filename, probe
from .export import PRESETS, export

app = FastAPI(
    title="ClipGrab API", docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json"
)


def _link(value: str) -> str:
    value = value.strip()
    if "://" not in value:
        value = f"https://{value}"
    if not re.match(r"https?://[a-z0-9.-]+([/:?#]\S*)?$", value, re.I):
        raise ValueError("Paste a full link, like https://x.com/user/status/123")
    return value


Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Link(BaseModel):
    url: Annotated[str, AfterValidator(_link)]


class Clip(Link):
    start: Seconds | None = None
    end: Seconds | None = None
    preset: Literal["mp4", "gif", "mp3", "small", "vertical"] = "mp4"
    height: int | None = Field(None, gt=0, description="Max height, e.g. 720")

    @model_validator(mode="after")
    def _start_before_end(self):
        if self.end is not None and self.end <= (self.start or 0):
            raise ValueError("End time must be after the start time.")
        return self


@app.exception_handler(ClipError)
async def _clip_error(_, error: ClipError):
    return JSONResponse({"error": error.message}, error.status)


@app.exception_handler(RequestValidationError)
async def _invalid_request(_, error: RequestValidationError):
    message = error.errors()[0]["msg"].removeprefix("Value error, ")
    return JSONResponse({"error": message}, 422)


@app.get("/api/health")
def health():
    return {"ok": True}


@app.post("/api/info")
def info(link: Link):
    """Look a link up: platform, title, uploader, thumbnail, duration, preview and qualities."""
    return probe(link.url)


@app.post("/api/download")
def download(clip: Clip):
    """Download the clip, convert it with the chosen preset, send it, then delete its folder."""
    video, info = fetch(clip.url, clip.start, clip.end, clip.height)
    try:
        file = export(video, clip.preset)
    except BaseException:
        shutil.rmtree(video.parent, ignore_errors=True)
        raise
    extension, media_type, _ = PRESETS[clip.preset]
    cleanup = BackgroundTask(shutil.rmtree, video.parent, ignore_errors=True)
    return FileResponse(
        file, media_type=media_type, filename=filename(info, extension), background=cleanup
    )
