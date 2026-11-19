from contextlib import contextmanager

from django.db import connection
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import Connection
from psycopg.rows import dict_row


@contextmanager
def store(database=None):
    config = database or connection.settings_dict
    options = config.get("OPTIONS", {})
    with Connection.connect(
        dbname=config["NAME"],
        user=config["USER"],
        password=config["PASSWORD"],
        host=config["HOST"],
        port=config["PORT"],
        sslmode=options.get("sslmode", "prefer"),
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
    ) as database_connection:
        yield PostgresSaver(
            database_connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[])
        )
