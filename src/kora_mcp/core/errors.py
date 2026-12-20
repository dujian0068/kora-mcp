"""Only safe, user-facing messages belong in these errors."""


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, diagnostic_code: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        # More specific than the public contract, including across executor boundaries.
        self.diagnostic_code = diagnostic_code


class InvalidRoute(ToolError):
    """Reject before dispatch, distinct from a failure returned by a running tool."""
