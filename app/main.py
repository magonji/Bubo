"""HTTP API and web interface server for Bubo."""

import hmac
import json
import logging
import re
import mimetypes
import time
from urllib.parse import quote
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from . import annotate, authors, bibtex, citation, db, figures, journals, metadata, ocr, pdf, people, storage, textsearch
from .config import settings

log = logging.getLogger("bubo")

STATIC = Path(__file__).parent / "static"

# PDF.js ships as ES modules and WebAssembly; make sure they get the right MIME types.
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("application/manifest+json", ".webmanifest")

if not settings.password:
    raise RuntimeError("Set the BUBO_PASSWORD environment variable before starting Bubo.")

app = FastAPI(title="Bubo", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="bubo_session",
    max_age=settings.session_days * 86400,
    same_site="lax",
    https_only=settings.secure_cookies,
)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def fresh_interface(request: Request, call_next):
    """The page and its scripts and styles are checked for changes on every visit (a quick
    "not modified" when unchanged), so a new version of Bubo shows up as soon as the server
    has it, instead of whenever the browser decides its copy is too old. The PDF viewer's
    large library files may be kept for a week."""
    response = await call_next(request)
    path = request.url.path
    if "cache-control" not in response.headers and (
            path == "/" or path.startswith("/paper/") or path.startswith("/static/")):
        response.headers["Cache-Control"] = ("public, max-age=604800" if path.startswith("/static/vendor/")
                                             else "no-cache")
    return response


db.init_db()
# Give readable names to PDFs from older layouts (or left half-way by a crash).
_startup_conn = db.connect()
storage.sync_all(_startup_conn)
# A contact email saved in Settings takes precedence over BUBO_CONTACT_EMAIL.
settings.contact_email = db.get_settings(_startup_conn).get("contact_email") or settings.env_contact_email
# Look for new publications by followed people every few hours (people.py).
people.start_radar()
# Look for the ORCID iDs of authors of new papers, and once of every paper (authors.py).
authors.start()
# Read the text of scanned PDFs already in the library, one at a time (ocr.py).
ocr.start_backlog()
# Trim and classify figures extracted by earlier versions (figures.py).
figures.start_analysing_saved()
_startup_conn.close()

Conn = Annotated[object, Depends(db.get_db)]


def require_auth(request: Request) -> None:
    if not request.session.get("auth"):
        raise HTTPException(401, "Not authenticated")


Auth = Depends(require_auth)


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #

class Author(BaseModel):
    given: str = ""
    family: str = ""


class ItemIn(BaseModel):
    item_type: str | None = None
    title: str | None = None
    authors: list[Author] | None = None
    year: int | None = None
    venue: str | None = None
    venue_short: str | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    publisher: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    url: str | None = None
    abstract: str | None = None
    notes: str | None = None
    citekey: str | None = None
    tags: list[str] | None = None
    collections: list[int] | None = None
    to_read: bool | None = None   # on the reading list
    favorite: bool | None = None  # one of your favourites


class ImportIn(BaseModel):
    identifier: str
    collection_id: int | None = None
    to_read: bool = False   # also put the paper on the reading list


class CollectionIn(BaseModel):
    name: str | None = None
    parent_id: int | None = None


class ItemIds(BaseModel):
    item_ids: list[int]


class ExportIn(BaseModel):
    ids: list[int] | None = None


class LoginIn(BaseModel):
    password: str


CitationStyle = Literal[tuple(citation.STYLES)]


EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class SettingsIn(BaseModel):
    citation_style: CitationStyle | None = None
    # Sent to Unpaywall, Crossref and PubMed; "" clears it (falls back to BUBO_CONTACT_EMAIL).
    contact_email: str | None = Field(None, max_length=254)
    # Whether new papers (uploaded or added by identifier) go on the reading list.
    new_items_to_read: bool | None = None
    # Whether a collection's view also lists the items in its subcollections.
    include_subcollections: bool | None = None
    # The page Bubo opens on: the home page, the library or the radar.
    start_view: Literal["home", "all", "radar"] | None = None


DEFAULT_SETTINGS = {"citation_style": citation.DEFAULT_STYLE, "include_subcollections": False,
                    "new_items_to_read": False, "contact_email": "", "start_view": "home"}


def _settings(conn) -> dict:
    # "contact_email_env" tells the interface that BUBO_CONTACT_EMAIL provides a default.
    return {**DEFAULT_SETTINGS, **db.get_settings(conn), "contact_email_env": settings.env_contact_email or ""}


Colour = Literal[tuple(annotate.COLOURS)]
Rect = Annotated[list[float], Field(min_length=4, max_length=4)]


class AnnotationIn(BaseModel):
    kind: Literal["highlight", "note"]
    color: Colour = "yellow"
    page: int = Field(ge=0)
    rects: list[Rect] = Field(min_length=1, max_length=1000)
    text: str | None = Field(None, max_length=20000)
    comment: str | None = Field(None, max_length=50000)


class AnnotationPatch(BaseModel):
    color: Colour | None = None
    comment: str | None = Field(None, max_length=50000)


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #

def _store_pdf(data: bytes) -> dict:
    return storage.save_new(data, pdf.sha256(data))


def _pdf_added(conn, item_id: int) -> None:
    """A paper has a new PDF: give it its name, then extract its figures in the background."""
    storage.sync_item(conn, item_id)
    figures.schedule(conn, item_id)
    ocr.schedule(item_id)                 # a scan: read its text in the background


def _pdf_path_or_404(conn, item_id: int):
    name, _ = db.get_item_file(conn, item_id)
    path = storage.abs_path(name) if name else None
    if not path or not path.exists():
        raise HTTPException(404, "This item has no PDF")
    return path


def _content_disposition(kind: str, filename: str) -> str:
    ascii_name = filename.encode("ascii", "replace").decode().replace("?", "_").replace('"', "")
    return f"{kind}; filename=\"{ascii_name}\"; filename*=utf-8''{quote(filename)}"


def _item_or_404(conn, item_id: int) -> dict:
    item = db.get_item(conn, item_id)
    if item is None:
        raise HTTPException(404, "Item not found")
    return item


def _collection_ids(conn, cid: int | None) -> list[int]:
    return [cid] if cid is not None and db.collection_exists(conn, cid) else []


# --------------------------------------------------------------------------- #
# Interface and session
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/paper/{item_id}", include_in_schema=False)
def paper_page(item_id: int):
    """A paper's own address: the same page, which then opens the paper (paper.js)."""
    return FileResponse(STATIC / "index.html")


# iOS asks for these at the root when a page is added to the home screen.
@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def apple_touch_icon():
    return FileResponse(STATIC / "icons" / "apple-touch-icon.png")


@app.post("/api/login")
def login(body: LoginIn, request: Request):
    if not hmac.compare_digest(body.password.encode(), settings.password.encode()):
        time.sleep(1)  # slows down brute-force attempts
        raise HTTPException(401, "Incorrect password")
    request.session["auth"] = True
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/me", dependencies=[Auth])
def me():
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #

@app.get("/api/items", dependencies=[Auth])
def list_items(conn: Conn, q: str | None = None, collection: int | None = None,
               tag: str | None = None, unfiled: bool = False, sort: str = "year",
               subcollections: bool = False, to_read: bool = False, venue: str | None = None,
               trash: bool = False, mine: bool = False, favorite: bool = False):
    if trash:
        purge_expired_trash(conn)
    return db.list_items(conn, q=q, collection_id=collection, tag=tag, unfiled=unfiled, sort=sort,
                         subcollections=subcollections, to_read=to_read, venue=venue, trash=trash,
                         mine=mine, favorite=favorite)


@app.get("/api/journals", dependencies=[Auth])
def list_journals(conn: Conn):
    """The journals in the library (the papers' venues), for the gallery."""
    return {"journals": journals.list_journals(conn)}


@app.get("/api/journals/profile", dependencies=[Auth])
def journal_profile(conn: Conn, name: str, refresh: bool = False):
    """Publisher, ISSN, h-index… from OpenAlex (looked up at most every 30 days)."""
    return journals.profile(conn, name, refresh=refresh)


@app.get("/api/library-counts", dependencies=[Auth])
def library_counts(conn: Conn):
    """Item counts for the fixed entries of the sidebar."""
    return db.library_counts(conn)


@app.get("/api/items/{item_id}", dependencies=[Auth])
def get_item(item_id: int, conn: Conn):
    return _item_or_404(conn, item_id)


@app.post("/api/items", dependencies=[Auth], status_code=201)
def create_item(body: ItemIn, conn: Conn):
    data = body.model_dump(exclude_none=True)
    tags, cols = data.pop("tags", None), data.pop("collections", None)
    data.pop("citekey", None)
    to_read, favorite = data.pop("to_read", False), data.pop("favorite", False)
    item_id = db.create_item(conn, data, tags=tags, collection_ids=cols)
    if to_read:
        db.set_to_read(conn, item_id, True)
    if favorite:
        db.set_favorite(conn, item_id, True)
    conn.commit()
    return db.get_item(conn, item_id)


@app.patch("/api/items/{item_id}", dependencies=[Auth])
def update_item(item_id: int, body: ItemIn, conn: Conn):
    _item_or_404(conn, item_id)
    changes = body.model_dump(exclude_unset=True)
    try:
        db.update_item(conn, item_id, changes)
    except ValueError as e:
        raise HTTPException(409, str(e))
    storage.sync_item(conn, item_id)
    return db.get_item(conn, item_id)


@app.delete("/api/items/{item_id}", dependencies=[Auth])
def delete_item(item_id: int, conn: Conn, permanent: bool = False):
    """Move a paper to the trash, or (permanent, from the trash) delete it and its files."""
    item = _item_or_404(conn, item_id)
    if permanent or item.get("deleted_at"):
        _purge(conn, item_id)
    else:
        db.trash_item(conn, item_id)
    return {"ok": True}


def _purge(conn, item_id: int) -> None:
    for name in db.delete_item(conn, item_id):
        storage.delete(name)
    figures.remove_files(item_id)
    ocr.remove(item_id)


def purge_expired_trash(conn) -> int:
    """Papers in the trash for more than 30 days are deleted for good."""
    ids = db.expired_trash(conn)
    for item_id in ids:
        _purge(conn, item_id)
    return len(ids)


@app.post("/api/items/{item_id}/restore", dependencies=[Auth])
def restore_item(item_id: int, conn: Conn):
    _item_or_404(conn, item_id)
    db.restore_item(conn, item_id)
    return db.get_item(conn, item_id)


@app.post("/api/trash/empty", dependencies=[Auth])
def empty_trash(conn: Conn):
    ids = [r[0] for r in conn.execute("SELECT id FROM items WHERE deleted_at IS NOT NULL")]
    for item_id in ids:
        _purge(conn, item_id)
    return {"deleted": len(ids)}


@app.post("/api/items/upload", dependencies=[Auth])
def upload(conn: Conn, files: list[UploadFile] = File(...),
           collection_id: int | None = Form(None), to_read: bool = Form(False),
           item_type: str | None = Form(None)):
    """Add PDFs as new items. `item_type`, when given, is the kind of document the person
    said they are (a book, a thesis...) and wins over the one found in the metadata."""
    if item_type is not None and item_type not in db.ITEM_TYPES:
        raise HTTPException(422, f"Unknown item type: {item_type}")
    results = _upload(conn, files, collection_id, item_type)
    if to_read:  # new papers, and ones already in the library, go on the reading list
        _put_on_reading_list(conn, [r["id"] for r in results if r.get("id")])
    return {"results": results}


def _put_on_reading_list(conn, item_ids: list[int]) -> None:
    for item_id in item_ids:
        db.set_to_read(conn, item_id, True)
    conn.commit()


def _upload(conn, files: list[UploadFile], collection_id: int | None,
            item_type: str | None = None) -> list[dict]:
    results = []
    for f in files:
        data = f.file.read()
        name = f.filename or "document.pdf"
        if not pdf.is_pdf(data):
            results.append({"filename": name, "status": "error", "message": "Not a PDF"})
            continue
        file_hash = pdf.sha256(data)
        if dup := db.find_duplicate(conn, file_hash=file_hash):
            results.append({"filename": name, "status": "duplicate", "id": dup})
            continue
        info = pdf.analyze(data)
        meta = metadata.identify_pdf(info, filename=name)
        identified = meta is not None
        meta = meta or metadata.fallback_meta(info, name)
        if item_type:
            meta["item_type"] = item_type
        dup = db.find_duplicate(conn, doi=meta.get("doi"), arxiv_id=meta.get("arxiv_id"))
        if dup:
            existing = db.get_item(conn, dup)
            if not existing["has_file"]:
                db.set_file(conn, dup, _store_pdf(data), info.fulltext)
                _pdf_added(conn, dup)
                results.append({"filename": name, "status": "attached", "id": dup})
            else:
                results.append({"filename": name, "status": "duplicate", "id": dup})
            continue
        item_id = db.create_item(conn, meta, file=_store_pdf(data), fulltext=info.fulltext,
                                 collection_ids=_collection_ids(conn, collection_id))
        _pdf_added(conn, item_id)
        results.append({"filename": name, "status": "created", "id": item_id,
                        "identified": identified})
    return results


@app.post("/api/items/import", dependencies=[Auth])
def import_identifier(body: ImportIn, conn: Conn):
    result = _import(body, conn)
    if body.to_read:
        _put_on_reading_list(conn, [result["item"]["id"]])
        result["item"] = db.get_item(conn, result["item"]["id"])
    return result


def _import(body: ImportIn, conn) -> dict:
    try:
        kind, value = metadata.classify(body.identifier)
        dup = db.find_duplicate(conn, doi=value if kind == "doi" else None,
                                arxiv_id=value if kind == "arxiv" else None)
        if dup:
            return {"status": "duplicate", "item": db.get_item(conn, dup)}
        meta, pdf_bytes = metadata.resolve(body.identifier)
    except metadata.MetadataError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Error contacting the external service: {e}")
    if dup := db.find_duplicate(conn, doi=meta.get("doi"), arxiv_id=meta.get("arxiv_id")):
        return {"status": "duplicate", "item": db.get_item(conn, dup)}
    file, fulltext = None, ""
    if pdf_bytes:
        file, fulltext = _store_pdf(pdf_bytes), pdf.analyze(pdf_bytes).fulltext
    item_id = db.create_item(conn, meta, file=file, fulltext=fulltext,
                             collection_ids=_collection_ids(conn, body.collection_id))
    _pdf_added(conn, item_id) if file else storage.sync_item(conn, item_id)
    return {"status": "created", "item": db.get_item(conn, item_id)}


@app.post("/api/items/{item_id}/file", dependencies=[Auth])
def attach_file(item_id: int, conn: Conn, file: UploadFile = File(...)):
    item = _item_or_404(conn, item_id)
    data = file.file.read()
    if not pdf.is_pdf(data):
        raise HTTPException(422, "Not a PDF")
    old, _ = db.get_item_file(conn, item_id)
    db.set_file(conn, item_id, _store_pdf(data), pdf.analyze(data).fulltext)
    storage.delete(old)
    _pdf_added(conn, item_id)
    return db.get_item(conn, item["id"])


@app.get("/api/items/{item_id}/file", dependencies=[Auth])
def get_file(item_id: int, conn: Conn, download: bool = False):
    path = _pdf_path_or_404(conn, item_id)
    return FileResponse(path, media_type="application/pdf", filename=path.name,
                        content_disposition_type="attachment" if download else "inline")


@app.get("/api/items/{item_id}/annotated.pdf", dependencies=[Auth])
def get_annotated_file(item_id: int, conn: Conn):
    """Download a copy of the PDF with the annotations embedded."""
    path = _pdf_path_or_404(conn, item_id)
    data = annotate.export(path.read_bytes(), db.list_annotations(conn, item_id))
    filename = f"{path.stem} (annotated).pdf"
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": _content_disposition("attachment", filename)})


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #

class CoverIn(BaseModel):
    figure_id: int | None = None      # None: back to the first figure


@app.get("/api/items/{item_id}/figures", dependencies=[Auth])
def list_figures(item_id: int, conn: Conn):
    item = _item_or_404(conn, item_id)
    return {"status": item["figures_status"], "cover_id": item["cover"] and item["cover"]["id"],
            "figures": figures.list_figures(conn, item_id)}


@app.get("/api/figures/{figure_id}/{size}.webp", dependencies=[Auth])
def get_figure(figure_id: int, size: Literal["thumb", "full"], conn: Conn, v: str = ""):
    r = conn.execute("SELECT item_id, pdf_hash, idx FROM figures WHERE id = ?", (figure_id,)).fetchone()
    if r and v and not r["pdf_hash"].startswith(v):
        r = None       # a figure of an earlier PDF (figure ids can be reused)
    path = r and figures.file_path(r["item_id"], r["pdf_hash"], r["idx"], size)
    if not path or not path.exists():
        raise HTTPException(404, "Figure not found")
    # The URL carries the PDF's hash, so the image never changes behind it.
    return FileResponse(path, media_type="image/webp",
                        headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.put("/api/items/{item_id}/cover", dependencies=[Auth])
def set_cover(item_id: int, body: CoverIn, conn: Conn):
    _item_or_404(conn, item_id)
    if body.figure_id is not None and not conn.execute(
            "SELECT 1 FROM figures WHERE id = ? AND item_id = ?", (body.figure_id, item_id)).fetchone():
        raise HTTPException(404, "That figure is not one of this paper's")
    conn.execute("UPDATE items SET cover_figure_id = ? WHERE id = ?", (body.figure_id, item_id))
    conn.commit()
    return db.get_item(conn, item_id)


@app.post("/api/items/{item_id}/figures/extract", dependencies=[Auth])
def extract_figures(item_id: int, conn: Conn):
    """Extract the figures again (in the background)."""
    item = _item_or_404(conn, item_id)
    if not item["has_file"]:
        raise HTTPException(422, "This item has no PDF")
    figures.schedule(conn, item_id, force=True)
    return db.get_item(conn, item_id)


# --------------------------------------------------------------------------- #
# Supplementary information
# --------------------------------------------------------------------------- #

# Shown in the browser; anything else (HTML and SVG included) is always downloaded.
INLINE_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
                ".txt": "text/plain; charset=utf-8", ".csv": "text/plain; charset=utf-8"}
SUPP_EXT_RE = re.compile(r"\.[a-z0-9]{1,10}")


@app.post("/api/items/{item_id}/supplementary", dependencies=[Auth])
def add_supplementary(item_id: int, conn: Conn, file: UploadFile = File(...)):
    """Attach a supplementary file (any type) to a paper."""
    _item_or_404(conn, item_id)
    data = file.file.read()
    if not data:
        raise HTTPException(422, "The file is empty")
    name = (file.filename or "").strip() or "Supplementary information"
    file_hash = pdf.sha256(data)
    row = conn.execute("SELECT file_hash FROM items WHERE id = ?", (item_id,)).fetchone()
    if row["file_hash"] == file_hash:
        raise HTTPException(409, "This is the paper's own PDF")
    if db.find_supplementary(conn, item_id, file_hash):
        return {"status": "duplicate", "item": db.get_item(conn, item_id)}
    is_pdf = pdf.is_pdf(data)
    ext = ".pdf" if is_pdf else Path(name).suffix.lower()
    if not SUPP_EXT_RE.fullmatch(ext):
        ext = ".bin"
    fulltext = ""
    if is_pdf:
        try:
            fulltext = pdf.analyze(data).fulltext
        except Exception:  # an unreadable PDF is still worth keeping
            fulltext = ""
    db.add_supplementary(conn, item_id, storage.save_new(data, file_hash, ext), name, fulltext)
    storage.sync_item(conn, item_id)
    return {"status": "added", "item": db.get_item(conn, item_id)}


def _supplementary_or_404(conn, supp_id: int):
    row = db.get_supplementary(conn, supp_id)
    if row is None:
        raise HTTPException(404, "Supplementary file not found")
    return row


@app.get("/api/supplementary/{supp_id}/file", dependencies=[Auth])
def get_supplementary_file(supp_id: int, conn: Conn, download: bool = False):
    row = _supplementary_or_404(conn, supp_id)
    path = storage.abs_path(row["file_name"])
    if not path.exists():
        raise HTTPException(404, "The file is missing from the papers folder")
    media = INLINE_TYPES.get(path.suffix.lower())
    inline = media is not None and not download
    return FileResponse(path, media_type=media or "application/octet-stream", filename=path.name,
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff"})


@app.delete("/api/supplementary/{supp_id}", dependencies=[Auth])
def delete_supplementary(supp_id: int, conn: Conn):
    _supplementary_or_404(conn, supp_id)
    item_id, name = db.delete_supplementary(conn, supp_id)
    storage.delete(name)
    storage.sync_item(conn, item_id)   # "SI 2" becomes "SI" when the first one goes
    return db.get_item(conn, item_id)


@app.post("/api/items/{item_id}/find-pdf", dependencies=[Auth])
def find_pdf(item_id: int, conn: Conn):
    """Look for a free PDF (arXiv, Unpaywall, publisher page) and attach it if found."""
    item = _item_or_404(conn, item_id)
    if item["has_file"]:
        raise HTTPException(409, "This item already has a PDF")
    if not (item.get("doi") or item.get("arxiv_id")):
        raise HTTPException(422, "Add a DOI or arXiv ID first, so that a PDF can be looked up")
    data = metadata.find_pdf(item)
    if data is None:
        hint = "" if settings.contact_email else (
            " Adding a contact email in Settings enables Unpaywall, which finds many more.")
        raise HTTPException(404, "No open-access PDF found." + hint)
    db.set_file(conn, item_id, _store_pdf(data), pdf.analyze(data).fulltext)
    _pdf_added(conn, item_id)
    return db.get_item(conn, item_id)


# --------------------------------------------------------------------------- #
# People and the radar
# --------------------------------------------------------------------------- #

class FollowIn(BaseModel):
    orcid: str = Field(max_length=200)


class RadarSeenIn(BaseModel):
    ids: list[int] | None = None      # None: everything on the radar


def _people_error(e: Exception):
    if isinstance(e, people.PeopleError):
        return HTTPException(422, str(e))
    return HTTPException(502, f"Error contacting ORCID or OpenAlex: {e}")


@app.get("/api/people", dependencies=[Auth])
def list_people(conn: Conn, scope: str = "following"):
    """The people you follow (the sidebar), or everyone (every author in the library)."""
    out = {"people": people.list_people(conn, "all" if scope == "all" else "following"),
           "radar_unseen": people.radar_unseen(conn)}
    if scope != "all":
        out["everyone"] = conn.execute(f"SELECT COUNT(*) FROM people p WHERE {people.IN_LIBRARY}").fetchone()[0]
    return out


@app.post("/api/people", dependencies=[Auth], status_code=201)
def follow_person(body: FollowIn, conn: Conn):
    try:
        pid = people.follow(conn, body.orcid)
    except (people.PeopleError, httpx.HTTPError) as e:
        raise _people_error(e)
    return _person_or_404(conn, pid)


def _person_or_404(conn, person_id: int) -> dict:
    p = people.get_person(conn, person_id)
    if p is None:
        raise HTTPException(404, "That person is not in your library")
    return p


@app.get("/api/people/{person_id}", dependencies=[Auth])
def get_person(person_id: int, conn: Conn):
    return {**_person_or_404(conn, person_id), "works_list": people.person_works(conn, person_id),
            "items": people.person_items(conn, person_id)}


class FollowPersonIn(BaseModel):
    orcid: str | None = None     # needed when their iD is not known yet


@app.post("/api/people/{person_id}/follow", dependencies=[Auth])
def follow_author(person_id: int, body: FollowPersonIn, conn: Conn):
    """Follow an author of your papers (by their iD, or one typed for them)."""
    p = _person_or_404(conn, person_id)
    orcid = body.orcid or p["orcid"]
    if not orcid:
        raise HTTPException(422, "Their ORCID iD is needed to follow them")
    try:
        pid = people.follow(conn, orcid, person_id=person_id)
    except (people.PeopleError, httpx.HTTPError) as e:
        raise _people_error(e)
    return _person_or_404(conn, pid)


@app.delete("/api/people/{person_id}", dependencies=[Auth])
def unfollow_person(person_id: int, conn: Conn):
    _person_or_404(conn, person_id)
    people.unfollow(conn, person_id)
    if conn.execute("SELECT 1 FROM people WHERE id = ?", (person_id,)).fetchone() is None:
        people.delete_photo(person_id)
    return {"ok": True}


class MeIn(BaseModel):
    on: bool = True


@app.post("/api/my-papers/works/{work_id}/ignore", dependencies=[Auth])
def ignore_my_work(work_id: int, conn: Conn, body: MeIn):
    """Stop listing one of your publications as missing from the library (on=false: list it again)."""
    if not people.ignore_work(conn, work_id, body.on):
        raise HTTPException(404, "Not one of your publications")
    return {"ok": True}


@app.post("/api/people/{person_id}/me", dependencies=[Auth])
def set_me(person_id: int, body: MeIn, conn: Conn):
    """Say that this author is you (your papers are then theirs), or that they are not."""
    _person_or_404(conn, person_id)
    people.set_me(conn, person_id, body.on)
    return _person_or_404(conn, person_id)


@app.get("/api/my-papers", dependencies=[Auth])
def my_page(conn: Conn):
    """The top of My papers: you, your citations and h-index, your publications not in the library."""
    return people.my_page(conn) or {"person": None}


class MergeIn(BaseModel):
    other_id: int
    name: str | None = Field(default=None, max_length=300)    # the name to keep


@app.post("/api/people/{person_id}/merge", dependencies=[Auth])
def merge_people(person_id: int, body: MergeIn, conn: Conn):
    """Merge someone into this person (the same person, with their name spelt differently)."""
    _person_or_404(conn, person_id)
    _person_or_404(conn, body.other_id)
    try:
        authors.merge(conn, person_id, body.other_id, body.name)
    except authors.MergeError as e:
        raise HTTPException(409, str(e))
    return _person_or_404(conn, person_id)


@app.get("/api/people/{person_id}/similar", dependencies=[Auth])
def similar_people(person_id: int, conn: Conn):
    """People who may be this one with their name spelt differently."""
    _person_or_404(conn, person_id)
    everyone = {p["id"]: p for p in people.list_people(conn, "all")}
    return {"people": [everyone[i] for i in authors.similar_people(conn, person_id) if i in everyone]}


@app.post("/api/people/{person_id}/profile", dependencies=[Auth])
def person_profile(person_id: int, conn: Conn, force: bool = False):
    """Look up someone's profile (position, citations, photo) if it is out of date: the
    person's page asks when it is opened (the background usually got there first)."""
    p = _person_or_404(conn, person_id)
    # Everyone's profile is renewed in the background every few days (BUBO_PROFILE_DAYS).
    stale = (datetime.now(timezone.utc) - timedelta(days=people.profile_days())).isoformat(timespec="seconds")
    if p["orcid"] and (force or not p.get("profile_checked") or p["profile_checked"] < stale):
        try:
            people.refresh_profile(conn, person_id)
        except Exception as e:      # a profile is a nicety
            log.warning("Profile of person %s: %s", person_id, e)
    return _person_or_404(conn, person_id)


@app.get("/api/people/{person_id}/photo", dependencies=[Auth])
def person_photo(person_id: int, conn: Conn):
    p = _person_or_404(conn, person_id)
    path = p["photo"] and people.photo_dir() / p["photo"]
    if not path or not path.exists():
        raise HTTPException(404, "No photo")
    return FileResponse(path, media_type="image/webp",
                        headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.post("/api/people/{person_id}/photo", dependencies=[Auth])
def upload_person_photo(person_id: int, conn: Conn, file: UploadFile = File(...)):
    _person_or_404(conn, person_id)
    data = file.file.read(15 * 1024 * 1024 + 1)
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "That image is too large (15 MB at most)")
    try:
        name = people.save_photo(person_id, data)
    except people.PeopleError as e:
        raise HTTPException(422, str(e))
    conn.execute("UPDATE people SET photo = ?, photo_source = 'upload', photo_credit = NULL, "
                 "profile_checked = ? WHERE id = ?", (name, db.now(), person_id))
    conn.commit()
    return _person_or_404(conn, person_id)


@app.delete("/api/people/{person_id}/photo", dependencies=[Auth])
def remove_person_photo(person_id: int, conn: Conn):
    """Remove the photo, and do not fetch one from Wikidata again."""
    _person_or_404(conn, person_id)
    people.delete_photo(person_id)
    conn.execute("UPDATE people SET photo = NULL, photo_source = 'removed', photo_credit = NULL WHERE id = ?",
                 (person_id,))
    conn.commit()
    return _person_or_404(conn, person_id)


@app.post("/api/people/{person_id}/refresh", dependencies=[Auth])
def refresh_person(person_id: int, conn: Conn):
    _person_or_404(conn, person_id)
    try:
        new = people.refresh_person(conn, person_id, full=True)   # the whole list, on request
    except (people.PeopleError, httpx.HTTPError) as e:
        raise _people_error(e)
    try:
        people.refresh_profile(conn, person_id)
    except Exception:          # the works were refreshed; the profile can wait
        pass
    return {"new": new, **_person_or_404(conn, person_id)}


@app.get("/api/items/{item_id}/people", dependencies=[Auth])
def item_people(item_id: int, conn: Conn):
    """Which of the paper's authors are people you follow (with their photos)."""
    item = _item_or_404(conn, item_id)
    return {"authors": people.item_people(conn, item)}


@app.get("/api/radar", dependencies=[Auth])
def get_radar(conn: Conn):
    return {"works": people.radar(conn), "unseen": people.radar_unseen(conn)}


@app.post("/api/radar/refresh", dependencies=[Auth])
def refresh_radar(conn: Conn):
    """Look at everyone followed now (the radar also does this every few hours)."""
    return {"new": people.refresh_all(conn), "unseen": people.radar_unseen(conn)}


@app.post("/api/radar/seen", dependencies=[Auth])
def radar_seen(body: RadarSeenIn, conn: Conn):
    stamp = db.now()
    if body.ids is None:
        conn.execute("UPDATE person_works SET seen_at = ? WHERE is_new = 1 AND seen_at IS NULL", (stamp,))
    else:
        keys = [r[0] for r in conn.execute(
            f"SELECT work_key FROM person_works WHERE id IN ({','.join('?' * len(body.ids))})", body.ids)] if body.ids else []
        for k in keys:
            conn.execute("UPDATE person_works SET seen_at = ? WHERE work_key = ? AND seen_at IS NULL", (stamp, k))
    conn.commit()
    return {"unseen": people.radar_unseen(conn)}


@app.post("/api/radar/{work_id}/dismiss", dependencies=[Auth])
def radar_dismiss(work_id: int, conn: Conn):
    row = conn.execute("SELECT work_key FROM person_works WHERE id = ?", (work_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Not on the radar")
    conn.execute("UPDATE person_works SET dismissed_at = ? WHERE work_key = ?", (db.now(), row["work_key"]))
    conn.commit()
    return {"unseen": people.radar_unseen(conn)}


class AddWorkIn(BaseModel):
    collection_id: int | None = None
    to_read: bool = False


@app.post("/api/works/{work_id}/add", dependencies=[Auth])
def add_work(work_id: int, conn: Conn, body: AddWorkIn | None = None):
    """Add a followed person's publication to the library: by its DOI when it has one (with
    the usual metadata and open-access PDF), otherwise from what ORCID/OpenAlex gave."""
    body = body or AddWorkIn()
    w = conn.execute("SELECT * FROM person_works WHERE id = ?", (work_id,)).fetchone()
    if w is None:
        raise HTTPException(404, "Publication not found")
    if w["doi"]:
        result = import_identifier(ImportIn(identifier=w["doi"], collection_id=body.collection_id,
                                            to_read=body.to_read), conn)
    else:
        if w["item_id"] and db.get_item(conn, w["item_id"]):
            return {"status": "duplicate", "item": db.get_item(conn, w["item_id"])}
        year = int(w["pub_date"][:4]) if w["pub_date"] else None
        item_id = db.create_item(conn, {
            "item_type": "article" if (w["type"] or "").endswith("article") else "misc",
            "title": w["title"], "authors": json.loads(w["authors"] or "[]"), "year": year,
            "venue": w["venue"], "url": w["url"],
        }, collection_ids=_collection_ids(conn, body.collection_id))
        if body.to_read:
            _put_on_reading_list(conn, [item_id])
        conn.execute("UPDATE person_works SET item_id = ? WHERE work_key = ?", (item_id, w["work_key"]))
        conn.commit()
        result = {"status": "created", "item": db.get_item(conn, item_id)}
    # Adding a paper from the radar also counts as having seen it there.
    conn.execute("UPDATE person_works SET seen_at = COALESCE(seen_at, ?) WHERE work_key = ?", (db.now(), w["work_key"]))
    conn.commit()
    return result


@app.get("/api/home", dependencies=[Auth])
def home(conn: Conn):
    """The home page: the library at a glance, with what is new and what needs doing. (The item
    pane is empty when nothing is selected: the home page took the place of its overview.)"""
    items = db.list_items(conn, sort="added")
    to_read = db.list_items(conn, to_read=True, sort="to_read_desc")
    incomplete = [{**i, "missing": db.missing_details(i)} for i in items if db.is_incomplete(i)]
    following = people.list_people(conn)
    radar = people.radar(conn)
    shelf = sorted(journals.list_journals(conn), key=lambda j: (-j["papers"], j["name"].lower()))
    counts = db.library_counts(conn)
    mine = db.list_items(conn, mine=True, sort="year") if counts["me"] else []
    return {
        "me": counts["me"], "mine": mine[:12],
        "citations": people.latest_citations(conn) if counts["me"] else [],
        "counts": {
            "papers": len(items), "with_pdf": sum(1 for i in items if i["has_file"]), "to_read": len(to_read),
            "journals": counts["journals"], "trash": counts["trash"], "mine": len(mine),
            "people": conn.execute(f"SELECT COUNT(*) FROM people p WHERE {people.IN_LIBRARY}").fetchone()[0],
            "following": len(following), "radar_unseen": people.radar_unseen(conn), "radar": len(radar),
            "collections": conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0],
        },
        "recent": items[:12], "to_read": to_read[:12],
        "incomplete": incomplete[:8], "incomplete_total": len(incomplete),
        "radar": radar[:6], "journals": shelf[:8], "following": following[:12],
    }


@app.get("/api/items/{item_id}/text-matches", dependencies=[Auth])
def text_matches(item_id: int, conn: Conn, q: str):
    """Sentences of the item's PDF that contain the search, with their page numbers."""
    path = _pdf_path_or_404(conn, item_id)
    row = conn.execute("SELECT file_hash FROM items WHERE id = ?", (item_id,)).fetchone()
    return textsearch.find(path.read_bytes(), q, pages=ocr.saved_pages(item_id, row["file_hash"] if row else None))


@app.get("/api/items/{item_id}/annotations", dependencies=[Auth])
def list_annotations(item_id: int, conn: Conn):
    _item_or_404(conn, item_id)
    return db.list_annotations(conn, item_id)


@app.post("/api/items/{item_id}/annotations", dependencies=[Auth], status_code=201)
def create_annotation(item_id: int, body: AnnotationIn, conn: Conn):
    _item_or_404(conn, item_id)
    return db.get_annotation(conn, db.create_annotation(conn, item_id, body.model_dump()))


@app.patch("/api/annotations/{ann_id}", dependencies=[Auth])
def update_annotation(ann_id: int, body: AnnotationPatch, conn: Conn):
    if db.get_annotation(conn, ann_id) is None:
        raise HTTPException(404, "Annotation not found")
    db.update_annotation(conn, ann_id, body.model_dump(exclude_unset=True, exclude_none=True)
                         | ({"comment": body.comment} if "comment" in body.model_fields_set else {}))
    return db.get_annotation(conn, ann_id)


@app.delete("/api/annotations/{ann_id}", dependencies=[Auth])
def delete_annotation(ann_id: int, conn: Conn):
    db.delete_annotation(conn, ann_id)
    return {"ok": True}


def find_metadata(conn, item: dict) -> dict | None:
    row = conn.execute("SELECT file_name FROM items WHERE id = ?", (item["id"],)).fetchone()
    data = None
    if row and row["file_name"]:
        try:
            data = storage.abs_path(row["file_name"]).read_bytes()
        except OSError:
            pass
    return metadata.find_for_item(item, data)


@app.get("/api/items/{item_id}/refresh-preview", dependencies=[Auth])
def refresh_preview(item_id: int, conn: Conn):
    """Re-fetch the metadata (DOI first, then arXiv ID) and list what would change.

    Nothing is saved: the interface lets the user pick fields and applies them with PATCH.
    """
    item = _item_or_404(conn, item_id)
    try:
        if item.get("doi"):
            source, fetched = "Crossref", metadata.fetch_crossref(item["doi"])
        elif item.get("arxiv_id"):
            source, fetched = "arXiv", metadata.fetch_arxiv(item["arxiv_id"])
        else:
            source, fetched = "Crossref", find_metadata(conn, item)
            if not fetched:
                raise HTTPException(422, "Bubo could not find this paper online. Papers without a DOI "
                                         "(many older ones, book chapters…) may not be listed anywhere.")
    except metadata.MetadataError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Error contacting the external service: {e}")
    return {"source": source, "changes": metadata.diff(item, fetched)}


@app.get("/api/items/{item_id}/bibtex", dependencies=[Auth], response_class=PlainTextResponse)
def item_bibtex(item_id: int, conn: Conn):
    return bibtex.entry(_item_or_404(conn, item_id))


@app.get("/api/items/{item_id}/citation", dependencies=[Auth])
def item_citation(item_id: int, conn: Conn, style: CitationStyle | None = None):
    """The item's reference in the given style (default: the one chosen in Settings)."""
    item = _item_or_404(conn, item_id)
    style = style or _settings(conn)["citation_style"]
    if style not in citation.STYLES:
        style = citation.DEFAULT_STYLE
    return {"style": style, "name": citation.STYLES[style], **citation.format(item, style)}


@app.get("/api/citation-styles", dependencies=[Auth])
def citation_styles():
    return [{"id": sid, "name": name, "example": citation.format(citation.EXAMPLE, sid)}
            for sid, name in citation.STYLES.items()]


@app.get("/api/settings", dependencies=[Auth])
def get_settings(conn: Conn):
    return _settings(conn)


@app.patch("/api/settings", dependencies=[Auth])
def update_settings(body: SettingsIn, conn: Conn):
    values = body.model_dump(exclude_none=True)
    if "contact_email" in values:
        email = values["contact_email"].strip()
        if email and not EMAIL_RE.fullmatch(email):
            raise HTTPException(422, "That does not look like an email address")
        values["contact_email"] = email
        settings.contact_email = email or settings.env_contact_email
    db.set_settings(conn, values)
    return _settings(conn)


@app.post("/api/export/bibtex", dependencies=[Auth])
def export_bibtex(body: ExportIn, conn: Conn):
    items = db.list_items(conn, ids=body.ids, sort="authors")
    return Response(bibtex.export(items), media_type="application/x-bibtex; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="bubo.bib"'})


# --------------------------------------------------------------------------- #
# Collections and tags
# --------------------------------------------------------------------------- #

@app.get("/api/collections", dependencies=[Auth])
def list_collections(conn: Conn):
    return db.list_collections(conn)


@app.post("/api/collections", dependencies=[Auth], status_code=201)
def create_collection(body: CollectionIn, conn: Conn):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "The name cannot be empty")
    if body.parent_id is not None and not db.collection_exists(conn, body.parent_id):
        raise HTTPException(404, "Parent collection not found")
    return {"id": db.create_collection(conn, name, body.parent_id)}


@app.patch("/api/collections/{cid}", dependencies=[Auth])
def update_collection(cid: int, body: CollectionIn, conn: Conn):
    if not db.collection_exists(conn, cid):
        raise HTTPException(404, "Collection not found")
    fields = body.model_fields_set
    name = body.name.strip() if body.name else None
    if "name" in fields and not name:
        raise HTTPException(422, "The name cannot be empty")
    if "parent_id" in fields and body.parent_id is not None \
            and not db.collection_exists(conn, body.parent_id):
        raise HTTPException(404, "Parent collection not found")
    try:
        db.update_collection(conn, cid, name, body.parent_id, "parent_id" in fields)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.delete("/api/collections/{cid}", dependencies=[Auth])
def delete_collection(cid: int, conn: Conn):
    db.delete_collection(conn, cid)
    return {"ok": True}


@app.post("/api/collections/{cid}/items", dependencies=[Auth])
def add_to_collection(cid: int, body: ItemIds, conn: Conn):
    if not db.collection_exists(conn, cid):
        raise HTTPException(404, "Collection not found")
    db.add_to_collection(conn, cid, body.item_ids)
    return {"ok": True}


@app.delete("/api/collections/{cid}/items/{item_id}", dependencies=[Auth])
def remove_from_collection(cid: int, item_id: int, conn: Conn):
    db.remove_from_collection(conn, cid, item_id)
    return {"ok": True}


@app.get("/api/tags", dependencies=[Auth])
def list_tags(conn: Conn):
    return db.list_tags(conn)


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}


# Papers in the trash for more than 30 days go for good (at startup, and when the trash is opened).
_trash_conn = db.connect()
try:
    purge_expired_trash(_trash_conn)
finally:
    _trash_conn.close()
