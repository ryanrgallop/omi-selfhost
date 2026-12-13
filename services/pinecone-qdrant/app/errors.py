from __future__ import annotations


class ApiError(Exception):
    """HTTP error mapped to Pinecone-style JSON error payloads."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
