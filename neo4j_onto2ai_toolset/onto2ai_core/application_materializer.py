"""Project ontology structures into attributed application relationships."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

from neo4j_onto2ai_toolset.onto2ai_core.schema_types import (
    DataModel,
    Node,
    Property,
    Relationship,
)
from neo4j_onto2ai_toolset.onto2ai_logger_config import logger


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "application_materialization.yaml"
CONFIG_PATH_ENV = "ONTO2AI_MATERIALIZATION_CONFIG"


def _load_materialization_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = Path(path or os.getenv(CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH))
    if not config_path.exists():
        logger.warning("Application materialization config not found: %s", config_path)
        return {}
    with config_path.open("r", encoding="utf-8") as stream:
        config = yaml.safe_load(stream) or {}
    if not isinstance(config, dict):
        raise ValueError("Application materialization config must be a mapping")
    return config


def load_materialization_rules(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load enabled relationship-materialization rules from YAML."""
    config = _load_materialization_config(path)
    raw_rules = config.get("relationship_materializations", [])
    if not isinstance(raw_rules, list):
        raise ValueError("relationship_materializations must be a list")

    rules = []
    required = {
        "name",
        "structure_class",
        "source_property",
        "target_property",
        "relationship_type",
    }
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, dict) or not raw_rule.get("enabled", True):
            continue
        missing = sorted(required - set(raw_rule))
        if missing:
            raise ValueError(
                f"Materialization rule is missing {', '.join(missing)}: {raw_rule}"
            )
        rule = dict(raw_rule)
        rule["relationship_type"] = _safe_relationship_type(rule["relationship_type"])
        rules.append(rule)
    return rules


def load_suppressed_structural_classes(
    path: str | Path | None = None,
) -> list[str]:
    """Load classes intentionally omitted from application-facing views."""
    config = _load_materialization_config(path)
    values = config.get("suppressed_structural_classes", [])
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("suppressed_structural_classes must be a list of class URIs")
    return [value.strip() for value in values if value.strip()]


def _safe_relationship_type(value: Any) -> str:
    text = re.sub(r"[^A-Za-z0-9_]", "_", str(value or "").strip())
    if not text or not re.match(r"^[A-Za-z_]", text):
        raise ValueError(f"Invalid materialized relationship type: {value!r}")
    return text


def _matches(value: str | None, expected: str) -> bool:
    if not value:
        return False
    return value == expected or value.rsplit("/", 1)[-1].rsplit("#", 1)[-1] == expected


def _copy_property(prop: Property, mappings: dict[str, str]) -> Property:
    mapped_name = mappings.get(prop.uri or "", mappings.get(prop.name, prop.name))
    return prop.model_copy(update={"name": mapped_name})


def project_data_model(
    data_model: DataModel,
    rules: list[dict[str, Any]] | None = None,
) -> DataModel:
    """Return an application view with configured structure classes collapsed."""
    active_rules = load_materialization_rules() if rules is None else rules
    if not active_rules:
        return data_model

    nodes = list(data_model.nodes)
    relationships = list(data_model.relationships)
    suppressed_labels: set[str] = set()
    projected: list[Relationship] = []

    for rule in active_rules:
        structures = [
            node
            for node in nodes
            if node.uri == rule["structure_class"]
            or node.label == rule["structure_class"]
        ]
        for structure in structures:
            source_edges = [
                rel
                for rel in relationships
                if rel.start_node_label == structure.label
                and (
                    _matches(rel.uri, rule["source_property"])
                    or _matches(rel.type, rule["source_property"])
                )
            ]
            target_edges = [
                rel
                for rel in relationships
                if rel.start_node_label == structure.label
                and (
                    _matches(rel.uri, rule["target_property"])
                    or _matches(rel.type, rule["target_property"])
                )
            ]
            if not source_edges or not target_edges:
                continue

            included = rule.get("include_properties", "all")
            mappings = rule.get("property_mappings", {}) or {}
            edge_properties = []
            for prop in structure.properties:
                if included == "all" or prop.name in included or prop.uri in included:
                    edge_properties.append(_copy_property(prop, mappings))

            for source_edge in source_edges:
                for target_edge in target_edges:
                    projected.append(
                        Relationship(
                            type=rule["relationship_type"],
                            start_node_label=source_edge.end_node_label,
                            end_node_label=target_edge.end_node_label,
                            properties=[prop.model_copy(deep=True) for prop in edge_properties],
                            cardinality=target_edge.cardinality or "0..*",
                            requirement=target_edge.requirement,
                            description=rule.get("definition"),
                            uri=rule.get("relationship_uri"),
                            application_materialized=True,
                            materialized_from=structure.uri,
                            materialized_path=[
                                source_edge.uri or source_edge.type,
                                structure.uri or structure.label,
                                target_edge.uri or target_edge.type,
                            ],
                        )
                    )
            if rule.get("suppress_structure_class", True):
                suppressed_labels.add(structure.label)

    if not projected:
        return data_model

    kept_relationships = [
        rel
        for rel in relationships
        if rel.start_node_label not in suppressed_labels
        and rel.end_node_label not in suppressed_labels
    ]
    seen = {
        (rel.type, rel.start_node_label, rel.end_node_label, rel.materialized_from)
        for rel in kept_relationships
    }
    for rel in projected:
        key = (rel.type, rel.start_node_label, rel.end_node_label, rel.materialized_from)
        if key not in seen:
            kept_relationships.append(rel)
            seen.add(key)

    metadata = dict(data_model.metadata)
    metadata["application_materialization"] = {
        "suppressed_classes": sorted(suppressed_labels),
        "projected_relationships": len(projected),
    }
    referenced_labels = {
        label
        for relationship in kept_relationships
        for label in (
            relationship.start_node_label,
            relationship.end_node_label,
        )
    }
    explicitly_requested = set(metadata.get("source_classes", []))
    structural_neighbors = {
        label
        for relationship in relationships
        if relationship.start_node_label in suppressed_labels
        or relationship.end_node_label in suppressed_labels
        for label in (
            relationship.start_node_label,
            relationship.end_node_label,
        )
        if label not in suppressed_labels
    }
    retained_nodes = [
        node
        for node in nodes
        if node.label not in suppressed_labels
        and (
            node.label not in structural_neighbors
            or node.label in referenced_labels
            or node.label in explicitly_requested
            or node.uri in explicitly_requested
        )
    ]
    return DataModel(
        nodes=retained_nodes,
        relationships=kept_relationships,
        metadata=metadata,
    )


def materialize_application_relationships(
    db: Any,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create configured application relationships in a schema database."""
    active_rules = load_materialization_rules() if rules is None else rules
    standalone_structures = load_suppressed_structural_classes() if rules is None else []
    projected_count = 0
    applied_rules: list[str] = []
    skipped_rules: list[str] = []

    endpoint_query = """
    MATCH (structure:owl__Class)
    WHERE structure.uri = $structure_class OR structure.rdfs__label = $structure_class
    MATCH (structure)-[:rdfs__subClassOf*0..20]->(sourceOwner:owl__Class)
    MATCH (sourceOwner)-[sourceRel]->(source:owl__Class)
    WHERE sourceRel.uri = $source_property OR type(sourceRel) = $source_property
    MATCH (structure)-[:rdfs__subClassOf*0..20]->(targetOwner:owl__Class)
    MATCH (targetOwner)-[targetRel]->(target:owl__Class)
    WHERE targetRel.uri = $target_property OR type(targetRel) = $target_property
    OPTIONAL MATCH (structure)-[:rdfs__subClassOf*0..20]->(propertyOwner:owl__Class)
    OPTIONAL MATCH (propertyOwner)-[propertyRel]->(datatype:rdfs__Datatype)
    WHERE propertyRel.materialized = true
       OR propertyRel.property_type = 'owl__DatatypeProperty'
    RETURN DISTINCT
      structure.uri AS structure_uri,
      source.uri AS source_uri,
      target.uri AS target_uri,
      targetRel.cardinality AS cardinality,
      targetRel.requirement AS requirement,
      apoc.coll.toSet(
        coalesce(properties(structure)['sourceDocuments'], []) +
        coalesce(properties(sourceRel)['sourceDocuments'], []) +
        coalesce(properties(targetRel)['sourceDocuments'], [])
      ) AS source_documents,
      coalesce(properties(structure)['definedIn'], []) AS defined_in,
      coalesce(properties(structure)['extendedBy'], []) AS extended_by,
      collect(DISTINCT CASE WHEN propertyRel IS NULL THEN null ELSE {
        name: type(propertyRel),
        uri: propertyRel.uri,
        type: coalesce(datatype.xsd__type, datatype.rdfs__label, datatype.uri, 'string'),
        description: propertyRel.skos__definition,
        cardinality: coalesce(propertyRel.cardinality, '0..1'),
        mandatory: coalesce(propertyRel.requirement, '') = 'Mandatory',
        unique: coalesce(propertyRel.unique, false)
      } END) AS relationship_properties
    """
    create_query = """
    MATCH (source:owl__Class {uri: $source_uri})
    MATCH (target:owl__Class {uri: $target_uri})
    CALL apoc.merge.relationship(
      source,
      $relationship_type,
      {application_projection: $rule_name},
      {},
      target,
      {}
    ) YIELD rel
    SET rel.uri = $relationship_uri,
        rel.skos__definition = $definition,
        rel.cardinality = $cardinality,
        rel.requirement = $requirement,
        rel.materialized = true,
        rel.application_materialized = true,
        rel.materialized_from = $structure_uri,
        rel.materialized_path = $materialized_path,
        rel.relationship_properties_json = $relationship_properties_json,
        rel.property_type = 'owl__ObjectProperty',
        rel.sourceDocuments = $source_documents,
        rel.definedIn = $defined_in,
        rel.extendedBy = $extended_by
    RETURN count(rel) AS projected
    """
    suppress_query = """
    MATCH (structure:owl__Class {uri: $structure_class})
    SET structure.application_structural = true,
        structure.suppress_from_application = true
    """
    suppress_configured_query = """
    UNWIND $structure_classes AS structureClass
    MATCH (structure:owl__Class {uri: structureClass})
    SET structure.application_structural = true,
        structure.suppress_from_application = true
    RETURN count(DISTINCT structure) AS suppressed
    """

    for rule in active_rules:
        rows = db.execute_cypher(endpoint_query, params=rule, name="application_projection_endpoints") or []
        if not rows:
            skipped_rules.append(rule["name"])
            continue

        for row in rows:
            raw_properties = [item for item in row.get("relationship_properties", []) if item]
            included = rule.get("include_properties", "all")
            mappings = rule.get("property_mappings", {}) or {}
            properties = []
            for item in raw_properties:
                if included != "all" and item.get("name") not in included and item.get("uri") not in included:
                    continue
                item = dict(item)
                item["name"] = mappings.get(item.get("uri"), mappings.get(item.get("name"), item.get("name")))
                properties.append(item)

            params = {
                "source_uri": row["source_uri"],
                "target_uri": row["target_uri"],
                "relationship_type": rule["relationship_type"],
                "rule_name": rule["name"],
                "relationship_uri": rule.get("relationship_uri"),
                "definition": rule.get("definition"),
                "cardinality": row.get("cardinality") or "0..*",
                "requirement": row.get("requirement"),
                "structure_uri": row["structure_uri"],
                "materialized_path": [
                    rule["source_property"],
                    row["structure_uri"],
                    rule["target_property"],
                ],
                "relationship_properties_json": json.dumps(properties, sort_keys=True),
                "source_documents": row.get("source_documents") or [],
                "defined_in": row.get("defined_in") or [],
                "extended_by": row.get("extended_by") or [],
            }
            result = db.execute_cypher(create_query, params=params, name="application_projection_create") or []
            projected_count += result[0].get("projected", 0) if result else 0

        if rule.get("suppress_structure_class", True):
            db.execute_cypher(
                suppress_query,
                params={"structure_class": rule["structure_class"]},
                name="application_projection_suppress",
            )
        applied_rules.append(rule["name"])

    configured_suppressed = 0
    if standalone_structures:
        rows = db.execute_cypher(
            suppress_configured_query,
            params={"structure_classes": standalone_structures},
            name="application_projection_suppress_configured",
        ) or []
        configured_suppressed = rows[0].get("suppressed", 0) if rows else 0

    return {
        "projected_relationships": projected_count,
        "applied_rules": applied_rules,
        "skipped_rules": skipped_rules,
        "configured_structural_classes_suppressed": configured_suppressed,
    }
