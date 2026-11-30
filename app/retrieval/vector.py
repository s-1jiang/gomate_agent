"""Optional native-vector setup; the vector extension is installed by an administrator."""

import argparse
import json
import sys

from app.core.errors import AppError
from app.db.postgres import lock_resource


def initialize(database, dimensions, *, apply=False, hnsw=False):
    if database.dialect != "postgresql" or not 2 <= dimensions <= 4096:
        raise AppError("RAG_VECTOR_UNAVAILABLE", "需要 PostgreSQL 和有效向量维度", 503)
    if hnsw and dimensions > 2000:
        raise AppError("RAG_VECTOR_UNAVAILABLE", "当前 HNSW 配置最多支持 2000 维", 422)
    with database.connect(write=apply, timeout=30) as connection:
        if not connection.execute("SELECT to_regtype('public.vector')").fetchone()[0]:
            raise AppError("RAG_VECTOR_UNAVAILABLE", "请先由管理员安装 public.vector 扩展", 503)
        if apply:
            lock_resource(connection, "gomate-retrieval-native-schema")
            connection.execute(
                "ALTER TABLE knowledge_embeddings ADD COLUMN IF NOT EXISTS embedding public.vector"
            )
            connection.execute(
                "UPDATE knowledge_embeddings SET embedding=embedding_json::public.vector "
                "WHERE embedding IS NULL"
            )
            if hnsw:
                # Dimension is a bounded integer, never a request-supplied SQL fragment.
                connection.execute(
                    f"CREATE INDEX IF NOT EXISTS knowledge_vectors_hnsw_{dimensions} "
                    f"ON knowledge_embeddings USING hnsw ((embedding::public.vector({dimensions})) "
                    f"public.vector_cosine_ops) WHERE dimensions={dimensions} "
                    "AND embedding IS NOT NULL"
                )
    return {"status": "applied" if apply else "dry_run", "dimensions": dimensions, "hnsw": hnsw}


def main():
    from app.core.config import Settings
    from app.db.database import Database

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--hnsw", action="store_true")
    options = parser.parse_args()
    settings = Settings()
    database = Database.from_settings(settings)
    try:
        print(
            json.dumps(
                initialize(
                    database,
                    settings.rag_embedding_dimensions,
                    apply=options.apply,
                    hnsw=options.hnsw,
                )
            )
        )
    except Exception as error:
        print(
            json.dumps(
                {"error": error.code if isinstance(error, AppError) else "RAG_INDEX_FAILED"}
            ),
            file=sys.stderr,
        )
        return 1
    finally:
        database.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
