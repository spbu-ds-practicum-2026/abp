import ipaddress
import re
from dataclasses import dataclass

MAX_PEERS = 32
_AUTHORITY = re.compile(r"(\[[^\[\]]+\]|[^:\[\]]+)(?::([0-9]+))?")


@dataclass(frozen=True)
class PeerAddress:
    host: str
    port: int

    @classmethod
    def parse(cls, value: str, default_port: int) -> PeerAddress:
        value = value.strip()
        if any(char.isspace() or char in "/\\@?#,\x00" for char in value):
            raise ValueError("Invalid P2P endpoint")

        if not value.startswith("[") and value.count(":") > 1:
            host, port = str(ipaddress.IPv6Address(value)), default_port
        else:
            match = _AUTHORITY.fullmatch(value)
            if match is None:
                raise ValueError("P2P endpoint must be host[:port]")
            host, port_text = match.groups()
            if host.startswith("["):
                host = str(ipaddress.IPv6Address(host[1:-1]))
            else:
                host = host.lower()
            port = default_port if port_text is None else int(port_text)

        if not 1 <= port <= 65535:
            raise ValueError("P2P endpoint port must be between 1 and 65535")
        return cls(host, port)

    @property
    def session_only(self) -> bool:
        """Reserved .invalid names identify outbound peers without a dialable address."""
        return self.host.rstrip(".").endswith(".invalid")

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"
