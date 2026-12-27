"""Repository 基线契约，独立于既有 P0 存储接口。"""
from core.storage.contracts import (
    Domain, ProjectionPending, RevisionChanged, Revisions, Space, StorageError,
)

from .models import (
    Assertion, Assignment, Bindings, Blob, Boost, Boundary, BuildStatus, Cache, Change, Chunk,
    ChunkBlob, CommunityBlob, Counts, Cursor, Delta, Direction, Edge, EdgeLink, Effects, Embedding,
    EntityBlob, EntityMention, EvidenceFilter, Fact, FactEvent, FactFilter, FactItem, Fallback,
    Filters, Gram, Group, Hit, Ids, Instant, Intent, JSON, Job, JobEvent, Kind, Link, Lookup,
    Mapping, Member, Mentions, Meta, Neighbor, Neighbors, Node, NodeLink, Order, Page, Pattern,
    Payload, Pending, Pin, Pipe, Plan, Points, Policy, Rank, Receipt, RelationMention, Report, Scan,
    Scored, SearchItem, SearchPage, Side, Source, SourceFilter, SourcePage, SpaceState, Stamp,
    Status, Step, Table, Term, Ticket, TransitionItem, TransitionResult, UTC, Vector, View,
    Visibility, Window,
)
from .protocols import (
    CacheRepository, DocumentFiles, Factory, GraphRepository, MaintenancePort, RagRepository, Read,
    SourceRepository, UnitOfWork, VectorIndex, VectorReader, Write,
)

__all__ = [
    "Domain", "ProjectionPending", "RevisionChanged", "Revisions", "Space", "StorageError",
    "UTC", "Instant", "Ids", "Points", "Vector", "Filters", "JSON", "Pipe", "BuildStatus", "Kind",
    "View", "Side", "Direction", "Order", "Policy", "Status", "Table", "Lookup", "Blob",
    "Source", "Step", "Job", "JobEvent", "Node", "NodeLink", "Edge", "EdgeLink", "Group", "Member",
    "EntityMention", "RelationMention", "Assignment", "Chunk", "Link", "ChunkBlob", "EntityBlob",
    "CommunityBlob", "Cache", "Scan", "Term", "Gram", "Pending", "Fact", "FactEvent",
    "Boundary", "Pin", "Intent", "Cursor", "Window", "Page", "SourceFilter", "SourcePage", "Change",
    "TransitionItem", "TransitionResult", "Counts", "Bindings", "Mentions", "Effects", "Pattern",
    "Fallback", "Neighbor", "Neighbors", "Visibility", "SearchItem", "SearchPage", "Assertion",
    "FactFilter", "FactItem", "EvidenceFilter", "Hit", "Boost", "SpaceState", "Embedding", "Meta",
    "Delta", "Ticket", "Payload", "Scored", "Rank", "Stamp", "Mapping", "Plan", "Report", "Receipt",
    "Factory", "Read", "Write",
    "UnitOfWork", "SourceRepository", "GraphRepository", "RagRepository", "VectorReader",
    "VectorIndex", "CacheRepository", "MaintenancePort", "DocumentFiles",
]
