"""Shared CLI input models and operation descriptions, independent of execution code."""

from dataclasses import dataclass
from typing import Annotated, Callable

from pydantic import BaseModel, ConfigDict, Field


Text = Annotated[str, Field(min_length=1)]


class Inputs(BaseModel):
    """Reject unknown names, implicit coercions and non-finite numeric inputs."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Root(Inputs):
    """Explicit local storage directory."""

    root: Text = Field(description="Local archive directory")


class Run(Root):
    """A stable run identifier, never an implicit latest result."""

    run_id: Text


@dataclass(frozen=True)
class Operation:
    """Fixed callable with its declared effects and successful result fields."""

    params: type[Inputs]
    handler: Callable
    effect: str
    fields: tuple[str, ...]

    def describe(self):
        """Describe the contract without importing any device or experiment code."""
        return {
            "summary": self.handler.__doc__,
            "effect": self.effect,
            "input_schema": self.params.model_json_schema(),
            "result_fields": self.fields,
        }
