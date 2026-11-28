class DomainError(Exception):
    """Business-rule failure with a stable machine code (the app localises by code)."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
