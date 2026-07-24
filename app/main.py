from __future__ import annotations

import base64
import json
import os
import re
import secrets
import urllib.error
import urllib.request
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


def identifier_value(identifiers: list[dict[str, object]], identifier_type: str) -> str:
    expected = identifier_type.lower()
    for identifier in identifiers:
        raw_type = str(identifier.get("identifier_type") or "").lower()
        if raw_type == expected:
            return str(identifier.get("identifier_value_raw") or "").strip()
    return ""


def pmc_pdf_url(pmcid: str) -> str:
    cleaned = pmcid.strip()
    if not cleaned:
        return ""
    if not cleaned.upper().startswith("PMC"):
        cleaned = f"PMC{cleaned}"
    return f"https://pmc.ncbi.nlm.nih.gov/articles/{cleaned}/pdf/"


def artifact_group(item: dict[str, object]) -> str:
    badge = str(item.get("badge") or "")
    if badge in {"PDF paper", "XML full text"}:
        return "Paper files"
    return "Supplementary files"


def grouped_artifacts(artifacts: list[dict[str, object]]) -> list[dict[str, object]]:
    group_labels = ["Paper files", "Supplementary files"]
    descriptions = {
        "Paper files": "Human-readable PDF and machine-readable XML full text.",
        "Supplementary files": "Attached ZIP, spreadsheet, CSV, TSV, or other source-data files.",
    }
    groups: list[dict[str, object]] = []
    for label in group_labels:
        items = [item for item in artifacts if artifact_group(item) == label]
        if items:
            groups.append({"label": label, "description": descriptions[label], "items": items})
    return groups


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


def chat_config() -> dict[str, str]:
    config = load_config().get("ai_chat", {})
    return {
        "api_key": os.environ.get("DEEPSEEK_API_KEY") or config.get("api_key", ""),
        "base_url": os.environ.get("DEEPSEEK_BASE_URL") or config.get("base_url", "https://api.deepseek.com"),
        "model": os.environ.get("DEEPSEEK_MODEL") or config.get("model", "deepseek-v4-flash"),
    }


def question_terms(question: str) -> list[str]:
    terms = [term.lower() for term in re.findall(r"[A-Za-z0-9_.:/-]{4,}", question)]
    seen: list[str] = []
    for term in terms:
        if term not in seen:
            seen.append(term)
    return seen[:6]


def context_sources(selected_source: str) -> list[str]:
    available = sources()
    if selected_source == "all":
        return list(available)
    if selected_source in available:
        return [selected_source]
    raise HTTPException(status_code=404, detail="Unknown data source")


def retrieve_chat_context(question: str, selected_source: str) -> list[dict[str, object]]:
    terms = question_terms(question)
    if not terms:
        return []

    results: list[dict[str, object]] = []
    conditions = []
    params: dict[str, object] = {"limit": 5}
    for index, term in enumerate(terms):
        key = f"term{index}"
        params[key] = f"%{term}%"
        conditions.append(
            f"""
            lower(coalesce(p.title, '')) like :{key}
            or lower(coalesce(p.journal_name, '')) like :{key}
            or exists (
                select 1 from paper_identifiers pi
                where pi.paper_id = p.id
                  and lower(coalesce(pi.identifier_value_raw, '')) like :{key}
            )
            or exists (
                select 1 from paper_versions pv
                join paper_sections ps on ps.paper_version_id = pv.id
                where pv.paper_id = p.id
                  and lower(coalesce(ps.text, '')) like :{key}
            )
            """
        )
    where = " or ".join(f"({condition})" for condition in conditions)

    for source in context_sources(selected_source):
        try:
            rows = fetch_all(
                source,
                f"""
                select
                    p.id,
                    p.title,
                    p.journal_name,
                    p.publication_year,
                    p.article_type,
                    (
                      select group_concat(concat(pi.identifier_type, ':', pi.identifier_value_raw) separator ' | ')
                      from paper_identifiers pi
                      where pi.paper_id = p.id
                    ) as identifiers,
                    (
                      select group_concat(concat(ps.section_type, ': ', left(ps.text, 650)) separator '\\n---\\n')
                      from paper_versions pv
                      join paper_sections ps on ps.paper_version_id = pv.id
                      where pv.paper_id = p.id
                      order by ps.section_order
                      limit 4
                    ) as section_context
                from papers p
                where {where}
                order by p.publication_year desc, p.created_at desc
                limit :limit
                """,
                params,
            )
            for row in rows:
                row["source"] = source
                results.append(row)
        except Exception:
            continue
    return results[:10]


def aggregate_dimension(question: str) -> str | None:
    normalized = question.strip().lower()
    if not normalized:
        return None

    asks_for_count = any(
        phrase in normalized
        for phrase in [
            "最多",
            "多少",
            "数量",
            "统计",
            "排名",
            "分布",
            "most",
            "count",
            "number",
            "how many",
            "ranking",
            "distribution",
        ]
    )
    if not asks_for_count:
        return None

    if any(term in normalized for term in ["期刊", "journal"]):
        return "journal"
    if any(term in normalized for term in ["年份", "年", "year"]):
        return "year"
    if any(term in normalized for term in ["数据源", "数据库", "组学", "source", "database", "omics"]):
        return "source"
    if any(term in normalized for term in ["文章类型", "论文类型", "类型", "article type", "type"]):
        return "article_type"
    if any(term in normalized for term in ["开放获取", "开源", "oa", "open access"]):
        return "open_access"
    return None


def _label_for_aggregate(value: object, dimension: str) -> str:
    if dimension == "open_access":
        return "Open access" if value in {1, True, "1", "true", "True"} else "Not open access / unknown"
    if value is None or value == "":
        return "Unknown"
    return str(value)


def aggregate_chat_answer(question: str, selected_source: str) -> dict[str, object] | None:
    dimension = aggregate_dimension(question)
    if not dimension:
        return None

    query_by_dimension = {
        "journal": """
            select coalesce(nullif(journal_name, ''), 'Unknown') as label, count(*) as paper_count
            from papers
            group by coalesce(nullif(journal_name, ''), 'Unknown')
            order by paper_count desc, label
            limit 10
        """,
        "year": """
            select coalesce(cast(publication_year as char), 'Unknown') as label, count(*) as paper_count
            from papers
            group by publication_year
            order by paper_count desc, label desc
            limit 10
        """,
        "article_type": """
            select coalesce(nullif(article_type, ''), 'Unknown') as label, count(*) as paper_count
            from papers
            group by coalesce(nullif(article_type, ''), 'Unknown')
            order by paper_count desc, label
            limit 10
        """,
        "open_access": """
            select is_open_access as label, count(*) as paper_count
            from papers
            group by is_open_access
            order by paper_count desc
            limit 10
        """,
    }

    counts: dict[str, dict[str, object]] = {}
    source_counts: list[dict[str, object]] = []
    selected_sources = context_sources(selected_source)

    if dimension == "source":
        for source in selected_sources:
            try:
                row = fetch_one(source, "select count(*) as paper_count from papers")
            except Exception:
                continue
            source_counts.append(
                {
                    "source": source,
                    "paper_count": int(row.get("paper_count") or 0) if row else 0,
                }
            )
        source_counts.sort(key=lambda item: (-int(item["paper_count"]), str(item["source"])))
        results = source_counts
    else:
        for source in selected_sources:
            try:
                rows = fetch_all(source, query_by_dimension[dimension])
            except Exception:
                continue
            for row in rows:
                label = _label_for_aggregate(row.get("label"), dimension)
                paper_count = int(row.get("paper_count") or 0)
                bucket = counts.setdefault(label, {"label": label, "paper_count": 0, "sources": {}})
                bucket["paper_count"] = int(bucket["paper_count"]) + paper_count
                bucket_sources = bucket["sources"]
                if isinstance(bucket_sources, dict):
                    bucket_sources[source] = int(bucket_sources.get(source, 0)) + paper_count
        results = sorted(counts.values(), key=lambda item: (-int(item["paper_count"]), str(item["label"])))[:10]

    if not results:
        return refusal_payload(question, "No aggregate data could be computed from the selected database.")

    top = results[0]
    dimension_labels = {
        "journal": "journal",
        "year": "publication year",
        "source": "data source",
        "article_type": "article type",
        "open_access": "open-access status",
    }
    top_name = top.get("source") if dimension == "source" else top.get("label")
    answer_text = (
        f"The top {dimension_labels[dimension]} is {top_name}, "
        f"with {top.get('paper_count')} stored papers in the selected scope."
    )
    return {
        "status": "answered",
        "answer_type": "aggregate_statistic",
        "question": question,
        "answer": answer_text,
        "metric": "paper_count",
        "dimension": dimension,
        "scope": selected_source,
        "top_result": top,
        "results": results,
        "used_sources": selected_sources,
        "limitations": [
            "This is computed from papers currently stored in the BBA paper databases.",
            "It does not imply journal quality or global publication volume.",
        ],
    }


def build_context_text(context: list[dict[str, object]]) -> str:
    blocks: list[str] = []
    for index, item in enumerate(context, 1):
        blocks.append(
            "\n".join(
                [
                    f"[{index}] source={item.get('source')}",
                    f"title={item.get('title')}",
                    f"journal={item.get('journal_name')}",
                    f"year={item.get('publication_year')}",
                    f"type={item.get('article_type')}",
                    f"identifiers={item.get('identifiers') or 'none'}",
                    f"stored_sections={item.get('section_context') or 'none'}",
                ]
            )
        )
    return "\n\n".join(blocks)


def refusal_payload(question: str, reason: str, context: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "status": "not_answered",
        "answer": None,
        "reason": reason,
        "question": question,
        "used_sources": [
            {
                "source": item.get("source"),
                "title": item.get("title"),
                "identifiers": item.get("identifiers"),
            }
            for item in (context or [])
        ],
    }


def call_deepseek(question: str, context: list[dict[str, object]]) -> dict[str, object]:
    config = chat_config()
    if not config["api_key"]:
        return refusal_payload(
            question,
            "DeepSeek is not configured. Set DEEPSEEK_API_KEY on the server to enable AI answers.",
            context,
        )

    prompt = {
        "task": "Answer the user's question only using the provided BBA paper-browser context.",
        "rules": [
            "Do not use outside knowledge.",
            "Do not invent facts.",
            "If the context does not contain enough information, set status to not_enough_information and answer to null.",
            "Return valid JSON only. Do not wrap it in Markdown.",
        ],
        "required_output_style": {
            "status": "answered | not_enough_information",
            "answer": "string or null",
            "evidence": ["short quotes or section references from the provided context"],
            "confidence": "low | medium | high",
            "limitations": ["missing information or uncertainty"],
            "used_sources": ["paper titles or identifiers used"],
        },
        "question": question,
        "context": build_context_text(context),
    }
    body = {
        "model": config["model"],
        "messages": [
            {
                "role": "system",
                "content": "You are a cautious scientific assistant. You must answer only from provided context and output JSON only.",
            },
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_object"},
        "stream": False,
    }
    request = urllib.request.Request(
        url=config["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            payload = json.loads(response.read().decode("utf-8"))
            content = payload["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:
        return refusal_payload(question, f"DeepSeek API returned HTTP {exc.code}.", context)
    except Exception as exc:
        return refusal_payload(question, f"DeepSeek request failed: {exc}", context)

    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    return {
        "status": "invalid_json",
        "answer": None,
        "reason": "The model did not return valid JSON.",
        "raw_output": content,
    }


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
        artifact["download_label"] = "Download PDF" if badge == "PDF paper" else ("Download file" if artifact.get("uri") else "Open source")
        artifact["download_href"] = f"/artifacts/{artifact['id']}/download?source={source}"
        artifact["button_class"] = "button"

    has_pdf_artifact = any(
        artifact_kind(
            artifact.get("artifact_type"),
            artifact.get("source_format"),
            artifact.get("file_name"),
        )[1]
        == "PDF paper"
        for artifact in artifacts
    )
    pmcid = identifier_value(identifiers, "pmcid")
    if pmcid and not has_pdf_artifact:
        artifacts.insert(
            0,
            {
                "id": f"pmc-pdf-{pmcid}",
                "display_name": "Paper PDF",
                "badge": "PDF paper",
                "description": "Human-readable full-text PDF from PubMed Central",
                "file_name": f"{pmcid}.pdf",
                "source_format": "pdf",
                "source_url": pmc_pdf_url(pmcid),
                "download_href": pmc_pdf_url(pmcid),
                "download_label": "Open PDF source",
                "button_class": "button secondary-button",
                "size_bytes": None,
                "sha256": None,
                "is_virtual": True,
            },
        )
    artifacts.sort(key=lambda item: 0 if item.get("badge") == "PDF paper" else 1)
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
            "artifact_groups": grouped_artifacts(artifacts),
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


@app.get("/about")
def about(request: Request, source: str = "general"):
    if source not in sources():
        source = "general"
    return templates.TemplateResponse(
        "about.html",
        {
            "request": request,
            "sources": sources(),
            "current_source": source,
        },
    )


@app.get("/chat")
def chat(request: Request, question: str = "", source: str = "all"):
    selected_sources = context_sources(source)
    context: list[dict[str, object]] = []
    answer: dict[str, object] | None = None
    formatted_answer = ""

    if question.strip():
        answer = aggregate_chat_answer(question, source)
        if answer:
            context = []
        else:
            context = retrieve_chat_context(question, source)
            if not context:
                answer = refusal_payload(
                    question,
                    "No matching stored paper content was found. The chat is restricted to existing database content.",
                )
            else:
                answer = call_deepseek(question, context)
        formatted_answer = json.dumps(answer, ensure_ascii=False, indent=2)

    return templates.TemplateResponse(
        "chat.html",
        {
            "request": request,
            "sources": sources(),
            "current_source": source,
            "selected_sources": selected_sources,
            "question": question,
            "answer": answer,
            "formatted_answer": formatted_answer,
            "context": context,
            "chat_configured": bool(chat_config()["api_key"]),
        },
    )
