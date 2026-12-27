-- v2 → v3. Hold the backfill inputs stable until schema_version commits.
LOCK TABLE sources, nodes, edges, node_sources, edge_sources, chunk_nodes,
    embeddings, entity_embeddings, community_embeddings, fact_versions, fact_status_events
    IN SHARE ROW EXCLUSIVE MODE;

DO $preflight$
BEGIN
    -- Never drop a constraint on the strength of its name alone.
    IF (SELECT count(*) FROM pg_constraint c
        JOIN pg_attribute child ON child.attrelid=c.conrelid AND child.attname='source_id'
        JOIN pg_attribute parent ON parent.attrelid=c.confrelid AND parent.attname='source_id'
        WHERE c.contype='f' AND c.convalidated AND c.confdeltype='c'
          AND c.confrelid='sources'::regclass
          AND c.conkey=ARRAY[child.attnum] AND c.confkey=ARRAY[parent.attnum]
          AND (c.conrelid, c.conname) IN (
              ('node_sources'::regclass, 'node_sources_source_id_fkey'),
              ('edge_sources'::regclass, 'edge_sources_source_id_fkey'))) <> 2 THEN
        RAISE EXCEPTION 'v3: unexpected v2 source foreign keys';
    END IF;

    -- Reject oversized raw keys even if compressible. CREATE INDEX remains the exact fit check.
    IF EXISTS (
        SELECT 1 FROM (
            SELECT source_id AS key_text FROM sources
            UNION ALL SELECT source_id FROM node_sources
            UNION ALL SELECT source_id FROM edge_sources
            UNION ALL SELECT keyword || node_id FROM nodes
            UNION ALL SELECT source_node_id || target_node_id || edge_id FROM edges
            UNION ALL SELECT node_id || coalesce(section_id, '') || chunk_id FROM chunk_nodes
                WHERE evidence_type='direct' AND weight=1.0
        ) keys
        WHERE octet_length(key_text) > current_setting('block_size')::integer / 3
           OR position(decode('00','hex') IN convert_to(key_text, 'UTF8')) > 0
    ) THEN
        RAISE EXCEPTION 'v3: NUL or oversized index key';
    END IF;

    -- Check explicit IDs as well as high water left by deleted rows. Do not consume nextval.
    IF EXISTS (
        SELECT 1 FROM embeddings WHERE vector_id=9223372036854775807
        UNION ALL SELECT 1 FROM entity_embeddings WHERE vector_id=9223372036854775807
        UNION ALL SELECT 1 FROM community_embeddings WHERE vector_id=9223372036854775807
        UNION ALL SELECT 1 FROM fact_versions WHERE fact_id=9223372036854775807
        UNION ALL SELECT 1 FROM fact_status_events WHERE event_id=9223372036854775807
        UNION ALL SELECT 1 FROM pg_sequences
            WHERE schemaname=current_schema AND last_value >= max_value
              AND sequencename IN ('embeddings_vector_id_seq', 'entity_embeddings_vector_id_seq',
                  'community_embeddings_vector_id_seq', 'fact_versions_fact_id_seq',
                  'fact_status_events_event_id_seq')
    ) THEN
        RAISE EXCEPTION 'v3: BIGINT identity exhausted';
    END IF;
END
$preflight$;

CREATE TABLE graph_origins (
    source_id TEXT COLLATE "C" PRIMARY KEY
);
INSERT INTO graph_origins(source_id)
SELECT source_id FROM sources
UNION SELECT source_id FROM node_sources
UNION SELECT source_id FROM edge_sources;

CREATE TABLE node_order (
    node_id TEXT COLLATE "C" PRIMARY KEY REFERENCES nodes(node_id) ON DELETE CASCADE,
    pos BIGINT UNIQUE NOT NULL CHECK (pos > 0)
);
CREATE TABLE edge_order (
    edge_id TEXT COLLATE "C" PRIMARY KEY REFERENCES edges(edge_id) ON DELETE CASCADE,
    src TEXT COLLATE "C" NOT NULL,
    dst TEXT COLLATE "C" NOT NULL,
    pos BIGINT UNIQUE NOT NULL CHECK (pos > 0)
);

-- v2 never recorded SQLite rowids. Assign deterministic, one-based ranks only.
INSERT INTO node_order(node_id, pos)
SELECT node_id, row_number() OVER (ORDER BY node_id COLLATE "C") FROM nodes;
INSERT INTO edge_order(edge_id, src, dst, pos)
SELECT edge_id, source_node_id, target_node_id, row_number() OVER (ORDER BY edge_id COLLATE "C")
FROM edges;

DO $verify$
BEGIN
    IF EXISTS (
        SELECT 1 FROM sources s WHERE NOT EXISTS
            (SELECT 1 FROM graph_origins g WHERE g.source_id=s.source_id)
        UNION ALL SELECT 1 FROM node_sources s WHERE NOT EXISTS
            (SELECT 1 FROM graph_origins g WHERE g.source_id=s.source_id)
        UNION ALL SELECT 1 FROM edge_sources s WHERE NOT EXISTS
            (SELECT 1 FROM graph_origins g WHERE g.source_id=s.source_id)
    ) THEN
        RAISE EXCEPTION 'v3: incomplete graph_origins';
    END IF;
    IF EXISTS (
        SELECT 1 FROM nodes n WHERE NOT EXISTS
            (SELECT 1 FROM node_order o WHERE o.node_id=n.node_id)
    ) THEN
        RAISE EXCEPTION 'v3: incomplete node_order';
    END IF;
    IF EXISTS (
        SELECT 1 FROM edges e WHERE NOT EXISTS
            (SELECT 1 FROM edge_order o WHERE o.edge_id=e.edge_id
             AND o.src=e.source_node_id AND o.dst=e.target_node_id)
    ) THEN
        RAISE EXCEPTION 'v3: incomplete edge_order';
    END IF;
END
$verify$;

ALTER TABLE node_sources ADD CONSTRAINT node_sources_origin_fkey
    FOREIGN KEY (source_id) REFERENCES graph_origins(source_id) ON DELETE RESTRICT NOT VALID;
ALTER TABLE edge_sources ADD CONSTRAINT edge_sources_origin_fkey
    FOREIGN KEY (source_id) REFERENCES graph_origins(source_id) ON DELETE RESTRICT NOT VALID;
ALTER TABLE node_sources VALIDATE CONSTRAINT node_sources_origin_fkey;
ALTER TABLE edge_sources VALIDATE CONSTRAINT edge_sources_origin_fkey;
ALTER TABLE node_sources DROP CONSTRAINT node_sources_source_id_fkey;
ALTER TABLE edge_sources DROP CONSTRAINT edge_sources_source_id_fkey;

CREATE INDEX idx_edge_order_src ON edge_order(src, pos);
CREATE INDEX idx_edge_order_dst ON edge_order(dst, pos);
CREATE INDEX idx_edges_src_dst_id ON edges(source_node_id, target_node_id, edge_id);
CREATE INDEX idx_edges_dst_src_id ON edges(target_node_id, source_node_id, edge_id);
CREATE INDEX idx_edges_src_id_dst ON edges(source_node_id, edge_id, target_node_id);
CREATE INDEX idx_nodes_binary_order ON nodes(keyword COLLATE "C", node_id);
CREATE INDEX idx_chunk_nodes_direct ON chunk_nodes(node_id, section_id, chunk_id)
    WHERE evidence_type='direct' AND weight=1.0;

CREATE TABLE vector_space_state (
    store TEXT COLLATE "C" NOT NULL CHECK (btrim(store) <> ''),
    kind TEXT NOT NULL CHECK (kind IN ('embeddings','entity_embeddings','community_embeddings')),
    space_id TEXT COLLATE "C" NOT NULL CHECK (lower(btrim(space_id)) NOT IN ('', 'unknown')),
    model TEXT COLLATE "C" NOT NULL CHECK (btrim(model) <> ''),
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    metric TEXT NOT NULL DEFAULT 'Dot' CHECK (metric='Dot'),
    normalization TEXT NOT NULL DEFAULT 'none' CHECK (normalization='none'),
    physical_collection TEXT COLLATE "C" NOT NULL UNIQUE CHECK (btrim(physical_collection) <> ''),
    epoch BIGINT NOT NULL CHECK (epoch > 0),
    state TEXT NOT NULL CHECK (state IN ('building','active','blocked','retired')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (store, kind, epoch)
);
CREATE UNIQUE INDEX idx_vector_space_active ON vector_space_state(store, kind) WHERE state='active';

-- The schema identifies the Store. Bind to the durable K, not its mutable generation or BLOB.
CREATE TABLE vector_dispatch (
    kind TEXT NOT NULL CHECK (kind IN ('embeddings','entity_embeddings','community_embeddings')),
    point_id BIGINT NOT NULL CHECK (point_id > 0),
    space_id TEXT COLLATE "C" NOT NULL CHECK (lower(btrim(space_id)) NOT IN ('', 'unknown')),
    model TEXT COLLATE "C" NOT NULL CHECK (btrim(model) <> ''),
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    generation BIGINT NOT NULL CHECK (generation > 0),
    deleted BOOLEAN NOT NULL,
    epoch BIGINT NOT NULL CHECK (epoch > 0),
    attempt TEXT COLLATE "C" NOT NULL CHECK (btrim(attempt) <> ''),
    state TEXT NOT NULL CHECK (state IN ('pending','claimed','retry','blocked','done','cancelled')),
    tries INTEGER NOT NULL DEFAULT 0 CHECK (tries >= 0),
    next_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    claimed_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    error TEXT,
    PRIMARY KEY (kind, point_id, space_id, model, dimensions, epoch, generation, attempt),
    FOREIGN KEY (kind, point_id, space_id, model, dimensions)
        REFERENCES vector_outbox(kind, point_id, space_id, model, dimensions) ON DELETE RESTRICT,
    CHECK ((state IN ('done','cancelled')) = (finished_at IS NOT NULL)),
    CHECK (state <> 'claimed' OR claimed_at IS NOT NULL)
);
CREATE UNIQUE INDEX idx_vector_dispatch_active
    ON vector_dispatch(kind, point_id, space_id, model, dimensions, epoch, generation)
    WHERE finished_at IS NULL;
CREATE INDEX idx_vector_dispatch_due ON vector_dispatch(next_at, kind, point_id)
    WHERE state IN ('pending','retry');

CREATE TABLE maintenance_period_results (
    store TEXT COLLATE "C" NOT NULL CHECK (btrim(store) <> ''),
    period TEXT COLLATE "C" NOT NULL CHECK (period IN
        ('realtime','hourly','daily','weekly','monthly','quarterly','yearly')),
    bucket TEXT COLLATE "C" NOT NULL CHECK (btrim(bucket) <> ''),
    result_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (store, period, bucket)
);
