from __future__ import annotations


class OpenBotSetupError(Exception):
    pass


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