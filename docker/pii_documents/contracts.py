"""Format adapters expose stable text blocks, never provider or chat state."""
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


class Reject(Exception):
    """Only non-sensitive reason codes are allowed across the process boundary."""
    def __init__(self, reason: str, status: int = 400):
        self.reason = reason
        self.status = status
        super().__init__(reason, status)


@dataclass(frozen=True, slots=True)
class Policy:
    images: str = "block"
    unsupported_content: str = "block"
    max_chars: int = 2_000_000
    max_elements: int = 100_000
    max_expanded_bytes: int = 500_000_000
    max_bytes: int = 100_000_000

    def __post_init__(self):
        if self.images not in ("block", "strip", "allow") or self.unsupported_content not in ("block", "strip"):
            raise ValueError("Invalid file policy")
        if min(self.max_bytes, self.max_chars, self.max_elements, self.max_expanded_bytes) <= 0:
            raise ValueError("Invalid file limit")


@dataclass(slots=True)
class Document:
    texts: list[str]
    write: Callable[[list[str], Path], None]
    images: int = 0
    removed: int = 0

    def rebuild(self, values: list[str], output: Path):
        if len(values) != len(self.texts):
            raise Reject("block_mismatch")
        self.write(values, output)
