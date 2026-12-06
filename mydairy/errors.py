class DomainError(Exception):
    """Business-rule failure with a stable machine code (the app localises by code).

    `final=False` marks a rejection that depends on the dairy's subscription (expired, over a plan limit, feature not in
    the plan). Such a rejection is not remembered for the operation, so the same operation succeeds when it is sent
    again after the plan is renewed or upgraded.
    """

    def __init__(self, code: str, message: str, status: int = 400, final: bool = True):
        super().__init__(message)
        self.code, self.message, self.status, self.final = code, message, status, final
