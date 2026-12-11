from __future__ import annotations

from collections.abc import Sequence
from typing import NoReturn


class OpenBotSetupError(Exception):
    def __init__(
        self,
        message: str,
        *,
        errors: Sequence[str] = (),
    ) -> None:
        items = tuple(errors) if errors else (message,)
        super().__init__(message)
        self.errors: tuple[str, ...] = items


def raise_errors(
    errors: Sequence[str],
    *,
    error_cls: type[OpenBotSetupError],
) -> NoReturn:
    items = tuple(errors)
    if len(items) == 1:
        raise error_cls(items[0])
    details = "\n".join(f"  - {item}" for item in items)
    raise error_cls(f"found {len(items)} errors:\n{details}", errors=items)


def raise_if_errors(
    errors: Sequence[str],
    *,
    error_cls: type[OpenBotSetupError],
) -> None:
    if errors:
        raise_errors(errors, error_cls=error_cls)


class ExportError(OpenBotSetupError):
    pass


class VaultError(ExportError):
    pass


class PlanError(OpenBotSetupError):
    pass


class ApplyError(OpenBotSetupError):
    pass


class ApplyCancelled(OpenBotSetupError):
    pass


class FormatError(OpenBotSetupError):
    pass