from __future__ import annotations

import base64
import os
import secrets
from pathlib import Path
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from app.db import database_configs, fetch_all, fetch_one, load_config


app = FastAPI(title=load_config().get("app", {}).get("title", "BBA Paper Browser"))

BASE_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def access_password() -> str:
    config = load_config()
    return os.environ.get("BBA_BROWSER_PASSWORD") or config.get("app", {}).get("access_password", "")


@app.middleware("http")
async def require_password(request: Request, call_next):
    password = access_password()
    if not password:
        return await call_next(request)

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header.split(" ", 1)[1]).decode("utf-8")
            _, _, provided_password = decoded.partition(":")
            if secrets.compare_digest(provided_password, password):
                return await call_next(request)
        except Exception:
            pass

    return PlainTextResponse(
        "BBA Paper Browser requires an access password.",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="BBA Paper Browser"'},
    )


ARTIFACT_LABELS = {
    "full_text:jats_xml": ("Full text XML", "XML full text", "Machine-readable paper text"),
    "full_text:pdf": ("Paper PDF", "PDF paper", "Human-readable paper"),
    "supplement:archive": ("Supplementary material ZIP", "Supplement", "May contain tables, figures, or data files"),
    "supplement:xlsx": ("Supplementary table XLSX", "Data table", "Spreadsheet attached to the paper"),
    "supplement:xls": ("Supplementary table XLS", "Data table", "Spreadsheet attached to the paper"),
    "supplement:csv": ("Supplementary table CSV", "Data table", "Table attached to the paper"),
    "supplement:tsv": ("Supplementary table TSV", "Data table", "Table attached to the paper"),
}


def artifact_kind(artifact_type: object, source_format: object, file_name: object = None) -> tuple[str, str, str]:
    artifact = str(artifact_type or "").lower()
    fmt = str(source_format or "").lower()
    name = str(file_name or "").lower()
    suffix = Path(name).suffix.lower().lstrip(".")
    normalized_format = fmt or suffix
    key = f"{artifact}:{normalized_format}"

    if key in ARTIFACT_LABELS:
        return ARTIFACT_LABELS[key]
    if normalized_format == "pdf" or name.endswith(".pdf"):
        return ("Paper PDF", "PDF paper", "Human-readable paper")
    if normalized_format in {"jats_xml", "xml"} or name.endswith(".xml"):
        return ("Full text XML", "XML full text", "Machine-readable paper text")
    if normalized_format in {"zip", "archive"} or name.endswith(".zip"):
        return ("Supplementary material ZIP", "Supplement", "May contain tables, figures, or data files")
    if normalized_format in {"xlsx", "xls", "csv", "tsv"} or suffix in {"xlsx", "xls", "csv", "tsv"}:
        return (f"Supplementary table {normalized_format.upper()}", "Data table", "Table attached to the paper")
    if artifact == "supplement":
        return ("Supplementary file", "Supplement", "Additional file attached to the paper")
    return ("Paper artifact", normalized_format.upper() or "File", "Recorded file or source link")


def short_file_tags(raw_tags: object) -> str:
    if not raw_tags:
        return "None"
    labels: list[str] = []
    for raw in str(raw_tags).split("|"):
        artifact, _, fmt = raw.partition(":")
        _, badge, _ = artifact_kind(artifact.strip(), fmt.strip())
        short = badge.split()[0].upper()
        if badge == "XML full text":
            short = "XML"
        elif badge == "PDF paper":
            short = "PDF"
        elif badge == "Data table":
            short = (fmt.strip() or "TABLE").upper()
        elif badge == "Supplement":
            short = "ZIP" if fmt.strip().lower() in {"archive", "zip"} else "SUPP"
        if short not in labels:
            labels.append(short)
    return " + ".join(labels[:4])


def match_label(paper: dict[str, object], q: str, field: str, search_fields: dict[str, str]) -> str:
    if not q.strip():
        return ""
    if field != "all":
        return search_fields[field]

    needle = q.strip().lower()
    matched: list[str] = []
    if needle in str(paper.get("title") or "").lower():
        matched.append("Title")
    if needle in str(paper.get("journal_name") or "").lower():
        matched.append("Journal")
    if needle in str(paper.get("identifiers") or "").lower():
        matched.append("DOI / PMID / PMCID")
    return ", ".join(matched) or "All fields"


def safe_return_to(value: str, fallback_source: str) -> str:
    if value.startswith("/") and not value.startswith("//"):
        return value
    return f"/?source={fallback_source}"


def sources() -> dict[str, dict[str, str]]:
    return database_configs()


def source_or_404(source: str) -> str:
    if source not in sources():
        raise HTTPException(status_code=404, detail="Unknown data source")
    return source


@app.get("/")
def index(
    request: Request,
    source: str = "general",
    q: str = "",
    field: str = "all",
    page: int = Query(default=1, ge=1),
):
    source = source_or_404(source)
    search_fields = {
        "all": "All fields",
        "title": "Title",
        "journal": "Journal",
        "identifier": "DOI / PMID / PMCID",
    }
    if field not in search_fields:
        field = "all"

    page_size = 25
    offset = (page - 1) * page_size
    like = f"%{q.strip()}%"

    where = ""
    params: dict[str, object] = {"limit": page_size, "offset": offset}
    if q.strip():
        if field == "title":
            where = "where p.title like :like"
        elif field == "journal":
            where = "where p.journal_name like :like"
        elif field == "identifier":
            where = """
            where exists (
                select 1 from paper_identifiers pi
                where pi.paper_id = p.id
                  and pi.identifier_value_raw like :like
            )
            """
        else:
            where = """
            where p.title like :like
               or p.journal_name like :like
               or exists (
                   select 1 from paper_identifiers pi
                   where pi.paper_id = p.id
                     and pi.identifier_value_raw like :like
               )
            """
        params["like"] = like

    error_message = None
    papers = []
    total_count = 0
    result_count = 0
    list_url = "/?" + urlencode({"source": source, "field": field, "q": q, "page": page})
    try:
        count_params = {"like": like} if q.strip() else {}
        total_count_row = fetch_one(
            source,
            "select count(*) as count from papers",
            {},
        )
        result_count_row = fetch_one(
            source,
            f"""
            select count(*) as count
            from papers p
            {where}
            """,
            count_params,
        )
        total_count = int(total_count_row["count"]) if total_count_row else 0
        result_count = int(result_count_row["count"]) if result_count_row else 0
        papers = fetch_all(
            source,
            f"""
            select
                p.id,
                p.title,
                p.journal_name,
                p.publication_year,
                p.article_type,
                p.is_open_access,
                (
                  select group_concat(concat(pi.identifier_type, ':', pi.identifier_value_raw) separator ' | ')
                  from paper_identifiers pi
                  where pi.paper_id = p.id
                ) as identifiers,
                (
                  select count(*)
                  from paper_artifacts pa
                  join paper_versions pv on pv.id = pa.paper_version_id
                  where pv.paper_id = p.id
                ) as artifact_count,
                (
                  select group_concat(distinct concat(pa.artifact_type, ':', coalesce(pa.source_format, 'file')) separator '|')
                  from paper_artifacts pa
                  join paper_versions pv on pv.id = pa.paper_version_id
                  where pv.paper_id = p.id
                ) as artifact_formats
            from papers p
            {where}
            order by p.publication_year desc, p.created_at desc
            limit :limit offset :offset
            """,
            params,
        )
        for paper in papers:
            paper["artifact_summary"] = short_file_tags(paper.get("artifact_formats"))
            paper["match_label"] = match_label(paper, q, field, search_fields)
    except Exception as exc:
        error_message = f"Could not connect to the selected database: {exc}"

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "sources": sources(),
            "current_source": source,
            "query": q,
            "field": field,
            "search_fields": search_fields,
            "total_count": total_count,
            "result_count": result_count,
            "list_url": list_url,
            "page": page,
            "papers": papers,
            "error_message": error_message,
        },
    )


@app.get("/papers/{paper_id}")
def paper_detail(request: Request, paper_id: str, source: str = "general", return_to: str = ""):
    source = source_or_404(source)
    return_to = safe_return_to(return_to, source)
    paper = fetch_one(
        source,
        """
        select *
        from papers
        where id = :paper_id
        """,
        {"paper_id": paper_id},
    )
    if paper is None:
        raise HTTPException(status_code=404, detail="Paper not found")

    identifiers = fetch_all(
        source,
        """
        select identifier_type, identifier_value_raw, is_primary, source_name
        from paper_identifiers
        where paper_id = :paper_id
        order by is_primary desc, identifier_type
        """,
        {"paper_id": paper_id},
    )
    authors = fetch_all(
        source,
        """
        select pa.author_order, pa.name_raw, a.full_name, a.orcid
        from paper_authors pa
        join authors a on a.id = pa.author_id
        where pa.paper_id = :paper_id
        order by pa.author_order
        """,
        {"paper_id": paper_id},
    )
    versions = fetch_all(
        source,
        """
        select id, version_number, source_format, source_url, source_file_uri,
               parse_status, retrieved_at, is_current
        from paper_versions
        where paper_id = :paper_id
        order by version_number desc
        """,
        {"paper_id": paper_id},
    )
    artifacts = fetch_all(
        source,
        """
        select pa.id, pa.artifact_type, pa.source_format, pa.uri, pa.source_url,
               pa.file_name, pa.media_type, pa.sha256, pa.size_bytes, pa.is_primary,
               pv.version_number
        from paper_artifacts pa
        join paper_versions pv on pv.id = pa.paper_version_id
        where pv.paper_id = :paper_id
        order by pa.is_primary desc, pa.artifact_type, pa.file_name
        """,
        {"paper_id": paper_id},
    )
    for artifact in artifacts:
        title, badge, description = artifact_kind(
            artifact.get("artifact_type"),
            artifact.get("source_format"),
            artifact.get("file_name"),
        )
        artifact["display_name"] = title
        artifact["badge"] = badge
        artifact["description"] = description
        artifact["download_label"] = "Download file" if artifact.get("uri") else "Open source"
    metrics = fetch_all(
        source,
        """
        select entity_type, metric_name, numeric_value, text_value, metric_year,
               subject_category, source_name, source_url, measured_at, retrieval_status
        from metric_snapshots
        where paper_id = :paper_id
        order by entity_type, metric_name, measured_at desc
        """,
        {"paper_id": paper_id},
    )
    sections = fetch_all(
        source,
        """
        select ps.section_type, ps.heading_raw, left(ps.text, 500) as preview
        from paper_sections ps
        join paper_versions pv on pv.id = ps.paper_version_id
        where pv.paper_id = :paper_id and pv.is_current = 1
        order by ps.section_order
        limit 12
        """,
        {"paper_id": paper_id},
    )

    return templates.TemplateResponse(
        "paper.html",
        {
            "request": request,
            "sources": sources(),
            "current_source": source,
            "return_to": return_to,
            "paper": paper,
            "identifiers": identifiers,
            "authors": authors,
            "versions": versions,
            "artifacts": artifacts,
            "metrics": metrics,
            "sections": sections,
        },
    )


@app.get("/artifacts/{artifact_id}/download")
def download_artifact(artifact_id: str, source: str = "general"):
    source = source_or_404(source)
    artifact = fetch_one(
        source,
        """
        select id, uri, source_url, file_name, media_type
        from paper_artifacts
        where id = :artifact_id
        """,
        {"artifact_id": artifact_id},
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")

    if artifact.get("uri"):
        parsed = urlparse(str(artifact["uri"]))
        if parsed.scheme in ("", "file"):
            path = Path(parsed.path if parsed.scheme == "file" else str(artifact["uri"]))
            if path.exists() and path.is_file():
                return FileResponse(
                    path,
                    media_type=artifact.get("media_type") or "application/octet-stream",
                    filename=artifact.get("file_name") or path.name,
                    headers={"Content-Disposition": f'attachment; filename="{artifact.get("file_name") or path.name}"'},
                )

    if artifact.get("source_url"):
        return RedirectResponse(str(artifact["source_url"]))

    raise HTTPException(status_code=404, detail="No downloadable file location")
