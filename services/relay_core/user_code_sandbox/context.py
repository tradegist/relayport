"""What a user's code reads: ``$context``.

!! PUBLIC INTERFACE — users write code against it and it is stored. Adding an
!! entry or a field is safe. Renaming or removing one breaks saved code.
!!
!! It is also part of the console API (``relay_core.console.models``), so it is
!! exported to TypeScript by ``make types``: the completion of the code box in
!! the web console follows it. Run it after changing it.
"""

from pydantic import BaseModel, ConfigDict, Field

from shared import RelayName, Trade


class UserCodeRelay(BaseModel):
    """The relay a trade came from."""

    model_config = ConfigDict(extra="forbid")

    id: str
    broker: RelayName


class UserCodeContext(BaseModel):
    """``$context``, for one run of the code. The code runs once for each trade."""

    # A trade holds account data: no repr and no validation error may quote it.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    trade: Trade = Field(repr=False)
    relay: UserCodeRelay
