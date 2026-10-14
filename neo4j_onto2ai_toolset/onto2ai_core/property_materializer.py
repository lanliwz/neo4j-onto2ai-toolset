from neo4j_onto2ai_toolset.onto2ai_utility import Neo4jDatabase
from neo4j_onto2ai_toolset.onto2ai_logger_config import logger


RDF_LIST_MAX_DEPTH = 100


def _expand_class_expression(expression_variable: str) -> str:
    """Expand a direct target or an owl:unionOf RDF list safely."""
    return f"""
    CALL ({expression_variable}) {{
      WITH {expression_variable}
      WHERE NOT ({expression_variable})-[:owl__unionOf]->()
      RETURN {expression_variable} AS targetNode,
             null AS rangeKind,
             [{expression_variable}.uri] AS rangeMembers

      UNION

      WITH {expression_variable}
      MATCH ({expression_variable})-[:owl__unionOf]->(listHead)
      CALL apoc.path.expandConfig(listHead, {{
        relationshipFilter: "rdf__rest>",
        minLevel: 0,
        maxLevel: {RDF_LIST_MAX_DEPTH},
        uniqueness: "NODE_GLOBAL",
        bfs: true
      }}) YIELD path
      WITH last(nodes(path)) AS listCell
      MATCH (listCell)-[:rdf__first]->(member:Resource)
      WITH collect(DISTINCT member) AS members
      UNWIND members AS targetNode
      RETURN targetNode,
             "union" AS rangeKind,
             apoc.coll.sort([member IN members | member.uri]) AS rangeMembers
    }}
    """

def normalize_xsd_primitive_datatypes(db: Neo4jDatabase):
    """
    Ensure primitive XSD datatype resources are materialized as rdfs__Datatype
    nodes with a human-readable rdfs__label such as 'string' or 'integer'.
    """
    normalize_query = """
    MATCH (n:Resource)
    WHERE n.uri STARTS WITH 'http://www.w3.org/2001/XMLSchema#'
    WITH n, last(split(n.uri, '#')) AS primitive_name
    SET n:rdfs__Datatype,
        n.rdfs__label = primitive_name
    """
    db.execute_cypher(normalize_query, name="normalize_xsd_primitive_datatypes")

def materialize_properties(db: Neo4jDatabase, property_meta_type: str):
    """
    Generic function to materialize OWL properties (Object or Datatype) as native Neo4j relationships.
    property_meta_type: 'owl__ObjectProperty' or 'owl__DatatypeProperty'
    """
    is_object_prop = (property_meta_type == 'owl__ObjectProperty')
    prop_label = "ObjectProperty" if is_object_prop else "DatatypeProperty"
    
    # Common Cardinality and Requirement calculation block
    CARDINALITY_LOGIC = """
         CASE 
           WHEN res.owl__cardinality IS NOT NULL THEN toString(res.owl__cardinality)
           WHEN res.owl__qualifiedCardinality IS NOT NULL THEN toString(res.owl__qualifiedCardinality)
           WHEN res.owl__minCardinality IS NOT NULL OR res.owl__maxCardinality IS NOT NULL OR res.owl__minQualifiedCardinality IS NOT NULL OR res.owl__maxQualifiedCardinality IS NOT NULL OR hasSome
           THEN 
             coalesce(toString(res.owl__minCardinality), toString(res.owl__minQualifiedCardinality), CASE WHEN hasSome THEN "1" ELSE "0" END) + 
             ".." + 
             coalesce(toString(res.owl__maxCardinality), toString(res.owl__maxQualifiedCardinality), 
                      CASE WHEN onp:owl__FunctionalProperty THEN "1" ELSE "*" END)
           ELSE 
             CASE WHEN onp:owl__FunctionalProperty THEN "0..1" ELSE "0..*" END
         END AS cardinality
    
    WITH n, relType, onp, res, targetNode, rangeKind, rangeMembers, relSources, cardinality,
         CASE 
           WHEN cardinality = "1" THEN "Mandatory"
           WHEN cardinality STARTS WITH "0.." THEN "Optional"
           WHEN cardinality CONTAINS ".." THEN 
             CASE WHEN split(cardinality, "..")[0] = "0" THEN "Optional" ELSE "Mandatory" END
           WHEN cardinality = "0" THEN "Optional"
           ELSE "Mandatory" 
         END AS requirement
    """

    # 1. Materialize relationships from rdfs:domain and rdfs:range
    domain_range_query = f"""
    MATCH (n:owl__Class)<-[d:rdfs__domain]-(op:{property_meta_type})-[r:rdfs__range]->(c:Resource)
    {_expand_class_expression("c")}
    WITH n, op, c, d, r,
         targetNode, rangeKind, rangeMembers,
         last(split(last(split(op.uri, '#')), '/')) AS relType
    WITH n, relType, op, c, d, r, targetNode, rangeKind, rangeMembers,
         CASE WHEN op:owl__FunctionalProperty THEN "0..1" ELSE "0..*" END AS cardinality,
         apoc.coll.toSet(
           coalesce(op.sourceDocuments, []) +
           coalesce(d.sourceDocuments, []) +
           coalesce(r.sourceDocuments, [])
         ) AS relSources
    WITH n, relType, op, c, d, r, targetNode, rangeKind, rangeMembers, cardinality, relSources,
         CASE WHEN cardinality STARTS WITH "0" THEN "Optional" ELSE "Mandatory" END AS requirement
    CALL apoc.merge.relationship(n, relType, {{uri: op.uri}}, {{}}, targetNode, {{}})
    YIELD rel
    SET rel += properties(op),
        rel.inferred = true,
        rel.cardinality = cardinality,
        rel.requirement = requirement,
        rel.unique = CASE
          WHEN '{property_meta_type}' = 'owl__DatatypeProperty'
            AND toLower(coalesce(op.skos__definition, '')) CONTAINS 'unique identifier'
          THEN true
          ELSE coalesce(rel.unique, false)
        END,
        rel.materialized = true,
        rel.property_type = '{property_meta_type}',
        rel.inferred_by = 'domain-range',
        rel.range_kind = rangeKind,
        rel.range_members = CASE WHEN rangeKind = "union" THEN rangeMembers ELSE null END,
        rel.sourceDocuments = relSources,
        rel.definedIn = coalesce(op.definedIn, []),
        rel.extendedBy = [source IN relSources WHERE NOT source IN coalesce(op.definedIn, [])]
    DELETE d, r
    """

    # 2. Materialize relationships from OWL Restrictions
    restriction_query = f"""
    MATCH (n:owl__Class)-[sub:rdfs__subClassOf]->(res:owl__Restriction)-[on_property:owl__onProperty]->(onp:{property_meta_type})
    OPTIONAL MATCH (res)-[value_rel:owl__someValuesFrom|owl__allValuesFrom|owl__onClass|owl__onDataRange]->(des:Resource)
    OPTIONAL MATCH (res)-[r_some:owl__someValuesFrom]->()

    WITH n, onp, des, res, r_some IS NOT NULL AS hasSome,
         apoc.coll.toSet(
           coalesce(onp.sourceDocuments, []) +
           coalesce(res.sourceDocuments, []) +
           coalesce(sub.sourceDocuments, []) +
           coalesce(on_property.sourceDocuments, []) +
           coalesce(value_rel.sourceDocuments, [])
         ) AS relSources,
         last(split(last(split(onp.uri, '#')), '/')) AS relType
    
    WITH n, relType, onp, res, hasSome, relSources,
         coalesce(des, head([target IN [(onp)-[:rdfs__range]->(t) | t] | target])) AS targetExpression
         
    WHERE targetExpression IS NOT NULL

    {_expand_class_expression("targetExpression")}
    
    WITH n, relType, onp, res, targetNode, rangeKind, rangeMembers, hasSome, relSources,
    {CARDINALITY_LOGIC}

    CALL apoc.merge.relationship(n, relType, {{uri: onp.uri}}, {{}}, targetNode, {{}})
    YIELD rel
    SET rel += properties(onp),
        rel.inferred = true,
        rel.cardinality = cardinality,
        rel.requirement = requirement,
        rel.unique = CASE
          WHEN '{property_meta_type}' = 'owl__DatatypeProperty'
            AND toLower(coalesce(onp.skos__definition, '')) CONTAINS 'unique identifier'
          THEN true
          ELSE coalesce(rel.unique, false)
        END,
        rel.materialized = true,
        rel.property_type = '{property_meta_type}',
        rel.inferred_by = 'restriction',
        rel.range_kind = rangeKind,
        rel.range_members = CASE WHEN rangeKind = "union" THEN rangeMembers ELSE null END,
        rel.sourceDocuments = relSources,
        rel.definedIn = coalesce(onp.definedIn, []),
        rel.extendedBy = [source IN relSources WHERE NOT source IN coalesce(onp.definedIn, [])]
    
    WITH res
    SET res.materialized = true
    RETURN count(*)
    """

    db.execute_cypher(domain_range_query, name=f"materialize_{prop_label}_domain_range")
    db.execute_cypher(restriction_query, name=f"materialize_{prop_label}_restrictions")
    normalize_xsd_primitive_datatypes(db)

def cleanup_duplicate_relationships(db: Neo4jDatabase):
    """
    Remove duplicate relationships between nodes where the URI and type are identical,
    focusing only on materialized relationships.
    """
    cleanup_query = """
    MATCH (a)-[r {materialized: true}]->(b)
    WITH a, b, type(r) AS relType, r.uri AS relUri, COLLECT(r) AS rels
    WHERE size(rels) > 1
    UNWIND rels[1..] AS toDelete
    DELETE toDelete
    RETURN count(toDelete) AS deletedCount
    """
    results = db.execute_cypher(cleanup_query, name="cleanup_duplicate_relationships")
    deleted_count = 0
    if results:
        deleted_count = results[0].get('deletedCount', 0)
    logger.info(f"Cleanup finished. Deleted {deleted_count} duplicate relationships.")

if __name__ == "__main__":
    from neo4j_onto2ai_toolset.onto2ai_tool_config import semanticdb
    materialize_properties(semanticdb, 'owl__ObjectProperty')
    materialize_properties(semanticdb, 'owl__DatatypeProperty')
    cleanup_duplicate_relationships(semanticdb)
