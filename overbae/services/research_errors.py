from overbae.core.errors import InputValidationError


class ToolStateError(InputValidationError):
    def __init__(self, detail: str, *, details: dict):
        super().__init__(detail)
        self.details = details
