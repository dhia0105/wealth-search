"""Initial schema: advisors, clients, documents, chunks with embeddings, audit log.

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    # Users of the API. Only a SHA-256 hash of each API key is stored.
    op.execute(
        """
        CREATE TABLE advisors (
            id            uuid PRIMARY KEY,
            email         varchar(320) NOT NULL,
            name          varchar(200),
            api_key_hash  char(64) NOT NULL UNIQUE,
            created_at    timestamptz NOT NULL DEFAULT now(),
            disabled_at   timestamptz
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX uq_advisors_email_lower ON advisors (lower(email))")

    op.execute(
        """
        CREATE TABLE clients (
            id           uuid PRIMARY KEY,
            advisor_id   uuid NOT NULL
                         CONSTRAINT fk_clients_advisor REFERENCES advisors (id) ON DELETE RESTRICT,
            first_name   varchar(100) NOT NULL,
            last_name    varchar(100) NOT NULL,
            email        varchar(320) NOT NULL,
            description  text,
            social_links text[] NOT NULL DEFAULT '{}',
            -- Everything client search looks at, kept up to date by Postgres.
            search_text  text GENERATED ALWAYS AS (
                first_name::text || ' ' || last_name::text || ' ' || email::text || ' '
                || coalesce(description, '')
            ) STORED,
            created_at   timestamptz NOT NULL DEFAULT now(),
            -- Target of the documents' composite foreign key below.
            CONSTRAINT uq_clients_id_advisor UNIQUE (id, advisor_id)
        )
        """
    )
    # A client email is unique per advisor (two advisors may serve the same person).
    op.execute(
        "CREATE UNIQUE INDEX uq_clients_advisor_email_lower ON clients (advisor_id, lower(email))"
    )
    op.execute(
        "CREATE INDEX ix_clients_search_text_trgm ON clients USING gin (search_text gin_trgm_ops)"
    )

    op.execute(
        """
        CREATE TABLE documents (
            id                  uuid PRIMARY KEY,
            client_id           uuid NOT NULL REFERENCES clients (id) ON DELETE CASCADE,
            advisor_id          uuid NOT NULL,
            title               varchar(300) NOT NULL,
            content             text NOT NULL,
            summary             text,
            status              varchar(20) NOT NULL DEFAULT 'pending'
                                CONSTRAINT ck_documents_status
                                CHECK (status IN ('pending', 'processing', 'ready', 'failed')),
            ingestion_error     text,
            -- Full-text search over title (weighted higher) and content.
            search_vector       tsvector GENERATED ALWAYS AS (
                setweight(to_tsvector('english'::regconfig, title::text), 'A')
                || setweight(to_tsvector('english'::regconfig, content), 'B')
            ) STORED,
            -- Concept search looks at what a document IS (its title), not what it mentions.
            title_search_vector tsvector GENERATED ALWAYS AS (
                to_tsvector('english'::regconfig, title::text)
            ) STORED,
            -- vector(384) must match the embedding model (all-MiniLM-L6-v2).
            title_embedding     vector(384),
            processed_at        timestamptz,
            created_at          timestamptz NOT NULL DEFAULT now(),
            updated_at          timestamptz NOT NULL DEFAULT now(),
            -- A document always belongs to its client's advisor. Moving a client to another
            -- advisor (UPDATE clients SET advisor_id = ...) moves its documents with it.
            CONSTRAINT fk_documents_client_advisor FOREIGN KEY (client_id, advisor_id)
                REFERENCES clients (id, advisor_id) ON DELETE CASCADE ON UPDATE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX ix_documents_client_id ON documents (client_id)")
    op.execute("CREATE INDEX ix_documents_advisor_id ON documents (advisor_id)")
    op.execute("CREATE INDEX ix_documents_search_vector ON documents USING gin (search_vector)")
    op.execute(
        "CREATE INDEX ix_documents_title_search_vector ON documents USING gin (title_search_vector)"
    )
    op.execute(
        "CREATE INDEX ix_documents_title_embedding ON documents "
        "USING hnsw (title_embedding vector_cosine_ops)"
    )
    # Maintenance: stuck uploads (status, updated_at) and retention (created_at).
    op.execute("CREATE INDEX ix_documents_status_updated_at ON documents (status, updated_at)")
    op.execute("CREATE INDEX ix_documents_created_at ON documents (created_at)")

    op.execute(
        """
        CREATE TABLE document_chunks (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            document_id uuid NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
            chunk_index integer NOT NULL,
            text        text NOT NULL,
            embedding   vector(384) NOT NULL,
            UNIQUE (document_id, chunk_index)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_document_chunks_embedding ON document_chunks "
        "USING hnsw (embedding vector_cosine_ops)"
    )

    # No foreign keys: audit entries must outlive the clients and documents they describe.
    op.execute(
        """
        CREATE TABLE audit_events (
            id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            occurred_at   timestamptz NOT NULL DEFAULT now(),
            action        varchar(64) NOT NULL,
            resource_type varchar(32) NOT NULL,
            resource_id   uuid,
            advisor_id    uuid,
            request_id    varchar(64),
            client_ip     varchar(64),
            details       jsonb NOT NULL DEFAULT '{}'::jsonb
        )
        """
    )
    op.execute("CREATE INDEX ix_audit_events_resource ON audit_events (resource_type, resource_id)")
    op.execute("CREATE INDEX ix_audit_events_occurred_at ON audit_events (occurred_at)")
    op.execute("CREATE INDEX ix_audit_events_advisor ON audit_events (advisor_id, occurred_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit_events")
    op.execute("DROP TABLE IF EXISTS document_chunks")
    op.execute("DROP TABLE IF EXISTS documents")
    op.execute("DROP TABLE IF EXISTS clients")
    op.execute("DROP TABLE IF EXISTS advisors")
