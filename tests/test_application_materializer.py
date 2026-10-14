import tempfile
import unittest
from pathlib import Path

from neo4j_onto2ai_toolset.onto2ai_core.application_materializer import (
    load_materialization_rules,
    load_suppressed_structural_classes,
    materialize_application_relationships,
    project_data_model,
)
from neo4j_onto2ai_toolset.onto2ai_core.schema_types import (
    DataModel,
    Node,
    Property,
    Relationship,
)
from neo4j_onto2ai_toolset.onto2ai_mcp import _generate_pydantic_strict


SITUATION_URI = "https://www.omg.org/spec/Commons/PartiesAndSituations/Situation"
HAS_ACTOR_URI = "https://www.omg.org/spec/Commons/PartiesAndSituations/hasActor"
HAS_UNDERGOER_URI = "https://www.omg.org/spec/Commons/PartiesAndSituations/hasUndergoer"


def projection_rule():
    return {
        "name": "test-situation",
        "structure_class": SITUATION_URI,
        "source_property": HAS_ACTOR_URI,
        "target_property": HAS_UNDERGOER_URI,
        "relationship_type": "actsOn",
        "relationship_uri": "urn:test:actsOn",
        "definition": "Actor affects undergoer.",
        "include_properties": "all",
        "suppress_structure_class": True,
    }


class ApplicationProjectionTests(unittest.TestCase):
    def test_projection_collapses_structure_and_preserves_edge_properties(self):
        model = DataModel(
            nodes=[
                Node(label="actor", uri="urn:test:Actor"),
                Node(
                    label="situation",
                    uri=SITUATION_URI,
                    properties=[
                        Property(
                            name="effectiveDate",
                            type="date",
                            cardinality="0..1",
                            uri="urn:test:effectiveDate",
                        )
                    ],
                ),
                Node(label="undergoer", uri="urn:test:Undergoer"),
            ],
            relationships=[
                Relationship(
                    type="hasActor",
                    uri=HAS_ACTOR_URI,
                    start_node_label="situation",
                    end_node_label="actor",
                ),
                Relationship(
                    type="hasUndergoer",
                    uri=HAS_UNDERGOER_URI,
                    start_node_label="situation",
                    end_node_label="undergoer",
                    cardinality="0..*",
                ),
            ],
        )

        projected = project_data_model(model, [projection_rule()])

        self.assertEqual({node.label for node in projected.nodes}, {"actor", "undergoer"})
        self.assertEqual(len(projected.relationships), 1)
        relationship = projected.relationships[0]
        self.assertEqual(relationship.type, "actsOn")
        self.assertEqual(relationship.start_node_label, "actor")
        self.assertEqual(relationship.end_node_label, "undergoer")
        self.assertTrue(relationship.application_materialized)
        self.assertEqual(relationship.materialized_from, SITUATION_URI)
        self.assertEqual(relationship.properties[0].name, "effectiveDate")

        generated = _generate_pydantic_strict(projected)
        self.assertIn("class ActsOnToUndergoerEdge(BaseModel):", generated)
        self.assertIn("effective_date: Optional[date]", generated)
        self.assertIn("acts_on: List[ActsOnToUndergoerEdge]", generated)
        self.assertNotIn("class Situation", generated)

    def test_incomplete_projection_keeps_structure_node(self):
        model = DataModel(nodes=[Node(label="situation", uri=SITUATION_URI)])

        self.assertIs(project_data_model(model, [projection_rule()]), model)

    def test_config_loader_rejects_incomplete_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "projection.yaml"
            path.write_text(
                "relationship_materializations:\n  - name: incomplete\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "missing"):
                load_materialization_rules(path)

    def test_config_loader_reads_explicit_structural_suppression(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "projection.yaml"
            path.write_text(
                "suppressed_structural_classes:\n  - urn:test:Composition\n",
                encoding="utf-8",
            )

            self.assertEqual(
                load_suppressed_structural_classes(path),
                ["urn:test:Composition"],
            )


class FakeDatabase:
    def __init__(self, endpoint_rows):
        self.endpoint_rows = endpoint_rows
        self.calls = []

    def execute_cypher(self, query, params=None, name=None):
        self.calls.append((name, query, params))
        if name == "application_projection_endpoints":
            return self.endpoint_rows
        if name == "application_projection_create":
            return [{"projected": 1}]
        return []


class ApplicationDatabaseMaterializationTests(unittest.TestCase):
    def test_database_projection_persists_edge_schema_and_suppression(self):
        database = FakeDatabase(
            [
                {
                    "structure_uri": SITUATION_URI,
                    "source_uri": "urn:test:Actor",
                    "target_uri": "urn:test:Undergoer",
                    "cardinality": "0..*",
                    "requirement": "Optional",
                    "relationship_properties": [
                        {
                            "name": "effectiveDate",
                            "uri": "urn:test:effectiveDate",
                            "type": "date",
                            "cardinality": "0..1",
                        }
                    ],
                }
            ]
        )

        result = materialize_application_relationships(database, [projection_rule()])

        self.assertEqual(result["projected_relationships"], 1)
        names = [name for name, _, _ in database.calls]
        self.assertIn("application_projection_create", names)
        self.assertIn("application_projection_suppress", names)
        endpoint_query = next(
            query
            for name, query, _ in database.calls
            if name == "application_projection_endpoints"
        )
        self.assertIn("rdfs__subClassOf*0..20", endpoint_query)
        create_params = next(
            params
            for name, _, params in database.calls
            if name == "application_projection_create"
        )
        self.assertIn("effectiveDate", create_params["relationship_properties_json"])

    def test_database_projection_does_not_suppress_when_endpoints_are_missing(self):
        database = FakeDatabase([])

        result = materialize_application_relationships(database, [projection_rule()])

        self.assertEqual(result["projected_relationships"], 0)
        self.assertEqual(result["skipped_rules"], ["test-situation"])
        self.assertNotIn(
            "application_projection_suppress",
            [name for name, _, _ in database.calls],
        )
