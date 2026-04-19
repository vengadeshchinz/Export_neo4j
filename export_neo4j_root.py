from neo4j import GraphDatabase

driver = GraphDatabase.driver(
    'bolt://15.223.123.75:7688',
    auth=('neo4j', 'epcs2@1234')
)

# ══════════════════════════════════════════════════════════════════
# CONFIGURATION — set the labels you want to export as roots.
# Leave this list EMPTY to export ALL root nodes (original behavior).
# Add one or more labels to export only those specific root subtrees.
#
# Examples:
#   EXPORT_ROOT_LABELS = []                          # export everything
#   EXPORT_ROOT_LABELS = ['root1']           # only IntentLibrary tree
#   EXPORT_ROOT_LABELS = ['root1', 'root2']  # multiple roots
# ══════════════════════════════════════════════════════════════════
EXPORT_ROOT_LABELS = ['']   # <-- change this


def format_props(props):
    if not props:
        return ''
    parts = []
    for k, v in props.items():
        if isinstance(v, str):
            v_escaped = v.replace("\\", "\\\\").replace("'", "\\'")
            parts.append(f"{k}: '{v_escaped}'")
        elif isinstance(v, bool):
            parts.append(f"{k}: {'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            parts.append(f"{k}: {v}")
        elif isinstance(v, list):
            items = ', '.join([
                f"'{str(i).replace(chr(39), chr(92)+chr(39))}'"
                if isinstance(i, str) else str(i)
                for i in v
            ])
            parts.append(f"{k}: [{items}]")
        else:
            parts.append(f"{k}: '{str(v)}'")
    return '{' + ', '.join(parts) + '}'


def safe_var(nid):
    return f"n_{nid}"


def get_all_connected_nodes(session, start_ids):
    visited  = set(start_ids)
    frontier = set(start_ids)
    level    = 0

    while frontier:
        level += 1
        print(f'  Level {level}: exploring {len(frontier)} nodes ...')
        result = session.run('''
            UNWIND $ids AS nid
            MATCH (n)-[r]-(m)
            WHERE id(n) = nid
            RETURN DISTINCT id(m) AS mid
        ''', ids=list(frontier))

        next_frontier = set()
        for record in result:
            mid = record['mid']
            if mid not in visited:
                visited.add(mid)
                next_frontier.add(mid)

        frontier = next_frontier

    return visited


def fetch_root_ids(session):
    """
    Returns root node IDs based on EXPORT_ROOT_LABELS config.
    - If EXPORT_ROOT_LABELS is empty  → all nodes with no incoming relationships.
    - If EXPORT_ROOT_LABELS has labels → only nodes matching those labels
      that also have no incoming relationships.
    """
    if not EXPORT_ROOT_LABELS:
        print('\n[1/5] Fetching ALL root nodes (no incoming relationships) ...')
        result = session.run('''
            MATCH (n)
            WHERE NOT (()-[]->(n))
            RETURN id(n) AS nid, labels(n) AS labels, properties(n) AS props
        ''')
    else:
        label_filter = ' OR '.join([f"'{lbl}' IN labels(n)" for lbl in EXPORT_ROOT_LABELS])
        print(f'\n[1/5] Fetching root nodes for labels: {EXPORT_ROOT_LABELS} ...')
        result = session.run(f'''
            MATCH (n)
            WHERE NOT (()-[]->(n)) AND ({label_filter})
            RETURN id(n) AS nid, labels(n) AS labels, properties(n) AS props
        ''')

    root_records = list(result)
    root_ids     = [r['nid'] for r in root_records]

    print(f'      Root nodes found: {len(root_ids)}')
    for r in root_records:
        print(f'        - {r["labels"]} | props: {dict(r["props"])}')

    if not root_ids:
        if EXPORT_ROOT_LABELS:
            print(f'\n  [!] WARNING: No root nodes found for labels {EXPORT_ROOT_LABELS}.')
            print('      Possible reasons:')
            print('      - The label name is wrong (case-sensitive).')
            print('      - Nodes with this label have incoming relationships (not a root).')
            print('      - The nodes do not exist in the database.')
        else:
            print('\n  [!] WARNING: No root nodes found at all — graph may be cyclic.')

    return root_ids, root_records


def export_cql():
    with driver.session() as session:

        cql_lines     = []
        node_map      = {}
        written_nodes = set()
        written_rels  = set()

        # ══════════════════════════════════════════════
        # STEP 1 – Fetch root nodes (filtered or all)
        # ══════════════════════════════════════════════
        root_ids, root_records = fetch_root_ids(session)

        if not root_ids:
            print('\nNothing to export. Exiting.')
            return

        # ══════════════════════════════════════════════
        # STEP 2 – Recursive traversal from roots
        # ══════════════════════════════════════════════
        print('\n[2/5] Traversing connected nodes recursively ...')
        all_node_ids  = get_all_connected_nodes(session, root_ids)
        node_ids_list = list(all_node_ids)
        print(f'      Total nodes collected: {len(all_node_ids)}')

        # ══════════════════════════════════════════════
        # STEP 3 – Write NODE CQL
        # ══════════════════════════════════════════════
        print('\n[3/5] Writing NODE CQL statements ...')
        cql_lines.append('// ==============================================')
        cql_lines.append('// NODES')
        cql_lines.append('// ==============================================')
        cql_lines.append('')

        batch_size = 200
        for i in range(0, len(node_ids_list), batch_size):
            batch  = node_ids_list[i:i+batch_size]
            result = session.run('''
                UNWIND $ids AS nid
                MATCH (n) WHERE id(n) = nid
                RETURN id(n) AS nid, labels(n) AS labels, properties(n) AS props
            ''', ids=batch)

            for record in result:
                nid       = record['nid']
                labels    = record['labels']
                props     = dict(record['props'])
                label_str = ':'.join(labels) if labels else 'Node'
                props_str = format_props(props)
                var       = safe_var(nid)

                node_map[nid] = {
                    'labels'    : labels,
                    'label_str' : label_str,
                    'props'     : props,
                    'props_str' : props_str
                }

                if props_str:
                    cql_lines.append(f'MERGE ({var}:{label_str} {props_str});')
                else:
                    cql_lines.append(f'MERGE ({var}:{label_str});')

                written_nodes.add(nid)

            print(f'      Nodes written so far: {len(written_nodes)}', end='\r')

        print(f'\n      Total nodes written: {len(written_nodes)}')

        # ══════════════════════════════════════════════
        # STEP 4 – Write RELATIONSHIP CQL
        # ══════════════════════════════════════════════
        print('\n[4/5] Writing RELATIONSHIP CQL statements ...')
        cql_lines.append('')
        cql_lines.append('// ==============================================')
        cql_lines.append('// RELATIONSHIPS')
        cql_lines.append('// ==============================================')
        cql_lines.append('')

        rel_type_summary = set()

        for i in range(0, len(node_ids_list), batch_size):
            batch  = node_ids_list[i:i+batch_size]
            result = session.run('''
                UNWIND $ids AS nid
                MATCH (a)-[r]->(b)
                WHERE id(a) = nid
                RETURN DISTINCT
                    id(r)           AS rid,
                    id(a)           AS from_id,
                    labels(a)       AS from_labels,
                    properties(a)   AS from_props,
                    id(b)           AS to_id,
                    labels(b)       AS to_labels,
                    properties(b)   AS to_props,
                    type(r)         AS rel_type,
                    properties(r)   AS rel_props
            ''', ids=batch)

            for record in result:
                rid = record['rid']
                if rid in written_rels:
                    continue
                written_rels.add(rid)

                from_id    = record['from_id']
                to_id      = record['to_id']
                rel_type   = record['rel_type']
                rel_props  = format_props(dict(record['rel_props']))

                from_labels = ':'.join(record['from_labels']) if record['from_labels'] else 'Node'
                to_labels   = ':'.join(record['to_labels'])   if record['to_labels']   else 'Node'
                from_props  = format_props(dict(record['from_props']))
                to_props    = format_props(dict(record['to_props']))

                rel_type_summary.add(rel_type)

                rel_str = f'-[:{rel_type} {rel_props}]->' if rel_props else f'-[:{rel_type}]->'

                match_a = (
                    f'MATCH (a:{from_labels} {from_props})'
                    if from_props
                    else f'MATCH (a:{from_labels}) WHERE id(a) = {from_id}'
                )
                match_b = (
                    f'MATCH (b:{to_labels} {to_props})'
                    if to_props
                    else f'MATCH (b:{to_labels}) WHERE id(b) = {to_id}'
                )

                cql_lines.append(f'{match_a} {match_b} MERGE (a){rel_str}(b);')

            print(f'      Relationships written so far: {len(written_rels)}', end='\r')

        print(f'\n      Total relationships written: {len(written_rels)}')

        # ══════════════════════════════════════════════
        # STEP 5 – Save file
        # ══════════════════════════════════════════════
        print('\n[5/5] Saving CQL file ...')

        # Auto-name the file based on selected labels
        if EXPORT_ROOT_LABELS:
            suffix = '_'.join(EXPORT_ROOT_LABELS)
            output_path = f'C:/Users/SRI/export_{suffix}.cql'
        else:
            output_path = 'C:/Users/SRI/export_full.cql'

        with open(output_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(cql_lines))

        filter_desc = ', '.join(EXPORT_ROOT_LABELS) if EXPORT_ROOT_LABELS else 'ALL (no filter)'

        print('')
        print('╔══════════════════════════════════════════╗')
        print('║           EXPORT COMPLETE!               ║')
        print('╠══════════════════════════════════════════╣')
        print(f'║  Filter labels         : {filter_desc[:16]:<16} ║')
        print(f'║  Root nodes found      : {len(root_ids):<16} ║')
        print(f'║  Nodes exported        : {len(written_nodes):<16} ║')
        print(f'║  Relationships exported: {len(written_rels):<16} ║')
        print(f'║  Relationship types    : {len(rel_type_summary):<16} ║')
        print('╠══════════════════════════════════════════╣')
        print(f'║  Types: {str(rel_type_summary)[:33]:<33} ║')
        print('╠══════════════════════════════════════════╣')
        print(f'║  Output: {output_path[:40]:<40} ║')
        print('╚══════════════════════════════════════════╝')


export_cql()
driver.close()
