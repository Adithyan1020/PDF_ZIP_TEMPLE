"""PDF -> temple folders zip.  Run:  python app.py   then open http://127.0.0.1:5000"""
from __future__ import annotations

import atexit
import errno
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import webbrowser

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

import builder
import extractor
import pymupdf
import verify

HERE = os.path.dirname(os.path.abspath(__file__))
JOB_TTL = 60 * 60  # delete a job after an hour without use

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 300 * 1024 * 1024

JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
WORK = threading.Lock()   # one PDF or ZIP at a time: keeps memory low, and PyMuPDF is not thread-safe

# Photos and ZIPs live in temporary files, not in memory.
TMP_PREFIX = "temple_zip_"


def _remove_leftovers():
    """Delete folders left behind by runs that were closed abruptly."""
    for entry in os.scandir(tempfile.gettempdir()):
        try:
            if (entry.name.startswith(TMP_PREFIX) and entry.is_dir(follow_symlinks=False)
                    and time.time() - entry.stat().st_mtime > 24 * 60 * 60):
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            pass


_remove_leftovers()
STORE = tempfile.mkdtemp(prefix=TMP_PREFIX)
atexit.register(shutil.rmtree, STORE, ignore_errors=True)


def _cleanup():
    now = time.time()
    with LOCK:
        old = [JOBS.pop(j) for j in [j for j, v in JOBS.items() if now - v["used"] > JOB_TTL]]
    for job in old:
        shutil.rmtree(job["dir"], ignore_errors=True)


def _get_job(jid):
    with LOCK:
        job = JOBS.get(jid)
        if job:
            job["used"] = time.time()
        return job


@app.errorhandler(OSError)
def disk_error(exc):
    if exc.errno == errno.ENOSPC:
        return jsonify(error="The server has run out of storage space. "
                             "Please try fewer PDFs, or try again in an hour."), 507
    app.logger.error("File error", exc_info=exc)
    return jsonify(error="The server had a problem saving files. Please try again."), 500


@app.get("/")
def index():
    return send_from_directory(HERE, "index.html")


@app.get("/health")
def health():
    """Tiny page for a cron job / uptime monitor to ping."""
    return "OK", 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}


@app.post("/api/extract")
def api_extract():
    _cleanup()
    # a "job" id adds this PDF to an earlier upload, so several PDFs share one ZIP
    jid = request.form.get("job")
    if jid and not _get_job(jid):
        return jsonify(error="This upload has expired. Please upload the PDFs again."), 410
    f = request.files.get("pdf")
    if not f or not f.filename:
        return jsonify(error="No PDF uploaded."), 400
    if f.stream.read(4) != b"%PDF":
        return jsonify(error="That file is not a PDF."), 400
    f.stream.seek(0)

    new_jid = jid or uuid.uuid4().hex
    job_dir = os.path.join(STORE, new_jid)
    folder = os.path.join(job_dir, uuid.uuid4().hex)    # this PDF's photos
    os.makedirs(folder)
    articles = []
    try:
        pdf_path = os.path.join(folder, "upload.pdf")
        f.save(pdf_path)
        with WORK:
            articles = extractor.extract(pdf_path, folder)["articles"]
            with pymupdf.open(pdf_path) as doc:
                problems = verify.check(doc, articles)
        os.remove(pdf_path)
    except OSError:
        articles = []
        raise                   # see disk_error
    except Exception:  # noqa: BLE001
        app.logger.exception("Could not read a PDF")
        return jsonify(error="Could not read the PDF. The file may be damaged."), 400
    finally:
        if not articles:
            shutil.rmtree(folder if jid else job_dir, ignore_errors=True)
    if not articles:
        return jsonify(error="No articles found. Each article needs a large bold title "
                             "followed by a location line."), 400

    stem = os.path.splitext(os.path.basename(f.filename))[0]
    jid = new_jid
    with LOCK:
        job = JOBS.setdefault(jid, {"name": stem, "dir": job_dir, "images": {}, "problems": {}})
        job["used"] = time.time()
        first = len(job["images"])      # article numbering continues across PDFs
        job["images"].update({first + i: a.images for i, a in enumerate(articles)})
        job["problems"].update({first + i: p for i, p in enumerate(problems) if p})

    return jsonify(
        job=jid,
        zip_name=f"{stem}.zip",
        articles=[{
            "index": first + i,
            "number": a.number,
            "title": a.title,
            "location": a.location,
            "paragraphs": a.paragraphs,
            "highlights": a.highlights,
            "links": a.links,
            "pages": a.pages,
            "problems": problems[i],
            "images": [{"ext": img["ext"], "size": img["size"]} for img in a.images],
        } for i, a in enumerate(articles)],
    )


@app.get("/api/job/<jid>/image/<int:art>/<int:idx>")
def api_image(jid, art, idx):
    job = _get_job(jid) or abort(404)
    imgs = job["images"].get(art) or abort(404)
    if not 0 <= idx < len(imgs):
        abort(404)
    img = imgs[idx]
    mime = "image/jpeg" if img["ext"] == "jpg" else "image/png"
    resp = send_file(img["path"], mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=7200"
    return resp


@app.post("/api/job/<jid>/image/<int:art>")
def api_add_image(jid, art):
    """Add the user's own photo to a temple. Photos are only ever appended, so indexes stay valid."""
    job = _get_job(jid)
    if not job:
        return jsonify(error="This upload has expired. Please upload the PDF again."), 410
    imgs = job["images"].get(art)
    if imgs is None:
        abort(404)
    f = request.files.get("photo")
    if not f:
        return jsonify(error="No photo uploaded."), 400
    head = f.stream.read(8)
    f.stream.seek(0)
    if head.startswith(b"\xff\xd8\xff"):
        ext = "jpg"
    elif head == b"\x89PNG\r\n\x1a\n":
        ext = "png"
    else:
        return jsonify(error="Only JPG and PNG photos can be added."), 400
    path = os.path.join(job["dir"], f"{uuid.uuid4().hex}.{ext}")
    try:
        f.save(path)
    except OSError:
        if os.path.exists(path):
            os.remove(path)
        raise                   # see disk_error
    img = {"ext": ext, "path": path, "size": os.path.getsize(path)}
    with LOCK:
        imgs.append(img)
        idx = len(imgs) - 1
    return jsonify(id=idx, ext=ext, size=img["size"])


@app.post("/api/job/<jid>/zip")
def api_zip(jid):
    job = _get_job(jid)
    if not job:
        return jsonify(error="This upload has expired. Please upload the PDF again."), 410
    payload = request.get_json(silent=True) or {}
    articles = [a for a in payload.get("articles", []) if a.get("include", True)]
    if not articles:
        return jsonify(error="Nothing selected to export."), 400
    if not payload.get("accept_problems") and any(a.get("index") in job["problems"] for a in articles):
        return jsonify(error="Some text does not match the PDF. Please check the marked temples first."), 409
    name = re.sub(r'[<>:"/\\|?*]', "", payload.get("zip_name") or f"{job['name']}.zip")
    if not name.lower().endswith(".zip"):
        name += ".zip"
    out = tempfile.TemporaryFile(dir=job["dir"])     # deletes itself once it has been sent
    try:
        with WORK:
            builder.build_zip(articles, job["images"], out)
        size = out.tell()
        out.seek(0)
        resp = send_file(out, mimetype="application/zip", as_attachment=True, download_name=name)
    except builder.TextMismatch as exc:
        out.close()
        app.logger.error("Word file check failed: %s", exc)
        return jsonify(error=f"{exc} No ZIP was made."), 500
    except BaseException:
        out.close()
        raise
    resp.content_length = size
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "127.0.0.1")   # HOST=0.0.0.0 to allow other devices
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    app.run(host=host, port=port, debug=False)
