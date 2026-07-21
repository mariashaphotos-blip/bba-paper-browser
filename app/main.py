from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from app.db import database_configs, fetch_all, fetch_one, load_config


app = FastAPI(title=load_config().get("app", {}).get("title", "BBA Paper Browser"))

BASE_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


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
    try:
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
                ) as artifact_count
            from papers p
            {where}
            order by p.publication_year desc, p.created_at desc
            limit :limit offset :offset
            """,
            params,
        )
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
            "page": page,
            "papers": papers,
            "error_message": error_message,
        },
    )


@app.get("/papers/{paper_id}")
def paper_detail(request: Request, paper_id: str, source: str = "general"):
    source = source_or_404(source)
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
                )

    if artifact.get("source_url"):
        return RedirectResponse(str(artifact["source_url"]))

    raise HTTPException(status_code=404, detail="No downloadable file location")
