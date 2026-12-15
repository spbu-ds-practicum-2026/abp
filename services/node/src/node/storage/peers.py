from dataclasses import dataclass

from sqlalchemy import CheckConstraint, Column, Integer, Table, Text

from node.storage.db import Base


@dataclass(frozen=True)
class PeerAddress:
    host: str
    port: int


known_peers = Table(
    "known_peers",
    Base.metadata,
    Column("host", Text, CheckConstraint("length(host) > 0"), primary_key=True),
    Column("port", Integer, CheckConstraint("port BETWEEN 1 AND 65535"), primary_key=True),
    sqlite_strict=True,
)
