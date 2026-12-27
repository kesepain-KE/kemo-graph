CREATE TABLE sources (
    source_id TEXT COLLATE "C" PRIMARY KEY,
    original_path TEXT NOT NULL,
    library_path TEXT,
    relative_path TEXT NOT NULL,
    path_hash TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    graph_hash TEXT,
    rag_hash TEXT,
    graph_status TEXT DEFAULT 'pending',
    rag_status TEXT DEFAULT 'pending',
    exists_status TEXT DEFAULT 'active',
    origin_hash TEXT,
    origin_size BIGINT,
    origin_modified_at TEXT,
    source_uri TEXT,
    source_type TEXT,
    source_revision TEXT,
    source_updated_at TEXT,
    source_metadata_json TEXT NOT NULL DEFAULT '{}',
    external_content_hash TEXT,
    last_synced_at TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE UNIQUE INDEX idx_sources_path_hash ON sources(path_hash);
CREATE INDEX idx_sources_graph_status ON sources(graph_status);
CREATE INDEX idx_sources_rag_status ON sources(rag_status);
CREATE INDEX idx_sources_exists_rel ON sources(exists_status, relative_path);
CREATE INDEX idx_sources_exists_statuses ON sources(exists_status, graph_status, rag_status);
CREATE TABLE source_build_steps (
    source_id TEXT COLLATE "C" NOT NULL,
    pipeline TEXT NOT NULL,
    position INTEGER NOT NULL,
    step TEXT NOT NULL,
    label TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (source_id, pipeline, position),
    FOREIGN KEY(source_id) REFERENCES sources(source_id) ON DELETE CASCADE
);

CREATE TABLE maintenance_jobs (
    job_id TEXT COLLATE "C" PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    progress DOUBLE PRECISION NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    result_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE maintenance_job_events (
    event_id TEXT COLLATE "C" PRIMARY KEY,
    job_id TEXT COLLATE "C" NOT NULL,
    level TEXT NOT NULL DEFAULT 'INFO',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES maintenance_jobs(job_id) ON DELETE CASCADE
);

CREATE INDEX idx_maintenance_jobs_updated
ON maintenance_jobs(updated_at DESC);
CREATE INDEX idx_maintenance_job_events_job
ON maintenance_job_events(job_id, created_at);

CREATE TABLE nodes (
    node_id TEXT COLLATE "C" PRIMARY KEY,
    keyword TEXT COLLATE "C" NOT NULL,
    summary TEXT NOT NULL,
    aliases TEXT,
    tags TEXT,
    weight DOUBLE PRECISION DEFAULT 1.0,
    has_entity_embedding INTEGER DEFAULT 0,
    ref_count INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE node_sources (
    node_id TEXT COLLATE "C" NOT NULL,
    source_id TEXT COLLATE "C" NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL,
    evidence_weight DOUBLE PRECISION DEFAULT 1.0,
    evidence TEXT,
    UNIQUE(node_id, source_id),
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE TABLE edges (
    edge_id TEXT COLLATE "C" PRIMARY KEY,
    source_node_id TEXT COLLATE "C" NOT NULL,
    relation TEXT NOT NULL,
    target_node_id TEXT COLLATE "C" NOT NULL,
    weight DOUBLE PRECISION DEFAULT 0,
    support_count INTEGER DEFAULT 0,
    created_at TEXT,
    UNIQUE(source_node_id, relation, target_node_id),
    FOREIGN KEY(source_node_id) REFERENCES nodes(node_id) ON DELETE CASCADE,
    FOREIGN KEY(target_node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE TABLE edge_sources (
    edge_id TEXT COLLATE "C" NOT NULL,
    source_id TEXT COLLATE "C" NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL,
    evidence_weight DOUBLE PRECISION DEFAULT 1.0,
    UNIQUE(edge_id, source_id),
    FOREIGN KEY(edge_id) REFERENCES edges(edge_id) ON DELETE CASCADE
);

CREATE TABLE groups (
    group_id TEXT COLLATE "C" PRIMARY KEY,
    summary TEXT NOT NULL,
    node_count INTEGER,
    edge_count INTEGER,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE group_nodes (
    group_id TEXT COLLATE "C" NOT NULL,
    node_id TEXT COLLATE "C" NOT NULL,
    UNIQUE(group_id, node_id),
    FOREIGN KEY(group_id) REFERENCES groups(group_id) ON DELETE CASCADE,
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE TABLE entity_mentions (
    mention_id TEXT COLLATE "C" PRIMARY KEY,
    source_id TEXT COLLATE "C" NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL,
    local_id TEXT COLLATE "C" NOT NULL,
    keyword TEXT COLLATE "C" NOT NULL,
    summary TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '[]',
    evidence_weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    evidence TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(source_id, content_hash, local_id)
);

CREATE TABLE relation_mentions (
    mention_id TEXT COLLATE "C" PRIMARY KEY,
    source_id TEXT COLLATE "C" NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL,
    source_mention_id TEXT COLLATE "C" NOT NULL,
    relation TEXT NOT NULL,
    target_mention_id TEXT COLLATE "C" NOT NULL,
    evidence_weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    evidence TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(source_mention_id) REFERENCES entity_mentions(mention_id) ON DELETE CASCADE,
    FOREIGN KEY(target_mention_id) REFERENCES entity_mentions(mention_id) ON DELETE CASCADE,
    UNIQUE(source_id, content_hash, source_mention_id, relation, target_mention_id)
);

CREATE TABLE mention_nodes (
    mention_id TEXT COLLATE "C" PRIMARY KEY,
    node_id TEXT COLLATE "C" NOT NULL,
    FOREIGN KEY(mention_id) REFERENCES entity_mentions(mention_id) ON DELETE CASCADE,
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE INDEX idx_nodes_keyword ON nodes(keyword);
CREATE INDEX idx_nodes_order ON nodes(lower(keyword), node_id);
CREATE INDEX idx_edges_source_relation ON edges(source_node_id, relation, edge_id);
CREATE INDEX idx_edges_target_relation ON edges(target_node_id, relation, edge_id);
CREATE INDEX idx_node_sources_node ON node_sources(node_id);
CREATE INDEX idx_node_sources_source ON node_sources(source_id);
CREATE INDEX idx_edges_source ON edges(source_node_id);
CREATE INDEX idx_edges_target ON edges(target_node_id);
CREATE INDEX idx_edge_sources_edge ON edge_sources(edge_id);
CREATE INDEX idx_edge_sources_source ON edge_sources(source_id);
CREATE INDEX idx_group_nodes_group ON group_nodes(group_id);
CREATE INDEX idx_group_nodes_node ON group_nodes(node_id);
CREATE INDEX idx_entity_mentions_source ON entity_mentions(source_id, content_hash);
CREATE INDEX idx_entity_mentions_keyword ON entity_mentions(keyword);
CREATE INDEX idx_relation_mentions_source ON relation_mentions(source_id, content_hash);
CREATE INDEX idx_mention_nodes_node ON mention_nodes(node_id);

CREATE TABLE chunks (
    chunk_id TEXT COLLATE "C" PRIMARY KEY,
    source_id TEXT COLLATE "C" NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    chunk_index INTEGER,
    token_count INTEGER,
    granularity TEXT NOT NULL DEFAULT 'medium',
    parent_chunk_id TEXT,
    token_start INTEGER,
    token_end INTEGER,
    created_at TEXT
);

CREATE TABLE chunk_nodes (
    chunk_id TEXT COLLATE "C" NOT NULL,
    node_id TEXT COLLATE "C" NOT NULL REFERENCES nodes(node_id) ON DELETE CASCADE,
    UNIQUE(chunk_id, node_id),
    FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE
);

CREATE TABLE embeddings (
    vector_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY CHECK (vector_id > 0),
    chunk_id TEXT COLLATE "C" NOT NULL,
    source_id TEXT COLLATE "C" NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    vector_blob BYTEA NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0 AND octet_length(vector_blob) = dimensions::bigint * 4),
    model_name TEXT COLLATE "C" NOT NULL CHECK (btrim(model_name) <> ''),
    vector_space_id TEXT COLLATE "C" NOT NULL CHECK (lower(btrim(vector_space_id)) NOT IN ('', 'unknown')),
    created_at TEXT,
    FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE
);

CREATE TABLE entity_embeddings (
    vector_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY CHECK (vector_id > 0),
    node_id TEXT COLLATE "C" NOT NULL UNIQUE REFERENCES nodes(node_id) ON DELETE CASCADE,
    summary TEXT NOT NULL,
    summary_hash TEXT NOT NULL,
    vector_blob BYTEA NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0 AND octet_length(vector_blob) = dimensions::bigint * 4),
    model_name TEXT COLLATE "C" NOT NULL CHECK (btrim(model_name) <> ''),
    vector_space_id TEXT COLLATE "C" NOT NULL CHECK (lower(btrim(vector_space_id)) NOT IN ('', 'unknown')),
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE community_embeddings (
    vector_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY CHECK (vector_id > 0),
    group_id TEXT COLLATE "C" NOT NULL UNIQUE REFERENCES groups(group_id) ON DELETE CASCADE,
    summary TEXT NOT NULL,
    summary_hash TEXT NOT NULL,
    vector_blob BYTEA NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0 AND octet_length(vector_blob) = dimensions::bigint * 4),
    model_name TEXT COLLATE "C" NOT NULL CHECK (btrim(model_name) <> ''),
    vector_space_id TEXT COLLATE "C" NOT NULL CHECK (lower(btrim(vector_space_id)) NOT IN ('', 'unknown')),
    created_at TEXT,
    updated_at TEXT
);

CREATE INDEX idx_chunks_source ON chunks(source_id);
CREATE INDEX idx_chunks_source_order ON chunks(source_id, chunk_index, chunk_id);
CREATE INDEX idx_chunk_nodes_chunk ON chunk_nodes(chunk_id);
CREATE INDEX idx_chunk_nodes_node ON chunk_nodes(node_id);
CREATE INDEX idx_embeddings_chunk ON embeddings(chunk_id);
CREATE INDEX idx_embeddings_source ON embeddings(source_id);
CREATE UNIQUE INDEX idx_embeddings_vector_id ON embeddings(vector_id);
CREATE INDEX idx_entity_embeddings_node ON entity_embeddings(node_id) INCLUDE (vector_id, vector_space_id);
CREATE INDEX idx_community_embeddings_group ON community_embeddings(group_id) INCLUDE (vector_id, vector_space_id);

CREATE TABLE search_cache (
    cache_key TEXT PRIMARY KEY,
    query_mode TEXT NOT NULL,
    query TEXT NOT NULL,
    normalized_query TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL,
    result_size INTEGER NOT NULL DEFAULT 0,
    state_hash TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_hit_at TEXT
);

CREATE INDEX idx_search_cache_query
ON search_cache(normalized_query, created_at DESC);
CREATE INDEX idx_search_cache_state
ON search_cache(state_hash);
CREATE INDEX idx_search_cache_recent
ON search_cache(last_hit_at DESC, updated_at DESC);

CREATE UNIQUE INDEX idx_sources_library_path ON sources(library_path) WHERE library_path IS NOT NULL;
CREATE UNIQUE INDEX idx_sources_source_uri ON sources(source_uri) WHERE source_uri IS NOT NULL;
CREATE INDEX idx_sources_source_type ON sources(source_type);
CREATE INDEX idx_chunks_granularity ON chunks(granularity);
CREATE INDEX idx_chunks_parent ON chunks(parent_chunk_id);
CREATE INDEX idx_embeddings_space ON embeddings(vector_space_id, vector_id);
CREATE INDEX idx_entity_embeddings_space ON entity_embeddings(vector_space_id, vector_id);
CREATE INDEX idx_community_embeddings_space ON community_embeddings(vector_space_id, vector_id);

CREATE TABLE kg_revision (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    store text NOT NULL DEFAULT gen_random_uuid()::text,
    sources bigint NOT NULL DEFAULT 0,
    graph bigint NOT NULL DEFAULT 0,
    rag bigint NOT NULL DEFAULT 0,
    vector bigint NOT NULL DEFAULT 0
);
INSERT INTO kg_revision DEFAULT VALUES;

CREATE FUNCTION bump_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    CASE TG_ARGV[0]
        WHEN 'sources' THEN UPDATE kg_revision SET sources=sources+1;
        WHEN 'graph' THEN UPDATE kg_revision SET graph=graph+1;
        WHEN 'rag' THEN UPDATE kg_revision SET rag=rag+1;
        WHEN 'vector' THEN UPDATE kg_revision SET rag=rag+1, vector=vector+1;
    END CASE;
    RETURN NULL;
END $$;

CREATE TABLE vector_outbox (
    kind text NOT NULL,
    point_id bigint NOT NULL,
    space_id text COLLATE "C" NOT NULL,
    model text COLLATE "C" NOT NULL,
    dimensions integer NOT NULL,
    metric text NOT NULL DEFAULT 'Dot' CHECK (metric='Dot'),
    normalization text NOT NULL DEFAULT 'none' CHECK (normalization='none'),
    generation bigint NOT NULL DEFAULT 1,
    delivered bigint NOT NULL DEFAULT 0,
    deleted boolean NOT NULL,
    PRIMARY KEY (kind, point_id, space_id, model, dimensions)
);
CREATE INDEX pending_vectors ON vector_outbox(kind, space_id, model, dimensions, point_id)
    WHERE delivered < generation;

CREATE FUNCTION project_vector() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'vector truncation would bypass tombstones';
    END IF;
    IF TG_OP <> 'INSERT' THEN
        INSERT INTO vector_outbox(kind, point_id, space_id, model, dimensions, deleted)
        VALUES (TG_TABLE_NAME, OLD.vector_id, OLD.vector_space_id, OLD.model_name, OLD.dimensions, true)
        ON CONFLICT (kind, point_id, space_id, model, dimensions)
        DO UPDATE SET generation=vector_outbox.generation+1, deleted=true;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        INSERT INTO vector_outbox(kind, point_id, space_id, model, dimensions, deleted)
        VALUES (TG_TABLE_NAME, NEW.vector_id, NEW.vector_space_id, NEW.model_name, NEW.dimensions, false)
        ON CONFLICT (kind, point_id, space_id, model, dimensions)
        DO UPDATE SET generation=vector_outbox.generation+1, deleted=false;
    END IF;
    RETURN NULL;
END $$;

CREATE TABLE shadow_progress (
    table_name text PRIMARY KEY,
    baseline text NOT NULL,
    row_count bigint NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT now()
);
