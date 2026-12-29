"""Errors the workbench raises. Each message names what went wrong and what to check."""


class WorkbenchError(Exception):
    """Base class for every error the workbench raises on purpose."""


class SettingsError(WorkbenchError):
    """workbench.toml or the shell environment cannot run the workbench."""


class CheckoutError(WorkbenchError):
    """A checkout is not a git repository, or does not hold what a run asked it for."""


class SessionIdError(WorkbenchError):
    """The prefixed harness session id is longer than the harness allows."""


class RunHistoryError(WorkbenchError):
    """A run directory under runs/ is missing or unreadable."""


class ThreadError(WorkbenchError):
    """A follow-up turn cannot be built from the previous run."""


class CallerError(WorkbenchError):
    """A caller's file or one of its jobs is missing, or cannot run."""


class SkillSourceError(WorkbenchError):
    """A skill source cannot supply the harness's skills for a run."""


class HarnessError(WorkbenchError):
    """An AgentCore harness cannot be found, read or messaged."""
