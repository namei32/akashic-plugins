"""Shared, closed input contract for the Akashic tool and MCP adapter."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["prepare", "diff", "read", "query"]
    repo_root: str | None = None
    base: str | None = None
    head: str = "HEAD"
    working_tree: bool = False
    review_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    path: str | None = None
    side: Literal["base", "head"] = "head"
    start_line: int = Field(default=1, ge=1)
    limit: int = Field(default=160, ge=1, le=500)
    pattern: Literal["callers_of", "callees_of", "references_to", "imports_of",
                     "importers_of", "children_of", "tests_for", "inheritors_of",
                     "file_summary"] = "callers_of"
    target: str | None = None

    @model_validator(mode="after")
    def required_fields(self):
        if self.operation == "prepare" and (not self.repo_root or not self.base):
            raise ValueError("prepare requires repo_root and an explicit base ref")
        if self.operation != "prepare" and not self.review_id:
            raise ValueError("diff/read/query require review_id from prepare")
        if self.operation == "read" and not self.path:
            raise ValueError("read requires a repository-relative path")
        if self.operation == "query" and not self.target:
            raise ValueError("query requires a graph symbol or file target")
        return self
