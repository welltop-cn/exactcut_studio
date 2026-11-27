class ExactCutError(RuntimeError):
    """Base error for expected pipeline failures."""


class ValidationError(ExactCutError):
    pass


class MissingSourceError(ValidationError):
    """Raised when a required episode video or subtitle file is not yet cached locally."""
    pass


class SafetyError(ExactCutError):
    pass


class PublishError(ExactCutError):
    pass

