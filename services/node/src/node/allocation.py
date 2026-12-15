from dataclasses import dataclass
from pathlib import Path

import dature
from adaptix import Retort
from shard.service import MAX_HEIGHT

load_file_int = Retort().get_loader(int)


@dataclass(frozen=True)
class AllocationConfig:
    range_size: int
    segment_size: int
    shard_endpoints: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            type(self.range_size) is not int
            or type(self.segment_size) is not int
            or not 1 <= self.segment_size <= self.range_size <= MAX_HEIGHT
            or self.range_size % self.segment_size
        ):
            raise ValueError("Диапазон должен содержать целое число сегментов")
        if (
            not isinstance(self.shard_endpoints, tuple | list)
            or not self.shard_endpoints
            or any(
                not isinstance(endpoint, str) or not endpoint.strip()
                for endpoint in self.shard_endpoints
            )
            or len(set(self.shard_endpoints)) != len(self.shard_endpoints)
        ):
            raise ValueError("Нужен непустой упорядоченный список уникальных адресов шардов")
        object.__setattr__(self, "shard_endpoints", tuple(self.shard_endpoints))

    @classmethod
    def from_file(cls, path: str | Path) -> AllocationConfig:
        path = Path(path)
        source = dature.Toml10Source if path.suffix.lower() == ".toml" else dature.JsonSource
        return dature.load(
            source(file=path, type_loaders={int: load_file_int}),
            schema=cls,
            strict=True,
        )
