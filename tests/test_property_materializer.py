import unittest

from neo4j_onto2ai_toolset.onto2ai_core.property_materializer import (
    RDF_LIST_MAX_DEPTH,
    materialize_properties,
)


class PropertyMaterializerTests(unittest.TestCase):
    def test_materialized_relationships_preserve_source_provenance(self):
        class FakeDatabase:
            def __init__(self):
                self.calls = []

            def execute_cypher(self, query, params=None, *, name=None):
                self.calls.append((query, params, name))
                return []

        database = FakeDatabase()
        materialize_properties(database, "owl__ObjectProperty")

        domain_range_query = database.calls[0][0]
        restriction_query = database.calls[1][0]
        for query in (domain_range_query, restriction_query):
            self.assertIn("rel.sourceDocuments = relSources", query)
            self.assertIn("rel.definedIn = coalesce", query)
            self.assertIn("rel.extendedBy =", query)
            self.assertIn('uniqueness: "NODE_GLOBAL"', query)
            self.assertIn(f"maxLevel: {RDF_LIST_MAX_DEPTH}", query)
            self.assertIn('relationshipFilter: "rdf__rest>"', query)
            self.assertIn("rel.range_kind = rangeKind", query)
            self.assertIn("rel.range_members = CASE", query)

        self.assertIn("coalesce(d.sourceDocuments, [])", domain_range_query)
        self.assertIn("coalesce(r.sourceDocuments, [])", domain_range_query)
        self.assertIn("coalesce(sub.sourceDocuments, [])", restriction_query)
        self.assertIn("coalesce(on_property.sourceDocuments, [])", restriction_query)
        self.assertIn("coalesce(value_rel.sourceDocuments, [])", restriction_query)
        self.assertIn("NOT (c)-[:owl__unionOf]->()", domain_range_query)
        self.assertIn(
            "NOT (targetExpression)-[:owl__unionOf]->()", restriction_query
        )


if __name__ == "__main__":
    unittest.main()
