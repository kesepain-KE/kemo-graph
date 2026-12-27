"""Public exceptions and configuration constants for the service facade."""
from core.documents import DocumentImportError, UnsupportedDocumentFormatError, DocumentImportPathError, DocumentTooLargeError
from core.documents.errors import DocumentIngestError, DocumentContentConflictError, DocumentImportConflictError, DocumentNotFoundError
from core.documents.library import LibraryNameConflictError
from core.documents import SUPPORTED_IMPORT_SUFFIXES, MAX_IMPORT_BYTES
from core.graph.errors import GraphNodeNotFoundError, GraphRevisionChangedError
from core.storage.contracts import ProjectionPending, RevisionChanged


class KnowledgeBaseNotInitializedError(RuntimeError):
    """知识库的 sources.db 尚不存在。"""


class KnowledgeBaseProcessingError(RuntimeError):
    """所请求的数据当前正在整理。"""


class KnowledgeBaseClosedError(RuntimeError):
    """知识库服务已关闭，不能继续访问。"""


def map_storage_error(exc: BaseException) -> tuple[str, str] | None:
    """Map storage/domain exceptions to the shared API/CLI error contract."""

    if isinstance(exc, LibraryNameConflictError):
        return "LIBRARY_ENTRY_EXISTS", str(exc)
    if isinstance(exc, RevisionChanged):
        return "GRAPH_CHANGED", str(exc)
    if isinstance(exc, GraphRevisionChangedError):
        return "GRAPH_CHANGED", str(exc)
    if isinstance(exc, ProjectionPending):
        return "PROCESSING", str(exc)
    if isinstance(exc, DocumentContentConflictError):
        return "CONTENT_CONFLICT", str(exc)
    if isinstance(exc, (DocumentNotFoundError, GraphNodeNotFoundError)):
        return "NOT_FOUND", str(exc)
    return None


CONFIG_API_KEY_MASK = "************"
