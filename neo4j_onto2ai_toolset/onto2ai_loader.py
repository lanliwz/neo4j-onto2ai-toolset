from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from rdflib import BNode, Graph, Literal, Namespace, OWL, RDF, URIRef
from rdflib.plugins.sparql import prepareQuery
from rdflib_neo4j import HANDLE_VOCAB_URI_STRATEGY, Neo4jStore, Neo4jStoreConfig

from neo4j_onto2ai_toolset.onto2ai_tool_config import (
    get_auth_data,
    get_neo4j_model_config,
    semanticdb,
)
from neo4j_onto2ai_toolset.onto2ai_core.base_functions import (
    get_rdf_data,
    resolve_rdf_file_path,
    url_to_filepath,
)
from neo4j_onto2ai_toolset.onto2ai_core.onto_db_initializer import reset_neo4j_db
from neo4j_onto2ai_toolset.onto2ai_core.prefixes import PREFIXES_CANON as prefixes
from neo4j_onto2ai_toolset.onto2ai_core.property_materializer import (
    cleanup_duplicate_relationships,
    materialize_properties,
)

logger = logging.getLogger("onto2ai-engineer")

DCTERMS = Namespace("http://purl.org/dc/terms/")
HISTORY_VERSION = 2

# TOP SPEC / DOMAINS
FIBO_SPEC = "https://spec.edmcouncil.org/fibo/ontology/MetadataFIBO/FIBOSpecification"
FND_DOMAIN = "https://spec.edmcouncil.org/fibo/ontology/FND/MetadataFND/FNDDomain"
BE_DOMAIN = "https://spec.edmcouncil.org/fibo/ontology/BE/MetadataBE/BEDomain"
BP_DOMAIN = "https://spec.edmcouncil.org/fibo/ontology/BP/MetadataBP/BPDomain"
FBC_DOMAIN = "https://spec.edmcouncil.org/fibo/ontology/FBC/MetadataFBC/FBCDomain"

DEFAULT_SELECTION = [FND_DOMAIN, BE_DOMAIN, BP_DOMAIN, FBC_DOMAIN]
DEFAULT_RDF_FORMAT = "application/rdf+xml"

_SELECTION_PRESETS = {
    "fibo-spec": [FIBO_SPEC],
    "fnd": [FND_DOMAIN],
    "be": [BE_DOMAIN],
    "bp": [BP_DOMAIN],
    "fbc": [FBC_DOMAIN],
    "default-domains": DEFAULT_SELECTION,
}

_DEFAULT_HISTORY_PATH = (
    Path(__file__).resolve().parents[1] / "log" / "ontology_load_history.json"
)

def _build_store_config() -> Neo4jStoreConfig:
    return Neo4jStoreConfig(
        auth_data=get_auth_data(),
        custom_prefixes=prefixes,
        handle_vocab_uri_strategy=HANDLE_VOCAB_URI_STRATEGY.SHORTEN,
        batching=True,
    )

# Kept for backward compatibility with older callers.
imported_onto_set: set[str] = set()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _resolve_history_path(path_value: str | None) -> Path:
    env_override = path_value or ""
    if not env_override:
        env_override = os.environ.get("ONTO2AI_LOADER_HISTORY_PATH", "").strip()
    path = Path(env_override).expanduser() if env_override else _DEFAULT_HISTORY_PATH
    return path


def _read_history(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": HISTORY_VERSION, "runs": []}
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if "runs" not in data or not isinstance(data["runs"], list):
        raise ValueError(f"Invalid history file format: {path}")
    data["version"] = max(int(data.get("version", 1)), HISTORY_VERSION)
    return data


def _write_history(path: Path, history: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, sort_keys=False)
        f.write("\n")


def _append_history(path: Path, run_record: dict[str, Any]) -> None:
    history = _read_history(path)
    history["runs"].append(run_record)
    _write_history(path, history)


def _find_history_run(history: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    for run in history.get("runs", []):
        if run.get("run_id") == run_id:
            return run
    return None


def _resolve_selection(preset: str | None, uris: list[str] | None) -> list[str]:
    if uris:
        return uris
    if preset:
        if preset not in _SELECTION_PRESETS:
            raise ValueError(f"Unknown preset '{preset}'.")
        return list(_SELECTION_PRESETS[preset])
    raise ValueError("No ontology selection provided. Use --uri <ontology_iri> or --preset <preset>.")


def _rdf_bytes(rdf_data: Any) -> bytes:
    if isinstance(rdf_data, bytes):
        return rdf_data
    return str(rdf_data).encode("utf-8")


def _record_source_document(
    documents: dict[str, dict[str, Any]] | None,
    uri: str,
    rdf_data: Any,
    graph: Graph,
) -> None:
    if documents is None:
        return
    content = _rdf_bytes(rdf_data)
    documents[uri] = {
        "sha256": hashlib.sha256(content).hexdigest(),
        "byte_count": len(content),
        "local_path": str(Path(resolve_rdf_file_path(uri)).resolve()),
        "ontology_iris": sorted(
            str(ontology) for ontology in graph.subjects(RDF.type, OWL.Ontology)
        ),
    }


_DECLARATION_TYPES = {
    OWL.AnnotationProperty,
    OWL.Class,
    OWL.DatatypeProperty,
    OWL.NamedIndividual,
    OWL.ObjectProperty,
    OWL.Ontology,
}


def _belongs_to_ontology(entity_uri: str, ontology_uri: str) -> bool:
    base = ontology_uri.rstrip("/#")
    return entity_uri == base or entity_uri.startswith((f"{base}/", f"{base}#"))


def _neo4j_relationship_type(predicate: URIRef) -> str | None:
    uri = str(predicate)
    split_at = max(uri.rfind("#"), uri.rfind("/"), uri.rfind(":"))
    if split_at < 0:
        return None
    namespace = uri[: split_at + 1]
    local_name = uri[split_at + 1 :]
    prefix = next(
        (name for name, value in prefixes.items() if value == namespace),
        None,
    )
    if not prefix or not local_name:
        return None
    return f"{prefix}__{local_name}"


def _record_document_provenance(
    graph: Graph,
    document_uri: str,
    entity_provenance: dict[str, dict[str, set[str]]] | None,
    relationship_provenance: dict[tuple[str, str, str], set[str]] | None,
) -> None:
    ontology_iris = {
        str(ontology) for ontology in graph.subjects(RDF.type, OWL.Ontology)
    }

    if entity_provenance is not None:
        for subject in set(graph.subjects()):
            if not isinstance(subject, (URIRef, BNode)):
                continue
            subject_uri = str(subject)
            entry = entity_provenance.setdefault(
                subject_uri,
                {"source_documents": set(), "defined_in": set()},
            )
            entry["source_documents"].add(document_uri)

            declared = any(
                (subject, RDF.type, declaration_type) in graph
                for declaration_type in _DECLARATION_TYPES
            )
            owned = isinstance(subject, BNode) or any(
                _belongs_to_ontology(subject_uri, ontology_uri)
                for ontology_uri in ontology_iris
            )
            if isinstance(subject, BNode) or (declared and (owned or not ontology_iris)):
                entry["defined_in"].add(document_uri)

    if relationship_provenance is not None:
        for subject, predicate, obj in graph:
            if predicate == RDF.type or isinstance(obj, Literal):
                continue
            relationship_type = _neo4j_relationship_type(predicate)
            if relationship_type is None:
                continue
            key = (str(subject), relationship_type, str(obj))
            relationship_provenance.setdefault(key, set()).add(document_uri)


def _record_ontology_metadata(
    graph: Graph,
    metadata: dict[str, dict[str, list[str]]] | None,
) -> None:
    if metadata is None:
        return
    for ontology in graph.subjects(RDF.type, OWL.Ontology):
        ontology_uri = str(ontology)
        entry = metadata.setdefault(
            ontology_uri,
            {"version_iris": [], "version_info": [], "modified": []},
        )
        values_by_key = {
            "version_iris": graph.objects(ontology, OWL.versionIRI),
            "version_info": graph.objects(ontology, OWL.versionInfo),
            "modified": graph.objects(ontology, DCTERMS.modified),
        }
        for key, values in values_by_key.items():
            entry[key] = sorted(set(entry[key]) | {str(value) for value in values})


def _content_fingerprint(documents: dict[str, dict[str, Any]]) -> str | None:
    if not documents:
        return None
    digest = hashlib.sha256()
    for uri, document in sorted(documents.items()):
        digest.update(uri.encode("utf-8"))
        digest.update(b"\0")
        digest.update(document["sha256"].encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _detect_source_version(
    metadata: dict[str, dict[str, list[str]]],
) -> tuple[str | None, str]:
    version_iris = sorted(
        {
            value
            for entry in metadata.values()
            for value in entry.get("version_iris", [])
            if value
        }
    )
    fibo_marker = "/fibo/ontology/"
    fibo_channels = set()
    for version_iri in version_iris:
        if fibo_marker not in version_iri:
            continue
        tail = version_iri.split(fibo_marker, 1)[1].strip("/")
        parts = tail.split("/")
        if len(parts) >= 2 and parts[0] in {"master", "production", "release"}:
            fibo_channels.add("/".join(parts[:2]))
    if len(fibo_channels) == 1:
        return next(iter(fibo_channels)), "owl:versionIRI"

    version_info = sorted(
        {
            value
            for entry in metadata.values()
            for value in entry.get("version_info", [])
            if value
        }
    )
    if len(version_info) == 1:
        return version_info[0], "owl:versionInfo"
    return None, "undetected"


def _build_source_provenance(
    *,
    selection: list[str],
    selection_preset: str | None,
    documents: dict[str, dict[str, Any]],
    ontology_metadata: dict[str, dict[str, list[str]]],
    source_version: str | None,
    source_commit: str | None,
) -> dict[str, Any]:
    detected_version, detected_from = _detect_source_version(ontology_metadata)
    effective_version = source_version or detected_version or "unknown"
    source_family = (
        "FIBO"
        if any("spec.edmcouncil.org/fibo/ontology" in iri for iri in selection)
        else "ontology"
    )
    relevant_metadata = {
        uri: entry
        for uri, entry in ontology_metadata.items()
        if source_family != "FIBO" or "spec.edmcouncil.org/fibo/ontology" in uri
    }
    modified_values = sorted(
        value
        for entry in relevant_metadata.values()
        for value in entry.get("modified", [])
        if value
    )
    return {
        "source_family": source_family,
        "selection_preset": selection_preset,
        "source_version": effective_version,
        "source_version_origin": "operator" if source_version else detected_from,
        "source_commit": source_commit,
        "rolling_version": effective_version in {"master/latest", "production/latest"},
        "latest_source_modified": modified_values[-1] if modified_values else None,
        "content_sha256": _content_fingerprint(documents),
        "source_document_count": len(documents),
        "source_ontology_count": len(ontology_metadata),
    }


def _persist_load_provenance(run_record: dict[str, Any]) -> None:
    source = run_record["source"]
    properties = {
        "runId": run_record["run_id"],
        "loadedAt": run_record["ended_at"],
        "status": run_record["status"],
        "sourceFamily": source["source_family"],
        "selectionPreset": source.get("selection_preset"),
        "sourceVersion": source["source_version"],
        "sourceVersionOrigin": source["source_version_origin"],
        "sourceCommit": source.get("source_commit"),
        "rollingVersion": source["rolling_version"],
        "latestSourceModified": source.get("latest_source_modified"),
        "contentSha256": source.get("content_sha256"),
        "sourceDocumentCount": source["source_document_count"],
        "sourceOntologyCount": source["source_ontology_count"],
        "loadedOntologyCount": run_record["loaded_ontology_count"],
        "rootIris": run_record["selection"]["root_iris"],
        "provenancedEntityCount": run_record.get("hybrid_provenance", {}).get(
            "entity_count"
        ),
        "provenancedRelationshipCount": run_record.get("hybrid_provenance", {}).get(
            "relationship_count"
        ),
    }
    properties = {key: value for key, value in properties.items() if value is not None}
    semanticdb.execute_cypher(
        """
        MERGE (load:Onto2AILoadProvenance {runId: $run_id})
        SET load += $properties
        RETURN load.runId AS run_id
        """,
        {"run_id": run_record["run_id"], "properties": properties},
        name="persist_ontology_load_provenance",
    )


def _batches(rows: list[dict[str, Any]], size: int = 1000):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def _persist_hybrid_provenance(
    source_documents: dict[str, dict[str, Any]],
    entity_provenance: dict[str, dict[str, set[str]]],
    relationship_provenance: dict[tuple[str, str, str], set[str]],
) -> dict[str, int]:
    document_rows = [
        {
            "uri": uri,
            "localPath": document.get("local_path"),
            "fileName": Path(document.get("local_path", uri)).name,
            "sha256": document["sha256"],
            "byteCount": document["byte_count"],
            "ontologyIris": document.get("ontology_iris", []),
        }
        for uri, document in sorted(source_documents.items())
    ]
    entity_rows = []
    for uri, entry in sorted(entity_provenance.items()):
        source_docs = sorted(entry["source_documents"])
        defined_in = sorted(entry["defined_in"])
        entity_rows.append(
            {
                "uri": uri,
                "sourceDocuments": source_docs,
                "definedIn": defined_in,
                "extendedBy": sorted(set(source_docs) - set(defined_in)),
            }
        )
    relationship_rows = [
        {
            "subject": subject,
            "type": relationship_type,
            "object": obj,
            "sourceDocuments": sorted(documents),
        }
        for (subject, relationship_type, obj), documents in sorted(
            relationship_provenance.items()
        )
    ]

    for batch in _batches(document_rows):
        semanticdb.execute_cypher(
            """
            UNWIND $rows AS row
            MERGE (document:OntologySourceDocument {uri: row.uri})
            SET document.localPath = row.localPath,
                document.fileName = row.fileName,
                document.sha256 = row.sha256,
                document.byteCount = row.byteCount,
                document.ontologyIris = row.ontologyIris
            RETURN count(document) AS updated
            """,
            {"rows": batch},
            name="persist_source_documents",
        )

    for batch in _batches(entity_rows):
        semanticdb.execute_cypher(
            """
            UNWIND $rows AS row
            MATCH (entity:Resource {uri: row.uri})
            SET entity.sourceDocuments = row.sourceDocuments,
                entity.definedIn = row.definedIn,
                entity.extendedBy = row.extendedBy
            RETURN count(entity) AS updated
            """,
            {"rows": batch},
            name="persist_entity_source_provenance",
        )

    for batch in _batches(relationship_rows):
        semanticdb.execute_cypher(
            """
            UNWIND $rows AS row
            MATCH (subject:Resource {uri: row.subject})-[relationship]->
                  (object:Resource {uri: row.object})
            WHERE type(relationship) = row.type
            SET relationship.sourceDocuments = row.sourceDocuments
            RETURN count(relationship) AS updated
            """,
            {"rows": batch},
            name="persist_relationship_source_provenance",
        )

    return {
        "document_count": len(document_rows),
        "entity_count": len(entity_rows),
        "relationship_count": len(relationship_rows),
    }


def load_ontology_with_imports(
    graph: Graph,
    uri: str,
    *,
    format: str | None = None,
    imported_set: set[str] | None = None,
    processed_set: set[str] | None = None,
    failed_uris: list[dict[str, str]] | None = None,
    source_documents: dict[str, dict[str, Any]] | None = None,
    entity_provenance: dict[str, dict[str, set[str]]] | None = None,
    relationship_provenance: dict[tuple[str, str, str], set[str]] | None = None,
    local_files_only: bool = False,
) -> None:
    """Load an ontology and recursively load owl:imports."""
    loaded_imports = imported_set if imported_set is not None else imported_onto_set
    processed_imports = processed_set if processed_set is not None else loaded_imports
    uri_str = str(uri)

    if uri_str in processed_imports:
        return

    logger.info("Loading ontology %s", uri_str)
    processed_imports.add(uri_str)

    try:
        rdf_data = get_rdf_data(uri_str, local_only=local_files_only)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to fetch RDF data for %s: %s", uri_str, exc)
        if failed_uris is not None:
            fetch_error = {"uri": uri_str, "stage": "fetch", "error": str(exc)}
            if local_files_only:
                fetch_error["local_file_path"] = url_to_filepath(uri_str)
            failed_uris.append(fetch_error)
        return

    formats_to_try = [format] if format else [None, "application/rdf+xml", "xml", "turtle", "n3", "json-ld"]

    parse_error: Exception | None = None
    document_graph: Graph | None = None
    for fmt in formats_to_try:
        candidate_graph = Graph()
        try:
            if fmt is None:
                candidate_graph.parse(data=rdf_data)
            else:
                candidate_graph.parse(data=rdf_data, format=fmt)
            document_graph = candidate_graph
            parse_error = None
            break
        except Exception as exc:  # noqa: BLE001
            parse_error = exc

    if parse_error is not None:
        logger.warning("Failed to parse ontology %s: %s", uri_str, parse_error)
        if failed_uris is not None:
            failed_uris.append({"uri": uri_str, "stage": "parse", "error": str(parse_error)})
        return

    assert document_graph is not None
    _record_source_document(source_documents, uri_str, rdf_data, document_graph)
    _record_document_provenance(
        document_graph,
        uri_str,
        entity_provenance,
        relationship_provenance,
    )
    for triple in document_graph:
        graph.add(triple)
    loaded_imports.add(uri_str)

    for _, _, imported_uri in document_graph.triples((None, OWL.imports, None)):
        load_ontology_with_imports(
            graph,
            str(imported_uri),
            format=format,
            imported_set=loaded_imports,
            processed_set=processed_imports,
            failed_uris=failed_uris,
            source_documents=source_documents,
            entity_provenance=entity_provenance,
            relationship_provenance=relationship_provenance,
            local_files_only=local_files_only,
        )


def discover_and_load_parts(
    graph: Graph,
    root_uri: str,
    *,
    format: str | None = None,
    imported_set: set[str] | None = None,
    processed_set: set[str] | None = None,
    failed_uris: list[dict[str, str]] | None = None,
    source_documents: dict[str, dict[str, Any]] | None = None,
    entity_provenance: dict[str, dict[str, set[str]]] | None = None,
    relationship_provenance: dict[tuple[str, str, str], set[str]] | None = None,
    local_files_only: bool = False,
) -> None:
    """Load ontology and recursively discover all dcterms:hasPart ontologies."""
    loaded_imports = imported_set if imported_set is not None else imported_onto_set
    processed_imports = processed_set if processed_set is not None else loaded_imports

    logger.info("Starting part discovery from %s", root_uri)
    load_ontology_with_imports(
        graph,
        root_uri,
        format=format,
        imported_set=loaded_imports,
        processed_set=processed_imports,
        failed_uris=failed_uris,
        source_documents=source_documents,
        entity_provenance=entity_provenance,
        relationship_provenance=relationship_provenance,
        local_files_only=local_files_only,
    )

    new_parts_found = True
    while new_parts_found:
        new_parts_found = False
        parts_to_load: set[str] = set()

        for _, _, part in graph.triples((None, DCTERMS.hasPart, None)):
            part_uri = str(part)
            if part_uri not in processed_imports:
                parts_to_load.add(part_uri)

        if parts_to_load:
            logger.info("Discovered %d ontology part(s)", len(parts_to_load))
            new_parts_found = True
            for part_uri in parts_to_load:
                load_ontology_with_imports(
                    graph,
                    part_uri,
                    format=format,
                    imported_set=loaded_imports,
                    processed_set=processed_imports,
                    failed_uris=failed_uris,
                    source_documents=source_documents,
                    entity_provenance=entity_provenance,
                    relationship_provenance=relationship_provenance,
                    local_files_only=local_files_only,
                )


def _neo4j_compatible_triples(graph: Graph):
    """Yield triples representable by rdflib-neo4j's RDF-to-LPG mapping."""
    for subject, predicate, obj in graph:
        if predicate == RDF.type and not isinstance(obj, URIRef):
            logger.warning(
                "Skipping rdf:type assertion with anonymous or non-URI object for %s: %s",
                subject,
                obj,
            )
            continue
        yield subject, predicate, obj


def load_neo4j_db(
    onto_uri: str,
    format: str,
    *,
    discover: bool = False,
    imported_set: set[str] | None = None,
    processed_set: set[str] | None = None,
    failed_uris: list[dict[str, str]] | None = None,
    source_documents: dict[str, dict[str, Any]] | None = None,
    ontology_metadata: dict[str, dict[str, list[str]]] | None = None,
    entity_provenance: dict[str, dict[str, set[str]]] | None = None,
    relationship_provenance: dict[tuple[str, str, str], set[str]] | None = None,
    local_files_only: bool = False,
) -> None:
    """Load one ontology URI (plus imports/parts) into Neo4j RDF store."""
    discovery_graph = Graph()
    if discover:
        discover_and_load_parts(
            discovery_graph,
            onto_uri,
            format=format,
            imported_set=imported_set,
            processed_set=processed_set,
            failed_uris=failed_uris,
            source_documents=source_documents,
            entity_provenance=entity_provenance,
            relationship_provenance=relationship_provenance,
            local_files_only=local_files_only,
        )
    else:
        load_ontology_with_imports(
            discovery_graph,
            onto_uri,
            format=format,
            imported_set=imported_set,
            processed_set=processed_set,
            failed_uris=failed_uris,
            source_documents=source_documents,
            entity_provenance=entity_provenance,
            relationship_provenance=relationship_provenance,
            local_files_only=local_files_only,
        )

    if failed_uris and any(failed_uri.get("uri") == onto_uri for failed_uri in failed_uris):
        logger.warning("Skipping Neo4j write because root ontology failed: %s", onto_uri)
        return

    if len(discovery_graph) == 0:
        logger.warning("Skipping Neo4j write because no triples were loaded for: %s", onto_uri)
        return

    _record_ontology_metadata(discovery_graph, ontology_metadata)

    neo4j_rdf_graph = Graph(store=Neo4jStore(config=_build_store_config()))
    for triple in _neo4j_compatible_triples(discovery_graph):
        neo4j_rdf_graph.add(triple)
    neo4j_rdf_graph.close(True)


def load_neo4j_db_ext(sparQl: str, in_mem_graph: Graph, neo4j_graph: Graph) -> None:
    """Execute a SPARQL query over in-memory graph and write matching triples to Neo4j graph."""
    query = prepareQuery(sparQl, initNs=dict(in_mem_graph.namespaces()))
    logger.info("RDF query prepared", extra={"op": "sparql_prepare", "query": sparQl})

    for row in in_mem_graph.query(query):
        clz = row.clz
        type_class = row.datatype
        prop = row.property
        neo4j_graph.add((clz, prop, type_class))
        logger.info(
            "Datatype property discovered - %s",
            str(prop),
            extra={
                "op": "sparql_extract_datatype_property",
                "subject": str(clz),
                "predicate": str(prop),
                "datatype": str(type_class),
            },
        )


def execute_loader_run(
    *,
    selection: list[str],
    rdf_format: str,
    discover_mode: bool,
    do_reset: bool,
    do_materialize: bool,
    do_cleanup: bool,
    history_path: Path,
    reloaded_from_run_id: str | None = None,
    local_files_only: bool = False,
    selection_preset: str | None = None,
    source_version: str | None = None,
    source_commit: str | None = None,
) -> dict[str, Any]:
    """Run ontology loader and persist a detailed history record."""
    neo4j_model = get_neo4j_model_config()
    imported_onto_set.clear()
    loaded_uris: set[str] = set()
    processed_uris: set[str] = set()
    failed_uris: list[dict[str, str]] = []
    source_documents: dict[str, dict[str, Any]] = {}
    ontology_metadata: dict[str, dict[str, list[str]]] = {}
    entity_provenance: dict[str, dict[str, set[str]]] = {}
    relationship_provenance: dict[tuple[str, str, str], set[str]] = {}

    run_id = uuid4().hex[:12]
    started_at = _utc_now()
    started_perf = time.perf_counter()

    phase_timings: dict[str, float] = {
        "reset_seconds": 0.0,
        "load_seconds": 0.0,
        "post_load_seconds": 0.0,
    }

    run_record: dict[str, Any] = {
        "run_id": run_id,
        "started_at": _iso(started_at),
        "status": "running",
        "selection": {
            "root_iris": selection,
            "discover": discover_mode,
            "rdf_format": rdf_format,
        },
        "destination": {
            "neo4j_uri": neo4j_model.url,
            "database": neo4j_model.database,
            "username": neo4j_model.username,
        },
        "actions": {
            "reset_database": do_reset,
            "materialize_properties": do_materialize,
            "cleanup_duplicate_relationships": do_cleanup,
            "local_files_only": local_files_only,
        },
    }
    if reloaded_from_run_id:
        run_record["reloaded_from_run_id"] = reloaded_from_run_id

    try:
        if do_reset:
            t0 = time.perf_counter()
            logger.info("Resetting Neo4j database %s", neo4j_model.database)
            reset_neo4j_db()
            phase_timings["reset_seconds"] = round(time.perf_counter() - t0, 3)

        t1 = time.perf_counter()
        for uri in selection:
            load_neo4j_db(
                uri,
                rdf_format,
                discover=discover_mode,
                imported_set=loaded_uris,
                processed_set=processed_uris,
                failed_uris=failed_uris,
                source_documents=source_documents,
                ontology_metadata=ontology_metadata,
                entity_provenance=entity_provenance,
                relationship_provenance=relationship_provenance,
                local_files_only=local_files_only,
            )
        phase_timings["load_seconds"] = round(time.perf_counter() - t1, 3)

        failed_root_iris = sorted(
            {
                failed_uri["uri"]
                for failed_uri in failed_uris
                if failed_uri.get("uri") in selection
            }
        )
        if failed_root_iris:
            raise RuntimeError(
                "Failed to load root ontology IRI(s): " + ", ".join(failed_root_iris)
            )

        t2 = time.perf_counter()
        run_record["hybrid_provenance"] = _persist_hybrid_provenance(
            source_documents,
            entity_provenance,
            relationship_provenance,
        )
        if do_materialize:
            materialize_properties(semanticdb, "owl__ObjectProperty")
            materialize_properties(semanticdb, "owl__DatatypeProperty")
        if do_cleanup:
            cleanup_duplicate_relationships(semanticdb)
        phase_timings["post_load_seconds"] = round(time.perf_counter() - t2, 3)

        run_record["status"] = "partial_success" if failed_uris else "success"
    except Exception as exc:  # noqa: BLE001
        run_record["status"] = "failed"
        run_record["error"] = str(exc)
        logger.exception("Ontology load run failed")
        raise
    finally:
        ended_at = _utc_now()
        total_seconds = round(time.perf_counter() - started_perf, 3)

        run_record["ended_at"] = _iso(ended_at)
        run_record["duration_seconds"] = total_seconds
        run_record["phase_timings"] = phase_timings
        run_record["loaded_ontology_iris"] = sorted(loaded_uris)
        run_record["loaded_ontology_count"] = len(loaded_uris)
        run_record["processed_ontology_iris"] = sorted(processed_uris)
        run_record["processed_ontology_count"] = len(processed_uris)
        run_record["failed_ontology_uris"] = failed_uris
        run_record["failed_ontology_count"] = len(failed_uris)

        run_record["source"] = _build_source_provenance(
            selection=selection,
            selection_preset=selection_preset,
            documents=source_documents,
            ontology_metadata=ontology_metadata,
            source_version=source_version,
            source_commit=source_commit,
        )

        if run_record["status"] in {"success", "partial_success"}:
            try:
                _persist_load_provenance(run_record)
            except Exception as exc:  # noqa: BLE001
                run_record["status"] = "failed"
                run_record["error"] = f"Failed to persist load provenance: {exc}"
                logger.exception("Failed to persist ontology load provenance")
                _append_history(history_path, run_record)
                raise

        _append_history(history_path, run_record)

    return run_record


def _print_load_summary(run: dict[str, Any], history_path: Path) -> None:
    print("\n=== Ontology Load Summary ===")
    print(f"Run ID: {run.get('run_id')}")
    print(f"Status: {run.get('status')}")

    dest = run.get("destination", {})
    print(
        "Destination: "
        f"{dest.get('database', 'unknown')} @ {dest.get('neo4j_uri', 'unknown')} "
        f"(user={dest.get('username', 'unknown')})"
    )

    print(f"Started: {run.get('started_at')}")
    print(f"Ended: {run.get('ended_at')}")
    print(f"Duration (seconds): {run.get('duration_seconds')}")

    timing = run.get("phase_timings", {})
    print(
        "Phase timings (seconds): "
        f"reset={timing.get('reset_seconds', 0.0)}, "
        f"load={timing.get('load_seconds', 0.0)}, "
        f"post_load={timing.get('post_load_seconds', 0.0)}"
    )

    print(f"Loaded ontology IRIs: {run.get('loaded_ontology_count', 0)}")
    print(f"Failed ontology IRIs: {run.get('failed_ontology_count', 0)}")
    source = run.get("source", {})
    print(
        "Source: "
        f"{source.get('source_family', 'unknown')} "
        f"version={source.get('source_version', 'unknown')} "
        f"commit={source.get('source_commit') or 'not recorded'}"
    )
    print(f"Source content SHA-256: {source.get('content_sha256') or 'not available'}")
    print(f"History file: {history_path}")


def _print_run_detail(run: dict[str, Any], *, include_iris: bool) -> None:
    print(f"Run ID: {run.get('run_id')}")
    print(f"Status: {run.get('status')}")
    print(f"Started: {run.get('started_at')}")
    print(f"Ended: {run.get('ended_at')}")
    print(f"Duration (seconds): {run.get('duration_seconds')}")

    selection = run.get("selection", {})
    print(
        "Selection: "
        f"discover={selection.get('discover')}, "
        f"format={selection.get('rdf_format')}, "
        f"roots={len(selection.get('root_iris', []))}"
    )

    dest = run.get("destination", {})
    print(
        "Destination: "
        f"{dest.get('database', 'unknown')} @ {dest.get('neo4j_uri', 'unknown')}"
    )

    print(f"Loaded ontology count: {run.get('loaded_ontology_count', 0)}")
    print(f"Failed ontology count: {run.get('failed_ontology_count', 0)}")
    source = run.get("source", {})
    print(
        "Source provenance: "
        f"family={source.get('source_family', 'unknown')}, "
        f"version={source.get('source_version', 'unknown')}, "
        f"commit={source.get('source_commit') or 'not recorded'}, "
        f"content_sha256={source.get('content_sha256') or 'not available'}"
    )

    if include_iris:
        print("Loaded ontology IRIs:")
        for iri in run.get("loaded_ontology_iris", []):
            print(f"- {iri}")


def _cmd_history(history_path: Path, run_id: str | None, limit: int, include_iris: bool) -> int:
    history = _read_history(history_path)
    runs = history.get("runs", [])

    if run_id:
        run = _find_history_run(history, run_id)
        if not run:
            print(f"Run ID not found: {run_id}")
            return 1
        _print_run_detail(run, include_iris=include_iris)
        return 0

    if not runs:
        print(f"No loader history found in {history_path}")
        return 0

    print(f"History file: {history_path}")
    print(f"Total runs: {len(runs)}")
    print("Recent runs:")

    recent_runs = list(reversed(runs[-limit:]))
    for run in recent_runs:
        dest = run.get("destination", {})
        print(
            f"- {run.get('run_id')} | status={run.get('status')} "
            f"| loaded={run.get('loaded_ontology_count', 0)} "
            f"| duration={run.get('duration_seconds', 0)}s "
            f"| db={dest.get('database', 'unknown')} "
            f"| started={run.get('started_at')}"
        )
    return 0


def _cmd_reload(
    history_path: Path,
    run_id: str,
    source: str,
    do_reset: bool | None,
    do_materialize: bool | None,
    do_cleanup: bool | None,
    local_files_only: bool,
) -> int:
    history = _read_history(history_path)
    prior_run = _find_history_run(history, run_id)
    if not prior_run:
        print(f"Run ID not found: {run_id}")
        return 1

    if source == "loaded":
        selection = prior_run.get("loaded_ontology_iris", [])
        discover_mode = False
    else:
        selection = prior_run.get("selection", {}).get("root_iris", [])
        discover_mode = bool(prior_run.get("selection", {}).get("discover", True))

    if not selection:
        print(f"No ontology IRIs available to reload for run {run_id}")
        return 1

    prior_selection = prior_run.get("selection", {})
    rdf_format = prior_selection.get("rdf_format", DEFAULT_RDF_FORMAT)

    actions = prior_run.get("actions", {})
    effective_reset = actions.get("reset_database", True) if do_reset is None else do_reset
    effective_materialize = actions.get("materialize_properties", True) if do_materialize is None else do_materialize
    effective_cleanup = actions.get("cleanup_duplicate_relationships", True) if do_cleanup is None else do_cleanup
    effective_local_only = bool(actions.get("local_files_only", False)) or local_files_only

    run = execute_loader_run(
        selection=selection,
        rdf_format=rdf_format,
        discover_mode=discover_mode,
        do_reset=effective_reset,
        do_materialize=effective_materialize,
        do_cleanup=effective_cleanup,
        history_path=history_path,
        reloaded_from_run_id=run_id,
        local_files_only=effective_local_only,
        selection_preset=prior_run.get("source", {}).get("selection_preset"),
        source_version=prior_run.get("source", {}).get("source_version"),
        source_commit=prior_run.get("source", {}).get("source_commit"),
    )
    _print_load_summary(run, history_path)
    return 0


def _bool_override_group(parser: argparse.ArgumentParser, flag: str, default: bool) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(f"--{flag}", dest=flag, action="store_true", help=f"Enable {flag.replace('_', ' ')}")
    group.add_argument(f"--no-{flag.replace('_', '-')}", dest=flag, action="store_false", help=f"Disable {flag.replace('_', ' ')}")
    parser.set_defaults(**{flag: default})


def _optional_bool_override_group(parser: argparse.ArgumentParser, flag: str) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(f"--{flag}", dest=flag, action="store_true", help=f"Enable {flag.replace('_', ' ')}")
    group.add_argument(f"--no-{flag.replace('_', '-')}", dest=flag, action="store_false", help=f"Disable {flag.replace('_', ' ')}")
    parser.set_defaults(**{flag: None})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Load and materialize ontologies into Neo4j with persistent run history.",
    )
    subparsers = parser.add_subparsers(dest="command")

    load_parser = subparsers.add_parser("load", help="Load ontologies into Neo4j")
    load_parser.add_argument(
        "--preset",
        choices=sorted(_SELECTION_PRESETS.keys()),
        default=None,
        help="Predefined ontology selection. Use 'default-domains' for the FND+BE+BP+FBC FIBO slice.",
    )
    load_parser.add_argument(
        "--uri",
        action="append",
        default=None,
        help="Ontology IRI to load (repeatable). Overrides --preset when provided.",
    )
    load_parser.add_argument(
        "--format",
        dest="rdf_format",
        default=DEFAULT_RDF_FORMAT,
        help=f"RDF format hint (default: {DEFAULT_RDF_FORMAT})",
    )
    _bool_override_group(load_parser, "discover", True)
    _bool_override_group(load_parser, "reset", True)
    _bool_override_group(load_parser, "materialize", True)
    _bool_override_group(load_parser, "cleanup", True)
    load_parser.add_argument(
        "--history-path",
        default=None,
        help=f"Path to history JSON (default: {_DEFAULT_HISTORY_PATH})",
    )
    load_parser.add_argument(
        "--print-loaded-iris",
        action="store_true",
        help="Print all loaded ontology IRIs after the run.",
    )
    load_parser.add_argument(
        "--local-files-only",
        action="store_true",
        help="Load using local ontology files only (never fetch from the internet).",
    )
    load_parser.add_argument(
        "--source-version",
        default=None,
        help=(
            "Immutable upstream release or snapshot identifier. When omitted, "
            "the loader detects a version channel from RDF metadata."
        ),
    )
    load_parser.add_argument(
        "--source-commit",
        default=None,
        help="Upstream source commit hash associated with the ontology content.",
    )

    history_parser = subparsers.add_parser("history", help="Show load history and loaded ontology IRIs")
    history_parser.add_argument("--history-path", default=None, help="Path to history JSON")
    history_parser.add_argument("--run-id", default=None, help="Show details for one run ID")
    history_parser.add_argument("--limit", type=int, default=20, help="Number of recent runs to list")
    history_parser.add_argument(
        "--include-iris",
        action="store_true",
        help="When using --run-id, include the full loaded ontology IRI list.",
    )

    reload_parser = subparsers.add_parser("reload", help="Reload ontologies from a prior run")
    reload_parser.add_argument("--history-path", default=None, help="Path to history JSON")
    reload_parser.add_argument("--run-id", required=True, help="Run ID to replay")
    reload_parser.add_argument(
        "--source",
        choices=["loaded", "roots"],
        default="loaded",
        help="Replay source: exact loaded IRI list or original root selection.",
    )
    reload_parser.add_argument(
        "--local-files-only",
        action="store_true",
        help="Reload using local ontology files only (never fetch from the internet).",
    )
    _optional_bool_override_group(reload_parser, "reset")
    _optional_bool_override_group(reload_parser, "materialize")
    _optional_bool_override_group(reload_parser, "cleanup")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 2

    command = args.command
    history_path = _resolve_history_path(getattr(args, "history_path", None))

    if command == "history":
        return _cmd_history(
            history_path=history_path,
            run_id=args.run_id,
            limit=args.limit,
            include_iris=args.include_iris,
        )

    if command == "reload":
        return _cmd_reload(
            history_path=history_path,
            run_id=args.run_id,
            source=args.source,
            do_reset=args.reset,
            do_materialize=args.materialize,
            do_cleanup=args.cleanup,
            local_files_only=args.local_files_only,
        )

    preset = getattr(args, "preset", None)
    uris = getattr(args, "uri", None)
    rdf_format = getattr(args, "rdf_format", DEFAULT_RDF_FORMAT)
    discover = getattr(args, "discover", True)
    do_reset = getattr(args, "reset", True)
    do_materialize = getattr(args, "materialize", True)
    do_cleanup = getattr(args, "cleanup", True)
    print_loaded_iris = getattr(args, "print_loaded_iris", False)
    local_files_only = getattr(args, "local_files_only", False)
    source_version = getattr(args, "source_version", None)
    source_commit = getattr(args, "source_commit", None)

    selection = _resolve_selection(preset, uris)

    run = execute_loader_run(
        selection=selection,
        rdf_format=rdf_format,
        discover_mode=discover,
        do_reset=do_reset,
        do_materialize=do_materialize,
        do_cleanup=do_cleanup,
        history_path=history_path,
        local_files_only=local_files_only,
        selection_preset=preset if not uris else None,
        source_version=source_version,
        source_commit=source_commit,
    )
    _print_load_summary(run, history_path)

    if print_loaded_iris:
        print("Loaded ontology IRIs:")
        for iri in run.get("loaded_ontology_iris", []):
            print(f"- {iri}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
