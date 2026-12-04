"""pgmigrate — the recipes.db → PostgreSQL ETL (docs/postgres-etl.md).

One program, three stages, re-runnable:

    python -m pgmigrate plan   --sqlite recipes.db                 # what would be built
    python -m pgmigrate run    --sqlite recipes.db --dsn ... --drop # build schema, copy, index, verify
    python -m pgmigrate verify --sqlite recipes.db --dsn ...        # compare the two engines

    python -m pgmigrate add    --sqlite page_cache.db --dsn ...     # one extra file into a live database

Scope: recipes.db, plus page_cache.db (load.EXTRA_SOURCES: paid page fetches and
YouTube transcripts, loaded by `run` into the same database; curator 2026-12-04).
training.db and media.db stay SQLite and move as files. The target DSN comes
from --dsn or the BCC_PG_DSN environment variable.
"""
