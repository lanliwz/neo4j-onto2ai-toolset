import unittest
from unittest.mock import patch

from neo4j_onto2ai_toolset.onto2ai_mcp import (
    _generate_pydantic_strict,
    extract_domain_subset,
    generate_neo4j_schema_description,
    generate_schema_code,
    MATERIALIZED_SCHEMA_OUTGOING_QUERY,
    MATERIALIZED_SCHEMA_QUERY,
    _neo4j_label_key_for_uri,
    preview_concept_neighborhood,
    search_ontology_concepts,
)
from neo4j_onto2ai_toolset.onto2ai_core.schema_types import (
    DataModel,
    Node,
    Relationship,
)


class MaterializedSchemaQueryTests(unittest.TestCase):
    def test_materialized_schema_query_includes_modeller_incoming_branch(self):
        self.assertIn(
            "Incoming relationships from other classes to the requested class",
            MATERIALIZED_SCHEMA_QUERY,
        )
        self.assertIn("MATCH (source:owl__Class)-[r]->(c)", MATERIALIZED_SCHEMA_QUERY)
        self.assertIn('type(r) <> "rdfs__subClassOf"', MATERIALIZED_SCHEMA_QUERY)

    def test_outgoing_query_remains_generation_safe(self):
        self.assertNotIn(
            "Incoming relationships from other classes to the requested class",
            MATERIALIZED_SCHEMA_OUTGOING_QUERY,
        )
        self.assertNotIn(
            "MATCH (source:owl__Class)-[r]->(c)",
            MATERIALIZED_SCHEMA_OUTGOING_QUERY,
        )
        self.assertIn(
            "coalesce(target.suppress_from_application, false) = false",
            MATERIALIZED_SCHEMA_OUTGOING_QUERY,
        )

    def test_materialized_schema_query_returns_hybrid_provenance(self):
        self.assertIn(
            "coalesce(r.rdfs__label, type(r)) AS RelLabel",
            MATERIALIZED_SCHEMA_QUERY,
        )
        self.assertIn("r.sourceDocuments AS SourceDocuments", MATERIALIZED_SCHEMA_QUERY)
        self.assertIn("r.definedIn AS DefinedIn", MATERIALIZED_SCHEMA_QUERY)
        self.assertIn("r.extendedBy AS ExtendedBy", MATERIALIZED_SCHEMA_QUERY)

    def test_materialized_schema_query_returns_union_range_metadata(self):
        self.assertIn("r.range_kind AS RangeKind", MATERIALIZED_SCHEMA_QUERY)
        self.assertIn("r.range_members AS RangeMembers", MATERIALIZED_SCHEMA_QUERY)
        self.assertIn(
            'NOT target.uri =~ "^N[0-9a-f]{32}$"',
            MATERIALIZED_SCHEMA_OUTGOING_QUERY,
        )

    def test_pydantic_generation_combines_union_targets_without_changing_cardinality(self):
        model = DataModel(
            nodes=[
                Node(label="Role"),
                Node(label="Composition"),
                Node(label="Situation"),
            ],
            relationships=[
                Relationship(
                    type="isObjectRoleIn",
                    start_node_label="Role",
                    end_node_label="Composition",
                    cardinality="0..*",
                    range_kind="union",
                ),
                Relationship(
                    type="isObjectRoleIn",
                    start_node_label="Role",
                    end_node_label="Situation",
                    cardinality="0..*",
                    range_kind="union",
                ),
            ],
        )

        generated = _generate_pydantic_strict(model)

        self.assertIn(
            "is_object_role_in: List[Composition | Situation]", generated
        )

    def test_pydantic_generation_uses_most_specific_duplicate_range(self):
        model = DataModel(
            nodes=[
                Node(label="crypto provider"),
                Node(label="party"),
                Node(label="agent"),
            ],
            relationships=[
                Relationship(
                    type="isPlayedBy",
                    start_node_label="crypto provider",
                    end_node_label="agent",
                    cardinality="0..*",
                ),
                Relationship(
                    type="isPlayedBy",
                    start_node_label="crypto provider",
                    end_node_label="party",
                    cardinality="0..*",
                ),
                Relationship(
                    type="rdfs__subClassOf",
                    start_node_label="party",
                    end_node_label="agent",
                ),
            ],
        )

        generated = _generate_pydantic_strict(model)

        self.assertIn("is_played_by: List[Party]", generated)
        self.assertNotIn("is_played_by: List[Agent]", generated)

    def test_source_ontology_mcp_tools_are_registered_callables(self):
        self.assertTrue(callable(search_ontology_concepts))
        self.assertTrue(callable(preview_concept_neighborhood))
        self.assertTrue(callable(extract_domain_subset))

    def test_source_search_handles_lists_without_ranking_provenance_fields(self):
        import inspect

        search_source = inspect.getsource(search_ontology_concepts)

        self.assertIn("apoc.convert.toJson(n[k])", search_source)
        self.assertIn('NOT k IN ["sourceDocuments", "definedIn", "extendedBy"]', search_source)
        self.assertNotIn("toString(n[k])", search_source)

    def test_named_individual_label_key_uses_canonical_prefixes(self):
        self.assertEqual(
            _neo4j_label_key_for_uri(
                "https://www.omg.org/spec/LCC/Countries/CountryRepresentation/Country"
            ),
            "l_cr__Country",
        )
        self.assertEqual(
            _neo4j_label_key_for_uri(
                "https://spec.edmcouncil.org/fibo/ontology/FND/Places/Addresses/SecondaryUnitDesignator"
            ),
            "fnd_plc_adr__SecondaryUnitDesignator",
        )

    def test_enum_extraction_supports_rdflib_neo4j_label_typed_individuals(self):
        import inspect
        import neo4j_onto2ai_toolset.onto2ai_mcp as onto2ai_mcp

        extract_source = inspect.getsource(onto2ai_mcp.extract_data_model)
        constraint_source = inspect.getsource(onto2ai_mcp.generate_neo4j_schema_constraint)

        self.assertIn("enumLabel IN labels(i)", extract_source)
        self.assertIn("class_keys", extract_source)
        self.assertIn("enumLabel IN labels(i)", constraint_source)
        self.assertIn("class_keys", constraint_source)

    def test_constraint_generation_preserves_unique_property_metadata(self):
        import inspect
        import neo4j_onto2ai_toolset.onto2ai_mcp as onto2ai_mcp

        constraint_source = inspect.getsource(onto2ai_mcp.generate_neo4j_schema_constraint)

        self.assertIn("coalesce(r.unique, false) as prop_unique", constraint_source)
        self.assertIn('"unique_properties": set()', constraint_source)
        self.assertIn("REQUIRE n.`{prop_name}` IS UNIQUE", constraint_source)


class SourceConceptPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_attaches_datatype_properties_to_source_class(self):
        class FakeDatabase:
            def execute_cypher(self, query, params=None, name=None):
                if name == "mcp_preview_concept_seed":
                    return [
                        {
                            "label": "Account",
                            "uri": "urn:test:Account",
                            "definition": "A financial account.",
                            "source_documents": ["urn:doc:base", "urn:doc:extension"],
                            "defined_in": ["urn:doc:base"],
                            "extended_by": ["urn:doc:extension"],
                        }
                    ]
                if name == "mcp_preview_concept_neighborhood":
                    return [
                        {
                            "SourceClassLabel": "Account",
                            "SourceClassURI": "urn:test:Account",
                            "SourceClassDef": "A financial account.",
                            "RelType": "accountNumber",
                            "RelURI": "urn:test:accountNumber",
                            "RelDef": "The account identifier.",
                            "Cardinality": "1",
                            "Requirement": "Mandatory",
                            "Unique": True,
                            "PropMetaType": "owl__DatatypeProperty",
                            "TargetClassLabel": "string",
                            "TargetClassURI": "http://www.w3.org/2001/XMLSchema#string",
                            "TargetClassDef": None,
                        },
                        {
                            "SourceClassLabel": "Account",
                            "SourceClassURI": "urn:test:Account",
                            "SourceClassDef": "A financial account.",
                            "RelType": "hasOwner",
                            "RelLabel": "has owner",
                            "RelURI": "urn:test:hasOwner",
                            "RelDef": "Connects an account to its owner.",
                            "Cardinality": "1..*",
                            "Requirement": "Mandatory",
                            "Unique": False,
                            "PropMetaType": "owl__ObjectProperty",
                            "TargetClassLabel": "Party",
                            "TargetClassURI": "urn:test:Party",
                            "TargetClassDef": "A person or organization.",
                            "SourceDocuments": ["urn:doc:base", "urn:doc:extension"],
                            "DefinedIn": ["urn:doc:base"],
                            "ExtendedBy": ["urn:doc:extension"],
                            "RangeKind": "union",
                            "RangeMembers": ["urn:test:Party", "urn:test:Organization"],
                        },
                    ]
                raise AssertionError(f"Unexpected query name: {name}")

            def close(self):
                return None

        with patch(
            "neo4j_onto2ai_toolset.onto2ai_tool_config.get_staging_db",
            return_value=FakeDatabase(),
        ):
            result = await preview_concept_neighborhood("Account", database="source")

        classes = {item["label"]: item for item in result["classes"]}
        self.assertEqual(classes["Account"]["properties"][0]["name"], "accountNumber")
        self.assertTrue(classes["Account"]["properties"][0]["unique"])
        self.assertNotIn("string", classes)
        self.assertIn("Party", classes)
        self.assertEqual(result["relationships"][0]["relationship_type"], "hasOwner")
        self.assertEqual(result["relationships"][0]["relationship_label"], "has owner")
        self.assertEqual(classes["Account"]["defined_in"], ["urn:doc:base"])
        self.assertEqual(
            result["relationships"][0]["extended_by"], ["urn:doc:extension"]
        )
        self.assertEqual(result["relationships"][0]["range_kind"], "union")


class GraphSchemaGenerationTests(unittest.IsolatedAsyncioTestCase):
    @patch("neo4j_onto2ai_toolset.onto2ai_mcp.extract_data_model")
    async def test_graph_schema_matches_full_description(self, extract):
        extract.return_value = DataModel(nodes=[Node(label="Account")])

        result = await generate_schema_code(target_type="graph_schema", database="stagingdb")
        description = await generate_neo4j_schema_description(database="stagingdb")

        self.assertEqual(result, description)
        self.assertIn("## Section 5: Enumeration Members", result)

    @patch("neo4j_onto2ai_toolset.onto2ai_mcp.extract_data_model")
    async def test_graph_schema_passes_class_scope_to_extractor(self, extract):
        extract.return_value = DataModel(nodes=[Node(label="Account")])

        result = await generate_schema_code(["Account"], "graph_schema", "stagingdb")

        extract.assert_awaited_once_with(["Account"], database="stagingdb")
        self.assertIn("| Account |", result)


if __name__ == "__main__":
    unittest.main()
