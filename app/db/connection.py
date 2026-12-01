"""Database Connection & Session Management."""
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
from app.core.config import settings
from app.db.models import Base
import logging

logger = logging.getLogger(__name__)

# Connect args for SQLite if used
db_url = settings.DATABASE_URL
# Automatically normalize postgresql:// to postgresql+psycopg2:// if needed
if db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}

# Primary Engine (Read-Write)
engine = create_engine(
    db_url,
    connect_args=connect_args,
    pool_pre_ping=True
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Read-Only Engine
readonly_url = settings.READONLY_DATABASE_URL or db_url
if readonly_url.startswith("postgresql://"):
    readonly_url = readonly_url.replace("postgresql://", "postgresql+psycopg2://", 1)

ro_connect_args = {"check_same_thread": False} if readonly_url.startswith("sqlite") else {}

readonly_engine = create_engine(
    readonly_url,
    connect_args=ro_connect_args,
    pool_pre_ping=True
)

ReadOnlySessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=readonly_engine)

def get_db():
    """Dependency for read-write DB session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def get_readonly_db():
    """Dependency for read-only DB session."""
    db = ReadOnlySessionLocal()
    try:
        yield db
    finally:
        db.close()

def init_db():
    """Initialize database tables and enable pgvector HNSW index on PostgreSQL."""
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "postgresql":
        try:
            with engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                conn.execute(text("ALTER TABLE chunks ADD COLUMN IF NOT EXISTS embedding_vec vector(384)"))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS idx_chunks_embedding_hnsw "
                    "ON chunks USING hnsw (embedding_vec vector_cosine_ops)"
                ))
            logger.info("PostgreSQL pgvector extension and HNSW index verified.")
        except Exception as exc:
            logger.warning(f"pgvector HNSW setup skipped (fallback to JSON vector search): {exc}")
    logger.info("Database initialized successfully.")
