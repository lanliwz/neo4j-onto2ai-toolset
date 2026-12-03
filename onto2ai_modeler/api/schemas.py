"""
Schema API endpoints for the Onto2AI Modeler.
"""
import os
import logging
import json
import re
from typing import List, Optional, Dict, Any
from functools import lru_cache
from pathlib import Path
from fastapi import APIRouter, HTTPException
from neo4j import GraphDatabase
import yaml

from .models import (
    ClassInfo, ClassSchema, RelationshipInfo,
    ChatRequest, ChatResponse, GraphData,
    CypherRequest, CypherResponse,
    ClassUpdateRequest, LLMStatus, LLMUpdateRequest,
    SourceExtractRequest
)

router = APIRouter(tags=["schemas"])
logger = logging.getLogger("onto2ai-engineer")

DEFAULT_MODELER_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
MODELER_CONFIG_PATH_ENV = "ONTO2AI_MODELER_CONFIG"
DEFAULT_LLM = "gpt-5.4-mini"
DEFAULT_ONTO2AI_MCP_URL = "http://127.0.0.1:8082/sse"

# Onto2AI MCP Client (Lazy Initialization)
from neo4j_onto2ai_toolset.onto2ai_client import Onto2AIClient
_onto2ai_client = None

async def get_onto2ai_client():
    global _onto2ai_client, _current_llm
    if _current_llm is None:
        _current_llm = _resolve_current_llm()
        
    if _onto2ai_client is None:
        _onto2ai_client = Onto2AIClient(model_name=_current_llm)
        await _onto2ai_client.connect()
    return _onto2ai_client


def _decode_mcp_content_items(content_items: list[Any]) -> Any:
    chunks = []
    for item in content_items:
        text = getattr(item, "text", None)
        chunks.append(text if text is not None else str(item))

    parsed = []
    for chunk in chunks:
        value = chunk.strip()
        if not value:
            continue
        try:
            parsed.append(json.loads(value))
        except json.JSONDecodeError:
            parsed.append(value)

    if len(parsed) == 1:
        return parsed[0]
    if parsed and all(isinstance(item, dict) for item in parsed):
        return parsed
    return "\n".join(str(item) for item in parsed)


async def call_onto2ai_mcp_tool(tool_name: str, arguments: Dict[str, Any]) -> Any:
    """Call the shared Onto2AI MCP server used by agents, CLI, and Modeler."""
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    mcp_url = os.getenv("ONTO2AI_MCP_URL", DEFAULT_ONTO2AI_MCP_URL)
    try:
        async with sse_client(mcp_url, timeout=5, sse_read_timeout=30) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
                return _decode_mcp_content_items(result.content)
    except Exception as exc:
        logger.error("Onto2AI MCP call failed for %s: %s", tool_name, exc)
        raise HTTPException(
            status_code=503,
            detail=(
                f"Onto2AI MCP tool `{tool_name}` is unavailable. "
                f"Start the MCP server or set ONTO2AI_MCP_URL. Detail: {exc}"
            ),
        ) from exc

# Lazy database connection
_db_connection = None

# LLM State
_current_llm = None  # Lazy init in get_llm_status/get_onto2ai_client


def _load_modeler_config() -> dict[str, Any]:
    config_path = Path(
        os.getenv(MODELER_CONFIG_PATH_ENV)
        or os.getenv("ONTO2AI_MODELLER_CONFIG")
        or DEFAULT_MODELER_CONFIG_PATH
    )
    if not config_path.exists():
        logger.warning("Modeler config file not found: %s", config_path)
        return {}

    with config_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        logger.warning("Modeler config file must contain a mapping: %s", config_path)
        return {}
    return data


def _get_llm_config() -> dict[str, Any]:
    llm_config = _load_modeler_config().get("llm", {})
    if not isinstance(llm_config, dict):
        logger.warning("Modeler config 'llm' section must contain a mapping")
        return {}
    return llm_config


def _configured_available_llms() -> list[str]:
    available = _get_llm_config().get("available", [])
    if isinstance(available, str):
        available = [available]
    if not isinstance(available, list):
        logger.warning("Modeler config 'llm.available' must be a list")
        available = []

    seen = set()
    models = []
    for model in available:
        model_name = str(model).strip()
        if model_name and model_name not in seen:
            seen.add(model_name)
            models.append(model_name)
    return models or [DEFAULT_LLM]


def _configured_default_llm() -> str:
    default_llm = _get_llm_config().get("default")
    if default_llm:
        return str(default_llm).strip()
    available = _configured_available_llms()
    return available[0] if available else DEFAULT_LLM


def _resolve_current_llm() -> str:
    return os.getenv("LLM_MODEL_NAME") or os.getenv("GPT_MODEL_NAME") or _configured_default_llm()


def _available_llms_with_current(current_llm: str) -> list[str]:
    available = _configured_available_llms()
    if current_llm not in available:
        available.append(current_llm)
    return available


def _llm_provider_for_model(model_name: str) -> str:
    return "Gemini" if "gemini" in model_name.lower() else "OpenAI"


def _api_key_name_for_model(model_name: str) -> str:
    return "GOOGLE_API_KEY" if "gemini" in model_name.lower() else "OPENAI_API_KEY"


def _format_llm_error_message(exc: Exception, model_name: str) -> str:
    error_text = str(exc).strip()
    normalized = error_text.lower()
    provider = _llm_provider_for_model(model_name)
    api_key = _api_key_name_for_model(model_name)

    if any(token in normalized for token in ("api key", "apikey", "authentication", "unauthorized", "401", "invalid_api_key")):
        return (
            f"I could not connect to {provider} for model `{model_name}` because the API key is missing or invalid. "
            f"Set `{api_key}` for this deployment, then retry. If you intended to use a different model, choose it from the model selector."
        )

    if any(token in normalized for token in ("model_not_found", "does not exist", "not found", "unsupported model", "unknown model")):
        return (
            f"The selected model `{model_name}` is not available to this deployment. "
            "Pick another model from the selector or update `ONTO2AI_MODELER_CONFIG` so the list only contains models enabled for your account."
        )

    if any(token in normalized for token in ("quota", "insufficient_quota", "billing", "payment")):
        return (
            f"{provider} rejected the request for `{model_name}` because the account quota or billing state needs attention. "
            "Check the provider account, or switch to another configured model."
        )

    if any(token in normalized for token in ("rate limit", "rate_limit", "429")):
        return (
            f"{provider} rejected the request for `{model_name}` because the deployment is rate limited. "
            "Wait a moment and retry, or switch to another configured model."
        )

    if any(token in normalized for token in ("timeout", "timed out", "connection", "connect", "dns", "network")):
        return (
            f"The request to {provider} for `{model_name}` did not complete because of a network or timeout problem. "
            "Check connectivity from the deployment host and retry."
        )

    detail = f" Provider error: {error_text}" if error_text else ""
    return (
        f"The selected model `{model_name}` failed before returning an answer. "
        "Check the deployment model configuration, provider credentials, and server logs before retrying."
        f"{detail}"
    )


def _map_pydantic_attr_type(raw_type: Any) -> str:
    value = str(raw_type or "str").strip()
    if "|" in value:
        return " | ".join(
            _map_pydantic_attr_type(part.strip())
            for part in value.split("|")
            if part.strip()
        )
    norm = value.lower().replace(" ", "").replace("_", "")
    if norm.startswith("xsd:"):
        norm = norm[4:]
    if "xmlschema#" in norm:
        norm = norm.split("xmlschema#", 1)[1]
    elif "xmlschema/" in norm:
        norm = norm.rsplit("/", 1)[-1]

    primitive_map = {
        "string": "str",
        "str": "str",
        "integer": "int",
        "int": "int",
        "decimal": "Decimal",
        "float": "float",
        "double": "float",
        "number": "float",
        "boolean": "bool",
        "bool": "bool",
        "date": "date",
        "datetime": "datetime",
        "timestamp": "datetime",
    }
    if norm in primitive_map:
        return primitive_map[norm]

    tokens = [
        token
        for token in re.split(r"[^A-Za-z0-9]+", value)
        if token
    ]
    return "".join(token[:1].upper() + token[1:] for token in tokens) or "str"


def _format_pydantic_field_suffix(attr: Dict[str, Any]) -> str:
    py_type = _map_pydantic_attr_type(attr.get("type"))
    cardinality = str(attr.get("cardinality") or "0..1").strip()
    unique = bool(attr.get("unique"))
    unique_arg = ', json_schema_extra={"unique": True}' if unique else ""

    if cardinality == "1":
        return f": {py_type} = Field(...{unique_arg})"
    if cardinality == "1..*":
        return f": List[{py_type}] = Field(default_factory=list, min_length=1{unique_arg})"
    if cardinality == "0..*":
        return f": List[{py_type}] = Field(default_factory=list{unique_arg})"
    return f": Optional[{py_type}] = Field(default=None{unique_arg})"

def get_db():
    """Get or create the staging database connection."""
    global _db_connection
    if _db_connection is None:
        uri = os.getenv("NEO4J_MODEL_DB_URL", "bolt://localhost:7687")
        user = os.getenv("NEO4J_MODEL_DB_USERNAME", "neo4j")
        password = os.getenv("NEO4J_MODEL_DB_PASSWORD", "")
        database = os.getenv("NEO4J_STAGING_DB_NAME", "stagingdb")
        
        _db_connection = Neo4jDatabaseSimple(uri, user, password, database)
        logger.info(f"Connected to staging database: {database}")
    return _db_connection


class Neo4jDatabaseSimple:
    """Simple Neo4j database wrapper for the API."""
    
    def __init__(self, uri, user, password, database):
        self._driver = GraphDatabase.driver(uri, auth=(user, password))
        self._database = database
    
    def execute_cypher(self, query, params=None, name=None):
        """Execute a Cypher query with pretty logging."""
        query_name = name or "unnamed_query"
        
        # Create executable query by substituting parameters
        executable_query = query.strip()
        if params:
            for key, value in params.items():
                if isinstance(value, str):
                    executable_query = executable_query.replace(f"${key}", f"'{value}'")
                else:
                    executable_query = executable_query.replace(f"${key}", str(value))
        
        # Pretty format the log output
        separator = "─" * 70
        print(f"\n┌{separator}┐")
        print(f"│ 🔍 CYPHER QUERY: {query_name}")
        print(f"├{separator}┤")
        print(f"│ 📋 Copy-paste ready query for Neo4j Browser:")
        print(f"└{separator}┘")
        print()
        print(executable_query)
        print()
        
        with self._driver.session(database=self._database) as session:
            result = session.run(query, params or {})
            records = [self._serialize_record(record) for record in result]
            
            # Log result count
            print(f"✅ Returned {len(records)} record(s)")
            print(f"{'─' * 70}\n")
            
            return records
    
    def _serialize_record(self, record):
        """Convert a Neo4j record to a JSON-serializable dict."""
        from neo4j.graph import Node, Relationship, Path
        
        def serialize_value(val):
            if val is None:
                return None
            elif isinstance(val, Node):
                # Convert Node to dict with labels and properties
                return {
                    "_type": "node",
                    "_id": val.element_id,
                    "_labels": list(val.labels),
                    **dict(val)
                }
            elif isinstance(val, Relationship):
                # Convert Relationship to dict
                # Try multiple ways to get start/end node IDs for different driver versions
                start_node = getattr(val, "start_node", None)
                end_node = getattr(val, "end_node", None)
                
                # Fallback to .nodes tuple if properties are missing
                if (not start_node or not end_node) and hasattr(val, "nodes") and len(val.nodes) >= 2:
                    start_node = val.nodes[0]
                    end_node = val.nodes[1]
                
                start_id = getattr(start_node, "element_id", None) or getattr(start_node, "id", None)
                end_id = getattr(end_node, "element_id", None) or getattr(end_node, "id", None)
                
                return {
                    "_type": "relationship",
                    "_id": getattr(val, "element_id", None) or getattr(val, "id", None),
                    "_rel_type": getattr(val, "type", "relates_to"),
                    "_start": start_id,
                    "_end": end_id,
                    **dict(val)
                }
            elif isinstance(val, Path):
                # Convert Path to dict
                return {
                    "_type": "path",
                    "nodes": [serialize_value(n) for n in val.nodes],
                    "relationships": [serialize_value(r) for r in val.relationships]
                }
            elif isinstance(val, list):
                return [serialize_value(v) for v in val]
            elif isinstance(val, dict):
                return {k: serialize_value(v) for k, v in val.items()}
            else:
                return val
        
        return {key: serialize_value(value) for key, value in dict(record).items()}


def results_to_graph_data(results: List[Dict[str, Any]], query: Optional[str] = None) -> GraphData:
    """
    Robust helper to extract nodes and links from Cypher results.
    Uses Neo4j element IDs for de-duplication and consistent key resolution.
    """
    if not results:
        return GraphData(nodes=[], links=[], query=query)

    nodes_by_id = {}  # element_id -> node_data
    rels_by_id = {}   # element_id -> rel_data

    # Pass 1: Collect all distinct nodes and relationships from any column/structure
    def inspect(item):
        if not isinstance(item, dict):
            return
        
        item_type = item.get("_type")
        item_id = item.get("_id")
        if not item_id:
            return
            
        if item_type == "node":
            if item_id not in nodes_by_id:
                nodes_by_id[item_id] = item
        elif item_type == "relationship":
            if item_id not in rels_by_id:
                rels_by_id[item_id] = item
        elif item_type == "path":
            for n in item.get("nodes", []):
                inspect(n)
            for r in item.get("relationships", []):
                inspect(r)

    for row in results:
        for val in row.values():
            if isinstance(val, list):
                for v in val:
                    inspect(v)
            else:
                inspect(val)

    # Pass 2: Establish stable keys and create node objects
    nodes_out = {}    # key -> node_viz_obj
    id_to_key = {}    # element_id -> key
    
    # Sort IDs for stable key assignment (for collisions)
    for eid in sorted(nodes_by_id.keys()):
        node = nodes_by_id[eid]
        labels = node.get("_labels", [])
        
        # Get a human-friendly label
        raw_label = node.get("rdfs__label") or node.get("label") or (labels[0] if labels else eid[-8:])
        if isinstance(raw_label, list):
            label = str(raw_label[0]) if raw_label else "Unknown"
        else:
            label = str(raw_label)
            
        # Handle key collisions for distinct nodes with same name
        key = label
        if key in nodes_out:
            key = f"{label} ({eid[-4:]})"
            
        category = "class"
        if "rdfs__Datatype" in labels or "XMLSchema" in (node.get("uri") or ""):
            category = "datatype"
        elif "owl__NamedIndividual" in labels:
            category = "individual"
            
        node_obj = {
            "key": key,
            "label": label,
            "uri": node.get("uri"),
            "definition": node.get("skos__definition"),
            "category": category,
            "properties": {k: v for k, v in node.items() if not k.startswith("_")},
            "_id": eid
        }
        
        nodes_out[key] = node_obj
        id_to_key[eid] = key

    # Pass 3: Process relationships into unique links
    links_out = []
    seen_links = set() # (from, to, type) de-duplication
    
    # Sort by relationship ID for stability
    for rid in sorted(rels_by_id.keys()):
        rel = rels_by_id[rid]
        start_id = rel.get("_start")
        end_id = rel.get("_end")
        rel_type = rel.get("_rel_type", "relates_to")
        
        # Resolve node keys, using placeholders only if node was missing (shouldn't happen)
        from_key = id_to_key.get(start_id)
        if not from_key:
            from_key = f"Node-{start_id[-8:]}"
            if from_key not in nodes_out:
                nodes_out[from_key] = {"key": from_key, "label": from_key, "category": "class"}
        
        to_key = id_to_key.get(end_id)
        if not to_key:
            to_key = f"Node-{end_id[-8:]}"
            if to_key not in nodes_out:
                nodes_out[to_key] = {"key": to_key, "label": to_key, "category": "class"}

        # De-duplicate links between the same node pair of the same type
        # This prevents redundant lines for identical logical relationships
        link_id = (from_key, to_key, rel_type)
        if link_id in seen_links:
            continue
        seen_links.add(link_id)

        links_out.append({
            "from": from_key,
            "to": to_key,
            "relationship": rel_type,
            "relationshipLabel": rel.get("rdfs__label") or rel_type,
            "uri": rel.get("uri"),
            "definition": rel.get("skos__definition"),
            "properties": {k: v for k, v in rel.items() if not k.startswith("_")}
        })

    return GraphData(nodes=list(nodes_out.values()), links=links_out, query=query)


def results_to_uml_data(results: List[Dict[str, Any]], query: Optional[str] = None) -> GraphData:
    """
    Heavily flattens Neo4j results for UML/Pydantic box visualization.
    Datatype properties and Enumeration relationships are pulled INSIDE the class boxes.
    Handles both outgoing (r_out/target) and incoming (r_in/source) relationships.
    """
    if not results:
        return GraphData(nodes=[], links=[], query=query)

    classes = {}  # element_id -> class_data
    attributes_by_class = {} # element_id -> list of attributes
    links = []
    seen_links = set()

    def ensure_class(node_data):
        """Register a class node if not already tracked."""
        nid = node_data.get("element_id") or node_data.get("_id")
        if not nid:
            return None
        if nid not in classes:
            raw_label = node_data.get("rdfs__label") or node_data.get("label") or "Class"
            if isinstance(raw_label, list):
                raw_label = raw_label[0] if raw_label else "Class"
            classes[nid] = {
                "key": nid,
                "label": raw_label,
                "uri": node_data.get("uri"),
                "definition": node_data.get("skos__definition"),
                "category": "class",
                "attributes": [],
                "is_enum": node_data.get("individualCount", 0) > 0 or node_data.get("SourceIndividualCount", 0) > 0 or node_data.get("TargetIndividualCount", 0) > 0
            }
            attributes_by_class[nid] = []
        return nid

    for row in results:
        # Extract source class (c or center)
        src = row.get("c") or row.get("center")
        if not src:
            continue
        src_id = ensure_class(src)
        if not src_id:
            continue

        # --- Process outgoing relationship (r_out / r -> target) ---
        rel = row.get("r") or row.get("r_out")
        tgt = row.get("target")
        
        if rel and tgt:
            tgt_labels = tgt.get("_labels", []) or tgt.get("labels", [])
            is_attribute = "rdfs__Datatype" in tgt_labels or "owl__NamedIndividual" in tgt_labels or "XMLSchema" in (tgt.get("uri") or "")
            
            rel_type = rel.get("_rel_type") or rel.get("type") or "relates_to"
            tgt_label = tgt.get("rdfs__label") or tgt.get("label") or "Resource"
            if isinstance(tgt_label, list):
                tgt_label = tgt_label[0] if tgt_label else "Resource"
            xsd_type = tgt.get("xsd__type")
            display_type = xsd_type or tgt_label

            if is_attribute:
                cardinality = rel.get("cardinality") or "0..1"
                attr = {
                    "name": rel_type,
                    "type": display_type,
                    "uri": rel.get("uri"),
                    "cardinality": cardinality,
                    "definition": rel.get("skos__definition"),
                    "unique": bool(rel.get("unique")),
                    "requirement": rel.get("requirement")
                }
                attr["pydanticSuffix"] = _format_pydantic_field_suffix(attr)
                attributes_by_class[src_id].append(attr)
            else:
                tgt_id = ensure_class(tgt)
                if tgt_id:
                    # Also list association inside the class box
                    cardinality = rel.get("cardinality") or ""
                    attr = {
                        "name": rel_type,
                        "type": tgt_label,
                        "uri": rel.get("uri"),
                        "targetKey": tgt_id,
                        "targetUri": tgt.get("uri"),
                        "rangeKind": rel.get("range_kind"),
                        "cardinality": cardinality,
                        "definition": rel.get("skos__definition"),
                        "kind": "association",
                        "unique": bool(rel.get("unique")),
                        "requirement": rel.get("requirement")
                    }
                    attr["pydanticSuffix"] = _format_pydantic_field_suffix(attr)
                    attributes_by_class[src_id].append(attr)
                    link_key = (src_id, tgt_id, rel_type)
                    if link_key not in seen_links:
                        relationship_properties = _decode_relationship_property_metadata(
                            rel.get("relationship_properties_json")
                        )
                        links.append({
                            "from": src_id,
                            "to": tgt_id,
                            "relationship": rel_type,
                            "relationshipLabel": rel_type + (
                                "\n{" + ", ".join(
                                    item.get("name", "property")
                                    for item in relationship_properties
                                ) + "}"
                                if relationship_properties else ""
                            ),
                            "uri": rel.get("uri"),
                            "definition": rel.get("skos__definition"),
                            "properties": dict(rel),
                            "relationshipProperties": relationship_properties,
                            "applicationMaterialized": bool(
                                rel.get("application_materialized")
                            ),
                            "materializedFrom": rel.get("materialized_from"),
                            "materializedPath": rel.get("materialized_path") or [],
                        })
                        seen_links.add(link_key)

        # --- Process incoming relationship (source -> r_in -> c) ---
        r_in = row.get("r_in")
        source = row.get("source")
        
        if r_in and source:
            source_labels = source.get("_labels", []) or source.get("labels", [])
            is_source_class = "owl__Class" in source_labels
            
            if is_source_class:
                source_id = ensure_class(source)
                if source_id:
                    rel_type = r_in.get("_rel_type") or r_in.get("type") or "relates_to"
                    link_key = (source_id, src_id, rel_type)
                    if link_key not in seen_links:
                        relationship_properties = _decode_relationship_property_metadata(
                            r_in.get("relationship_properties_json")
                        )
                        links.append({
                            "from": source_id,
                            "to": src_id,
                            "relationship": rel_type,
                            "relationshipLabel": rel_type + (
                                "\n{" + ", ".join(
                                    item.get("name", "property")
                                    for item in relationship_properties
                                ) + "}"
                                if relationship_properties else ""
                            ),
                            "uri": r_in.get("uri"),
                            "definition": r_in.get("skos__definition"),
                            "properties": dict(r_in),
                            "relationshipProperties": relationship_properties,
                            "applicationMaterialized": bool(
                                r_in.get("application_materialized")
                            ),
                            "materializedFrom": r_in.get("materialized_from"),
                            "materializedPath": r_in.get("materialized_path") or [],
                        })
                        seen_links.add(link_key)

    # Attach deduplicated attributes to classes
    final_nodes = []
    for cid, cdata in classes.items():
        raw_attrs = attributes_by_class.get(cid, [])
        seen_attrs = set()
        deduped = []
        for attr in raw_attrs:
            attr_key = (
                attr["name"],
                attr["type"],
                attr.get("cardinality"),
                attr.get("unique"),
            )
            if attr_key not in seen_attrs:
                seen_attrs.add(attr_key)
                deduped.append(attr)
        cdata["attributes"] = deduped
        final_nodes.append(cdata)

    return GraphData(nodes=final_nodes, links=links, query=query)


def _display_label(value: Any, fallback: str = "Class") -> str:
    """Return a non-empty display label for graph/UML data."""
    if isinstance(value, list):
        value = next((item for item in value if item), None)
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _label_key(value: Any, fallback: Optional[str] = None) -> str:
    """Return a normalized lookup key without assuming labels are present."""
    return _display_label(value, fallback or "Class").lower()


def _merge_view_cardinality(values: list[Any]) -> str:
    normalized = {str(value or "0..1").strip() for value in values}
    if "1..*" in normalized:
        return "1..*"
    if "0..*" in normalized:
        return "0..*"
    if normalized == {"1"}:
        return "1"
    return "0..1"


def _normalize_uml_relationship_attributes(graph: GraphData) -> GraphData:
    """Consolidate inherited ranges for the shared UML/Pydantic graph."""
    parents: dict[str, set[str]] = {}
    for link in graph.links:
        if link.get("relationship") == "rdfs__subClassOf":
            parents.setdefault(link["from"], set()).add(link["to"])

    def is_ancestor(ancestor: str, descendant: str) -> bool:
        pending = list(parents.get(descendant, set()))
        visited: set[str] = set()
        while pending:
            current = pending.pop()
            if current == ancestor:
                return True
            if current in visited:
                continue
            visited.add(current)
            pending.extend(parents.get(current, set()))
        return False

    allowed_links: set[tuple[str, str, str]] = set()
    normalized_groups: set[tuple[str, str]] = set()
    for node in graph.nodes:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        scalar_attrs: list[dict[str, Any]] = []
        for attr in node.get("attributes", []):
            if attr.get("kind") != "association" or not attr.get("targetKey"):
                scalar_attrs.append(attr)
                continue
            key = (attr.get("name", ""), attr.get("uri") or "")
            grouped.setdefault(key, []).append(attr)

        merged_attrs = list(scalar_attrs)
        for (name, uri), attrs in grouped.items():
            unique_by_target = {attr["targetKey"]: attr for attr in attrs}
            candidates = list(unique_by_target.values())
            specific = [
                attr
                for attr in candidates
                if not any(
                    attr["targetKey"] != other["targetKey"]
                    and is_ancestor(attr["targetKey"], other["targetKey"])
                    for other in candidates
                )
            ]
            if not specific:
                specific = candidates

            merged = dict(specific[0])
            merged["type"] = " | ".join(
                sorted({_display_label(attr.get("type"), "Resource") for attr in specific})
            )
            merged["cardinality"] = _merge_view_cardinality(
                [attr.get("cardinality") for attr in specific]
            )
            merged["targetKeys"] = [attr["targetKey"] for attr in specific]
            merged["pydanticSuffix"] = _format_pydantic_field_suffix(merged)
            merged_attrs.append(merged)

            normalized_groups.add((node["key"], name))
            for attr in specific:
                allowed_links.add((node["key"], name, attr["targetKey"]))

        node["attributes"] = merged_attrs

    graph.links = [
        link
        for link in graph.links
        if link.get("relationship") == "rdfs__subClassOf"
        or (link.get("from"), link.get("relationship")) not in normalized_groups
        or (link.get("from"), link.get("relationship"), link.get("to")) in allowed_links
    ]
    return graph


def _decode_relationship_property_metadata(value: Any) -> list[dict[str, Any]]:
    if not value:
        return []
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except (TypeError, json.JSONDecodeError):
        return []
    return [item for item in decoded if isinstance(item, dict)] if isinstance(decoded, list) else []


def _normalize_source_search_results(result: Any) -> Any:
    """Keep the source-search API list-shaped when MCP returns one match."""
    if isinstance(result, dict) and result.get("uri"):
        return [result]
    return result


@router.get("/source/search")
async def search_source_ontology(
    q: str,
    database: Optional[str] = None,
    limit: int = 20,
):
    """
    Search source ontology concepts through the shared Onto2AI MCP server.
    """
    query = q.strip()
    if not query:
        return []
    result = await call_onto2ai_mcp_tool(
        "search_ontology_concepts",
        {"query": query, "database": database, "limit": limit},
    )
    return _normalize_source_search_results(result)


@router.get("/source/preview")
async def preview_source_concept(
    class_name: str,
    database: Optional[str] = None,
    include_incoming: bool = True,
):
    """
    Preview a source ontology class neighborhood through Onto2AI MCP.
    """
    label = class_name.strip()
    if not label:
        raise HTTPException(status_code=400, detail="class_name is required")
    return await call_onto2ai_mcp_tool(
        "preview_concept_neighborhood",
        {
            "class_name": label,
            "database": database,
            "include_incoming": include_incoming,
        },
    )


@router.post("/source/extract")
async def extract_source_subset(request: SourceExtractRequest):
    """
    Extract source ontology concepts into the Modeler staging workspace via MCP.
    """
    class_names = [name.strip() for name in request.class_names if name.strip()]
    if not class_names:
        raise HTTPException(status_code=400, detail="At least one class name is required")
    return await call_onto2ai_mcp_tool(
        "extract_domain_subset",
        {
            "class_names": class_names,
            "staging_db_name": request.staging_db_name,
            "flatten_inheritance": request.flatten_inheritance,
        },
    )


@router.get("/classes", response_model=List[ClassInfo])
async def list_classes():
    """
    List all owl:Class nodes in the stagingdb.
    Returns basic info: label, URI, definition.
    Filters out placeholder/empty nodes.
    """
    db = get_db()
    try:
        query = """
        MATCH (c:owl__Class)
        WHERE c.rdfs__label IS NOT NULL
          AND NOT c.rdfs__label =~ '^N[0-9a-f]{32}$'
          AND NOT c.rdfs__label =~ '^[0-9a-f]{8}-[0-9a-f]{4}-.*'
          AND size(c.rdfs__label) > 1
          AND 'owl__Class' IN labels(c)
          AND coalesce(c.suppress_from_application, false) = false
        RETURN DISTINCT 
            c.rdfs__label AS label,
            c.uri AS uri,
            c.skos__definition AS definition,
            labels(c) AS nodeLabels
        ORDER BY c.rdfs__label
        """
        results = db.execute_cypher(query, name="list_classes")
        return [
            ClassInfo(
                label=row["label"],
                uri=row["uri"] or "",
                definition=row.get("definition")
            )
            for row in results
        ]
    except Exception as e:
        logger.error(f"Error listing classes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/relationships")
async def list_relationships():
    """
    List all distinct relationships between owl:Class nodes in the stagingdb.
    Returns relationship type, source/target class labels, URI, and cardinality.
    """
    db = get_db()
    try:
        query = """
        MATCH (source:owl__Class)-[r]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND type(r) <> 'rdfs__subClassOf'
          AND source.rdfs__label IS NOT NULL
          AND NOT source.rdfs__label =~ '^N[0-9a-f]{32}$'
          AND coalesce(source.suppress_from_application, false) = false
          AND coalesce(target.suppress_from_application, false) = false
        RETURN DISTINCT
            source.rdfs__label AS source_class,
            source.uri AS source_uri,
            type(r) AS relationship_type,
            coalesce(r.rdfs__label, type(r)) AS relationship_label,
            r.uri AS rel_uri,
            coalesce(r.cardinality, '0..1') AS cardinality,
            r.requirement AS requirement,
            coalesce(target.rdfs__label, target.uri, 'Resource') AS target_class,
            target.uri AS target_uri
        ORDER BY source_class, relationship_type
        """
        results = db.execute_cypher(query, name="list_relationships")
        return [
            {
                "source_class": row["source_class"],
                "relationship_type": row["relationship_type"],
                "relationship_label": row["relationship_label"],
                "target_class": row["target_class"],
                "cardinality": row["cardinality"],
                "requirement": row["requirement"],
                "uri": row.get("rel_uri"),
            }
            for row in results
        ]
    except Exception as e:
        logger.error(f"Error listing relationships: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/individuals")
async def list_individuals():
    """
    List all owl:NamedIndividual nodes grouped by their rdf:type class.
    Returns groups with type label and member individuals.
    """
    db = get_db()
    try:
        query = """
        MATCH (n:owl__NamedIndividual)
        WHERE n.rdfs__label IS NOT NULL
          AND NOT n.rdfs__label =~ '^N[0-9a-f]{32}$'
        OPTIONAL MATCH (n)-[:rdf__type]->(c:owl__Class)
        WITH coalesce(c.rdfs__label, 'Untyped') AS type_label,
             c.uri AS type_uri,
             n.rdfs__label AS member_label,
             n.uri AS member_uri,
             n.skos__definition AS member_def
        ORDER BY type_label, member_label
        RETURN type_label, type_uri,
               collect({label: member_label, uri: member_uri, definition: member_def}) AS members
        ORDER BY type_label
        """
        results = db.execute_cypher(query, name="list_individuals")
        return [
            {
                "type_label": row["type_label"],
                "type_uri": row.get("type_uri"),
                "members": row["members"],
                "count": len(row["members"]),
            }
            for row in results
        ]
    except Exception as e:
        logger.error(f"Error listing individuals: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/datatypes")
async def list_datatypes():
    """
    List all rdfs:Datatype nodes in the stagingdb.
    """
    db = get_db()
    try:
        query = """
        MATCH (n:rdfs__Datatype)
        WHERE n.rdfs__label IS NOT NULL
        RETURN n.rdfs__label AS label, n.uri AS uri, n.skos__definition AS definition
        ORDER BY n.rdfs__label
        """
        results = db.execute_cypher(query, name="list_datatypes")
        return [
            {
                "label": row["label"],
                "uri": row.get("uri"),
                "definition": row.get("definition"),
            }
            for row in results
        ]
    except Exception as e:
        logger.error(f"Error listing datatypes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/class-hierarchy")
async def list_class_hierarchy():
    """
    Return the class hierarchy (rdfs:subClassOf) as a tree structure.
    Returns root classes (those with no parent) and their children.
    """
    db = get_db()
    try:
        query = """
        MATCH (child:owl__Class)-[:rdfs__subClassOf]->(parent:owl__Class)
        WHERE child.rdfs__label IS NOT NULL AND parent.rdfs__label IS NOT NULL
        RETURN child.rdfs__label AS child_label,
               child.uri AS child_uri,
               child.skos__definition AS child_def,
               parent.rdfs__label AS parent_label,
               parent.uri AS parent_uri,
               parent.skos__definition AS parent_def
        ORDER BY parent_label, child_label
        """
        results = db.execute_cypher(query, name="list_class_hierarchy")

        # Build adjacency: parent -> [children]
        children_map = {}  # parent_label -> [{label, uri, definition}]
        all_children = set()
        all_classes = {}  # label -> {uri, definition}

        for row in results:
            parent = row["parent_label"]
            child = row["child_label"]
            parent_uri = row.get("parent_uri")
            child_uri = row.get("child_uri")
            parent_def = row.get("parent_def")
            child_def = row.get("child_def")

            all_classes[parent] = {"uri": parent_uri, "definition": parent_def}
            all_classes[child] = {"uri": child_uri, "definition": child_def}

            if parent not in children_map:
                children_map[parent] = []
            children_map[parent].append({
                "label": child,
                "uri": child_uri,
                "definition": child_def,
            })
            all_children.add(child)

        # Root classes = parents that are not themselves children
        roots = [label for label in children_map if label not in all_children]
        # Also include classes that are children but have no children of their own
        # (they will appear as leaves under their parent)

        def build_tree(label):
            node = {
                "label": label,
                "uri": all_classes.get(label, {}).get("uri"),
                "definition": all_classes.get(label, {}).get("definition"),
                "children": [],
            }
            for child in children_map.get(label, []):
                node["children"].append(build_tree(child["label"]))
            return node

        tree = [build_tree(root) for root in sorted(roots)]

        # Count total hierarchy edges
        total_edges = sum(len(v) for v in children_map.values())

        return {"tree": tree, "total_edges": total_edges, "root_count": len(roots)}

    except Exception as e:
        logger.error(f"Error listing class hierarchy: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/class/{class_name}", response_model=ClassSchema)
async def get_class_schema(class_name: str):
    """
    Get the materialized schema for a specific class.
    Returns classes and relationships (both outgoing and incoming).
    """
    db = get_db()
    try:
        query = """
        // Outgoing relationships: this class -> target
        MATCH (c:owl__Class)
        WHERE (toLower(toString(c.rdfs__label)) = toLower($label) OR c.uri = $label)
          AND coalesce(c.suppress_from_application, false) = false
        
        OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
        WITH DISTINCT c, coalesce(parent, c) AS classNode
        
        MATCH (classNode)-[r]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND (r.materialized = true OR r.materialized IS NULL)
          AND type(r) <> "rdfs__subClassOf"
          AND NOT target.uri =~ '^N[0-9a-f]{32}$'
          AND coalesce(target.suppress_from_application, false) = false
        
        RETURN DISTINCT
          c.rdfs__label AS SourceClassLabel,
          c.uri AS SourceClassURI,
          c.skos__definition AS SourceClassDef,
          size([(c)<-[:rdf__type]-(i:owl__NamedIndividual) | i]) AS SourceIndividualCount,
          type(r) AS RelType,
          coalesce(r.rdfs__label, type(r)) AS RelLabel,
          r.uri AS RelURI,
          r.skos__definition AS RelDef,
          coalesce(r.cardinality, "0..1") AS Cardinality,
          r.requirement AS Requirement,
          r.range_kind AS RangeKind,
          r.range_members AS RangeMembers,
          r.relationship_properties_json AS RelationshipPropertiesJson,
          coalesce(r.application_materialized, false) AS ApplicationMaterialized,
          r.materialized_from AS MaterializedFrom,
          r.materialized_path AS MaterializedPath,
          coalesce(target.rdfs__label, target.uri, 'Resource') AS TargetClassLabel,
          target.uri AS TargetClassURI,
          target.skos__definition AS TargetClassDef,
          size([(target)<-[:rdf__type]-(ti:owl__NamedIndividual) | ti]) AS TargetIndividualCount

        UNION

        // Incoming relationships: source -> this class
        MATCH (c:owl__Class)
        WHERE (toLower(toString(c.rdfs__label)) = toLower($label) OR c.uri = $label)
          AND coalesce(c.suppress_from_application, false) = false
        
        MATCH (source:owl__Class)-[r]->(c)
        WHERE (r.materialized = true OR r.materialized IS NULL)
          AND type(r) <> "rdfs__subClassOf"
          AND NOT source.uri =~ '^N[0-9a-f]{32}$'
          AND coalesce(source.suppress_from_application, false) = false
        
        RETURN DISTINCT
          source.rdfs__label AS SourceClassLabel,
          source.uri AS SourceClassURI,
          source.skos__definition AS SourceClassDef,
          size([(source)<-[:rdf__type]-(si:owl__NamedIndividual) | si]) AS SourceIndividualCount,
          type(r) AS RelType,
          coalesce(r.rdfs__label, type(r)) AS RelLabel,
          r.uri AS RelURI,
          r.skos__definition AS RelDef,
          coalesce(r.cardinality, "0..1") AS Cardinality,
          r.requirement AS Requirement,
          r.range_kind AS RangeKind,
          r.range_members AS RangeMembers,
          r.relationship_properties_json AS RelationshipPropertiesJson,
          coalesce(r.application_materialized, false) AS ApplicationMaterialized,
          r.materialized_from AS MaterializedFrom,
          r.materialized_path AS MaterializedPath,
          c.rdfs__label AS TargetClassLabel,
          c.uri AS TargetClassURI,
          c.skos__definition AS TargetClassDef,
          size([(c)<-[:rdf__type]-(ci:owl__NamedIndividual) | ci]) AS TargetIndividualCount
        """
        results = db.execute_cypher(query, params={"label": class_name}, name="get_class_schema")
        
        classes_dict = {}
        relationships = []
        
        for row in results:
            # Add source class
            src_label = row["SourceClassLabel"]
            if src_label not in classes_dict:
                classes_dict[src_label] = ClassInfo(
                    label=src_label,
                    uri=row["SourceClassURI"] or "",
                    definition=row.get("SourceClassDef"),
                    is_enum=row.get("SourceIndividualCount", 0) > 0
                )
            
            # Add target class
            tgt_label = row["TargetClassLabel"]
            if tgt_label not in classes_dict and tgt_label != "Resource":
                classes_dict[tgt_label] = ClassInfo(
                    label=tgt_label,
                    uri=row["TargetClassURI"] or "",
                    definition=row.get("TargetClassDef"),
                    is_enum=row.get("TargetIndividualCount", 0) > 0
                )
            
            # Add relationship
            relationships.append(RelationshipInfo(
                source_class=src_label,
                source_class_uri=row["SourceClassURI"] or "",
                relationship_type=row["RelType"],
                relationship_label=row.get("RelLabel") or row["RelType"],
                target_class=tgt_label,
                target_class_uri=row["TargetClassURI"] or "",
                definition=row.get("RelDef"),
                uri=row.get("RelURI"),
                cardinality=row.get("Cardinality"),
                requirement=row.get("Requirement"),
                range_kind=row.get("RangeKind"),
                range_members=row.get("RangeMembers") or [],
                properties=_decode_relationship_property_metadata(
                    row.get("RelationshipPropertiesJson")
                ),
                application_materialized=bool(row.get("ApplicationMaterialized")),
                materialized_from=row.get("MaterializedFrom"),
                materialized_path=row.get("MaterializedPath") or [],
            ))
        
        # If no relationships found, still return the class itself
        if not classes_dict:
            class_query = """
            MATCH (c:owl__Class)
            WHERE toLower(toString(c.rdfs__label)) = toLower($label) OR c.uri = $label
            RETURN c.rdfs__label AS label, c.uri AS uri, c.skos__definition AS definition,
                   size([(c)<-[:rdf__type]-(i:owl__NamedIndividual) | i]) AS individualCount
            """
            class_results = db.execute_cypher(class_query, params={"label": class_name}, name="get_class_self")
            for row in class_results:
                classes_dict[row["label"]] = ClassInfo(
                    label=row["label"],
                    uri=row["uri"] or "",
                    definition=row.get("definition"),
                    is_enum=row.get("individualCount", 0) > 0
                )
        
        return ClassSchema(
            database="stagingdb",
            classes=list(classes_dict.values()),
            relationships=relationships
        )
    except Exception as e:
        logger.error(f"Error getting class schema: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def data_model_to_graph_data(dm: dict) -> GraphData:
    """Convert a DataModel (from extract_data_model tool) to GraphData format."""
    nodes = {}  # Use dict to avoid duplicates
    links = []
    
    # Process nodes (Classes and their Datatype Properties)
    for node in dm.get("nodes", []):
        src_label = node.get("label")
        if src_label not in nodes:
            nodes[src_label] = {
                "key": src_label,
                "label": src_label,
                "uri": node.get("uri"),
                "definition": node.get("description"),
                "category": "class"
            }
        
        # Datatype properties as separate nodes for visualization consistency
        for prop in node.get("properties", []):
            tgt_label = prop.get("type", "Resource")
            if tgt_label not in nodes:
                nodes[tgt_label] = {
                    "key": tgt_label,
                    "label": tgt_label,
                    "uri": prop.get("uri"),
                    "definition": prop.get("description"),
                    "category": "datatype"
                }
            
            links.append({
                "from": src_label,
                "to": tgt_label,
                "relationship": prop.get("name"),
                "relationshipLabel": prop.get("name"),
                "uri": prop.get("uri"),
                "definition": prop.get("description"),
                "cardinality": prop.get("cardinality"),
                "requirement": "Mandatory" if prop.get("mandatory") else "Optional"
            })
        
    # Process relationships (Object Properties)
    for rel in dm.get("relationships", []):
        src_label = rel.get("start_node_label")
        tgt_label = rel.get("end_node_label")
        
        # Ensure nodes exist
        if src_label not in nodes:
            nodes[src_label] = {"key": src_label, "label": src_label, "category": "class"}
        if tgt_label not in nodes:
            nodes[tgt_label] = {"key": tgt_label, "label": tgt_label, "category": "class"}
            
        links.append({
            "from": src_label,
            "to": tgt_label,
            "relationship": rel.get("type"),
            "relationshipLabel": rel.get("type"),
            "uri": rel.get("uri"),
            "definition": rel.get("description")
        })
        
    return GraphData(nodes=list(nodes.values()), links=links)


@router.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    """
    Chat interface for AI-assisted schema review.
    Uses the Onto2AI MCP client to leverage ontology tools.
    """
    try:
        try:
            client = await get_onto2ai_client()

            # Call the MCP-powered agent
            client_res = await client.chat(request.message)
        except Exception as llm_error:
            model_name = _current_llm or _resolve_current_llm()
            logger.error("LLM chat failed for model %s: %s", model_name, llm_error)
            return ChatResponse(
                response=_format_llm_error_message(llm_error, model_name),
                suggestions=[
                    f"Verify `{_api_key_name_for_model(model_name)}` is set for the deployment.",
                    "Check that the selected model is available for this account.",
                    "Switch to another configured model and retry.",
                ],
                graph_data=None,
            )

        response_text = client_res.get("response", "")
        extracted_dm = client_res.get("data_model")
        
        # Ensure response_text is a string (defensive check)
        if not isinstance(response_text, str):
            logger.warning(f"Response text is not a string (type: {type(response_text)}). Converting to string.")
            response_text = str(response_text)

        graph_data = None

        # 1. Use explicitly extracted data model if available
        if extracted_dm:
            logger.info("Using explicitly extracted data model from tool results.")
            graph_data = data_model_to_graph_data(extracted_dm)
        
        # 2. Fallback to Smart Visualization if no data model extracted.
        # Visualization is helpful but secondary; never discard a successful LLM answer if it fails.
        if not graph_data:
            try:
                # Extract potential class names (simple heuristic: common ontology terms or capitalized words)
                # We'll check the stagingdb to see if any of these are actual classes
                import re
                # Look for quoted strings or capitalised words that might be class names
                potential_classes = re.findall(r"['\"]([^'\"]+)['\"]", response_text)

                # Also check for common classes if they appear in the text
                db = get_db()
                # Get all classes currently in staging
                class_query = "MATCH (c:owl__Class) RETURN c.rdfs__label as label"
                staging_classes = {row["label"].lower() for row in db.execute_cypher(class_query) if row["label"]}

                detected_class = None
                # Check if any identified potential classes are in staging
                for p in potential_classes:
                    if p.lower() in staging_classes:
                        detected_class = p
                        break

                # If no quoted class found, look for any staging class mentioned in text
                if not detected_class:
                    words = set(re.findall(r'\b\w+\b', response_text.lower()))
                    common_mentions = words.intersection(staging_classes)
                    if common_mentions:
                        # Pick the most likely one (e.g. the one appearing first or just a stable pick)
                        detected_class = list(common_mentions)[0]

                if detected_class:
                    logger.info(f"Smart visualization detected class: {detected_class}")
                    # Fetch graph data for the detected class using a more robust pattern
                    query = """
                    MATCH (c:owl__Class)
                    WHERE toLower(toString(c.rdfs__label)) = toLower($label) OR c.uri = $label

                    OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
                    WITH DISTINCT c, coalesce(parent, c) AS classNode

                    // Materialized relationships (including inherited)
                    OPTIONAL MATCH (classNode)-[r]->(target)
                    WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
                      AND (r.materialized = true OR r.materialized IS NULL)
                      AND type(r) <> "rdfs__subClassOf"

                    RETURN DISTINCT c, classNode, r, target
                    """
                    results = db.execute_cypher(query, params={"label": detected_class}, name="smart_chat_viz")
                    graph_data = results_to_graph_data(results, query=query.replace("$label", f"'{detected_class}'").strip())

                    # Mark original class as center
                    if graph_data and graph_data.nodes:
                        for node in graph_data.nodes:
                            # Case-insensitive comparison for stable labeling
                            if node["label"].lower() == detected_class.lower():
                                node["isCenter"] = True
                            elif node["uri"] == detected_class:
                                node["isCenter"] = True
            except Exception as viz_error:
                logger.warning("Smart chat visualization failed after LLM response: %s", viz_error)

        return ChatResponse(
            response=response_text,
            suggestions=None,
            graph_data=graph_data
        )
    except Exception as e:
        logger.error(f"Error in chat: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cypher", response_model=CypherResponse)
async def execute_cypher(request: CypherRequest):
    """
    Execute a Cypher query against stagingdb.
    Automatically detects if result is graph-like and provides visualization data.
    """
    db = get_db()
    try:
        query = request.query.strip().rstrip(";").strip()
        if not query:
            raise HTTPException(status_code=400, detail="Cypher query cannot be empty.")

        results = db.execute_cypher(
            query,
            params=request.params or {},
            name="user_cypher_query"
        )
        
        if not results:
            return CypherResponse(
                results=[],
                count=0,
                result_type="table",
                table_columns=[]
            )
        
        # Get column names from first result
        columns = list(results[0].keys()) if results else []
        
        # Check if any column contains serialized Neo4j nodes or relationships
        # Check first few rows in case of nulls in the first row
        has_nodes = False
        has_relationships = False
        node_columns = []
        rel_columns = []
        
        for col in columns:
            found_type = False
            for i in range(min(5, len(results))):
                val = results[i].get(col)
                if isinstance(val, dict):
                    if val.get("_type") == "node":
                        has_nodes = True
                        node_columns.append(col)
                        found_type = True
                        break
                    elif val.get("_type") == "relationship":
                        has_relationships = True
                        rel_columns.append(col)
                        found_type = True
                        break
        
        # Detect if this is a graph-like result (column-based patterns)
        graph_patterns = [
            ("SourceClassLabel", "TargetClassLabel", "RelType"),
            ("SourceClass", "TargetClass", "RelType"),
            ("source", "target", "type"),
            ("from", "to", "relationship"),
            ("sourceLabel", "targetLabel", "relType"),
        ]
        
        is_pattern_graph = False
        source_col, target_col, rel_col = None, None, None
        
        for src, tgt, rel in graph_patterns:
            if src in columns and tgt in columns:
                source_col, target_col = src, tgt
                rel_col = rel if rel in columns else None
                is_pattern_graph = True
                break
        
        # Determine if this query returns graph data
        has_graph_items = False
        for row in results:
            for val in row.values():
                if isinstance(val, dict) and val.get("_type") in ["node", "relationship", "path"]:
                    has_graph_items = True
                    break
                if isinstance(val, list) and any(isinstance(v, dict) and v.get("_type") in ["node", "relationship"] for v in val):
                    has_graph_items = True
                    break
            if has_graph_items: break

        graph_data = None
        result_type = "table"

        if has_graph_items:
            graph_data = results_to_graph_data(results, query=query)
            result_type = "graph"
        elif source_col and target_col:
            # Table-based graph fallback
            nodes = {}
            links = []
            for row in results:
                s = str(row.get(source_col, "Unknown"))
                t = str(row.get(target_col, "Unknown"))
                r = str(row.get(rel_col, "relates_to")) if rel_col else "relates_to"
                if s not in nodes: nodes[s] = {"key": s, "label": s, "category": "class"}
                if t not in nodes: nodes[t] = {"key": t, "label": t, "category": "class"}
                links.append({"from": s, "to": t, "relationship": r})
            graph_data = GraphData(nodes=list(nodes.values()), links=links, query=query)
            result_type = "graph"

        return CypherResponse(
            results=results,
            count=len(results),
            result_type=result_type,
            graph_data=graph_data,
            table_columns=columns
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error executing Cypher: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/graph-data/{class_name}")
async def get_graph_data(class_name: str):
    """
    Get graph data formatted for GoJS visualization using inheritance exploration.
    Includes both outgoing and incoming relationships.
    """
    db = get_db()
    try:
        # Bidirectional query: outgoing (including inherited) + incoming
        query = """
        MATCH (c:owl__Class)
        WHERE (toLower(toString(c.rdfs__label)) = toLower($label) OR c.uri = $label)
          AND coalesce(c.suppress_from_application, false) = false
        
        OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
        WITH DISTINCT c, coalesce(parent, c) AS classNode
        
        // Outgoing materialized relationships (including inherited)
        OPTIONAL MATCH (classNode)-[r_out]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND (r_out.materialized = true OR r_out.materialized IS NULL)
          AND type(r_out) <> "rdfs__subClassOf"
          AND coalesce(target.suppress_from_application, false) = false
        
        // Incoming relationships (to the focal class itself)
        OPTIONAL MATCH (source)-[r_in]->(c)
        WHERE (source:owl__Class OR source:owl__NamedIndividual)
          AND (r_in.materialized = true OR r_in.materialized IS NULL)
          AND type(r_in) <> "rdfs__subClassOf"
          AND coalesce(source.suppress_from_application, false) = false
        
        RETURN DISTINCT c, classNode, r_out, target, source, r_in
        """
        results = db.execute_cypher(query, params={"label": class_name}, name="get_graph_data_enhanced")
        
        # Build graph data from results
        graph = results_to_graph_data(results, query=query.replace("$label", f"'{class_name}'").strip())
        
        # Mark center node
        for node in graph.nodes:
            if _label_key(node.get("label"), node.get("uri") or node.get("key")) == class_name.lower():
                node["isCenter"] = True
        
        return graph
    except Exception as e:
        logger.error(f"Error getting graph data: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/node-focus/{node_label}")
async def get_node_focus_data(node_label: str):
    """
    Get a node and its direct in/out relationships for focused graph view.
    Returns the selected node plus all directly connected nodes.
    """
    db = get_db()
    try:
        # Query aligned with get_materialized_schema logic + incoming focus
        query = """
        MATCH (center:owl__Class)
        WHERE any(lbl IN CASE WHEN center.rdfs__label IS :: LIST<ANY> THEN center.rdfs__label ELSE [center.rdfs__label] END WHERE toLower(toString(lbl)) = toLower($label)) OR center.uri = $label
        
        // Inheritance for outgoing properties
        OPTIONAL MATCH (center)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
        WITH center, coalesce(parent, center) AS classNode
        
        // Outgoing materialized relationships (including inherited)
        OPTIONAL MATCH (classNode)-[r_out]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND (r_out.materialized = true OR r_out.materialized IS NULL)
          AND type(r_out) <> "rdfs__subClassOf"
        
        // Incoming relationships (to the focal class itself)
        OPTIONAL MATCH (source)-[r_in]->(center)
        WHERE (source:owl__Class OR source:owl__NamedIndividual)
          AND (r_in.materialized = true OR r_in.materialized IS NULL)
          AND type(r_in) <> "rdfs__subClassOf"
        
        RETURN center, classNode, r_out, target, source, r_in
        """
        results = db.execute_cypher(query, params={"label": node_label}, name="get_node_focus_data")
        
        graph = results_to_graph_data(results, query=query.replace("$label", f"'{node_label}'").strip())
        
        # Mark center node
        if graph and graph.nodes:
            for node in graph.nodes:
                if _label_key(node.get("label"), node.get("uri") or node.get("key")) == node_label.lower():
                    node["isCenter"] = True
                elif node.get("uri") == node_label:
                    node["isCenter"] = True
        
        return graph
    except Exception as e:
        logger.error(f"Error getting node focus data: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/uml-data/{class_name}")
async def get_uml_data(class_name: str):
    """
    Get graph data optimized for UML/Pydantic box visualization.
    Datatypes are flattened into attributes of the class node.
    Includes class hierarchy (rdfs:subClassOf) as inheritance links.
    """
    db = get_db()
    try:
        # Robust query pattern matching get_materialized_schema logic
        query = """
        MATCH (c:owl__Class)
        WHERE (toLower(toString(c.rdfs__label)) = toLower($label) OR c.uri = $label)
          AND coalesce(c.suppress_from_application, false) = false
        
        OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
        WITH DISTINCT c, coalesce(parent, c) AS classNode
        
        // Outgoing materialized relationships (including inherited)
        OPTIONAL MATCH (classNode)-[r_out]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND (r_out.materialized = true OR r_out.materialized IS NULL)
          AND type(r_out) <> "rdfs__subClassOf"
          AND coalesce(target.suppress_from_application, false) = false

        // Incoming relationships (to the focal class itself)
        OPTIONAL MATCH (source)-[r_in]->(c)
        WHERE (source:owl__Class OR source:owl__NamedIndividual)
          AND (r_in.materialized = true OR r_in.materialized IS NULL)
          AND type(r_in) <> "rdfs__subClassOf"
          AND coalesce(source.suppress_from_application, false) = false
        
        RETURN DISTINCT 
               c {.*, element_id: elementId(c), labels: labels(c), individualCount: size([(c)<-[:rdf__type]-(i:owl__NamedIndividual) | i])} AS c,
               classNode, r_out, 
               target {.*, element_id: elementId(target), labels: labels(target), individualCount: size([(target)<-[:rdf__type]-(ti:owl__NamedIndividual) | ti])} AS target,
               source {.*, element_id: elementId(source), labels: labels(source), individualCount: size([(source)<-[:rdf__type]-(si:owl__NamedIndividual) | si])} AS source,
               r_in
        """
        results = db.execute_cypher(query, params={"label": class_name}, name="get_uml_graph_data")
        
        # Build UML data (flattened)
        uml_graph = results_to_uml_data(results, query=query.replace("$label", f"'{class_name}'").strip())
        
        # Now fetch class hierarchy (rdfs__subClassOf) for all classes in the graph
        class_uris = [node.get("uri") for node in uml_graph.nodes if node.get("uri")]
        if class_uris:
            hierarchy_query = """
            UNWIND $uris AS seedUri
            MATCH (seed:owl__Class {uri: seedUri})
            MATCH path = (seed)-[:rdfs__subClassOf*1..20]->(:owl__Class)
            UNWIND relationships(path) AS rel
            WITH DISTINCT startNode(rel) AS child, endNode(rel) AS parent
            WHERE coalesce(child.suppress_from_application, false) = false
              AND coalesce(parent.suppress_from_application, false) = false
            RETURN DISTINCT child.rdfs__label AS child_label,
                   child.uri AS child_uri,
                   child.skos__definition AS child_def,
                   parent.rdfs__label AS parent_label,
                   parent.uri AS parent_uri,
                   parent.skos__definition AS parent_def
            """
            hierarchy_results = db.execute_cypher(
                hierarchy_query, params={"uris": class_uris}, name="get_uml_hierarchy"
            )
            
            # Build a label-to-key map for existing nodes
            label_to_key = {
                _label_key(node.get("label"), node.get("uri") or node.get("key")): node["key"]
                for node in uml_graph.nodes
            }
            existing_keys = set(label_to_key.values())
            
            for row in hierarchy_results:
                child_label = _display_label(row.get("child_label"), row.get("child_uri") or "Class")
                parent_label = _display_label(row.get("parent_label"), row.get("parent_uri") or "Class")
                child_lookup_key = _label_key(child_label, row.get("child_uri"))
                parent_lookup_key = _label_key(parent_label, row.get("parent_uri"))
                child_key = label_to_key.get(child_lookup_key)
                parent_key = label_to_key.get(parent_lookup_key)
                
                # Add parent node if not already present
                if not parent_key:
                    parent_key = f"hierarchy_{row.get('parent_uri') or parent_label}"
                    if parent_key not in existing_keys:
                        uml_graph.nodes.append({
                            "key": parent_key,
                            "label": parent_label,
                            "uri": row.get("parent_uri"),
                            "definition": row.get("parent_def"),
                            "category": "class",
                            "attributes": []
                        })
                        label_to_key[parent_lookup_key] = parent_key
                        existing_keys.add(parent_key)
                
                # Add child node if not already present
                if not child_key:
                    child_key = f"hierarchy_{row.get('child_uri') or child_label}"
                    if child_key not in existing_keys:
                        uml_graph.nodes.append({
                            "key": child_key,
                            "label": child_label,
                            "uri": row.get("child_uri"),
                            "definition": row.get("child_def"),
                            "category": "class",
                            "attributes": []
                        })
                        label_to_key[child_lookup_key] = child_key
                        existing_keys.add(child_key)
                
                # Add inheritance link (child -> parent, UML generalization)
                uml_graph.links.append({
                    "from": child_key,
                    "to": parent_key,
                    "relationship": "rdfs__subClassOf",
                    "category": "inheritance"
                })

        uml_graph = _normalize_uml_relationship_attributes(uml_graph)
        
        # Mark center node
        for node in uml_graph.nodes:
            if _label_key(node.get("label"), node.get("uri") or node.get("key")) == class_name.lower():
                node["isCenter"] = True
                
        return uml_graph
    except Exception as e:
        logger.error(f"Error getting UML data: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/llm", response_model=LLMStatus)
async def get_llm_status():
    """Get the current LLM and available options."""
    global _current_llm
    
    # Refresh from env if not manually set yet
    if _current_llm is None:
        _current_llm = _resolve_current_llm()
        
    return LLMStatus(
        current_llm=_current_llm,
        available_llms=_available_llms_with_current(_current_llm)
    )


@router.post("/llm", response_model=LLMStatus)
async def update_llm(request: LLMUpdateRequest):
    """Switch the current LLM."""
    global _current_llm, _onto2ai_client
    
    # Allow any model name to be set via API
    _current_llm = request.llm_name
    logger.info(f"Switched LLM to: {_current_llm}")
    
    # Reset onto2ai client to use the new LLM
    _onto2ai_client = None
    
    return LLMStatus(
        current_llm=_current_llm,
        available_llms=_available_llms_with_current(_current_llm)
    )
