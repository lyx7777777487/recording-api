class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class NotFound(ServiceError):
    def __init__(self, resource: str):
        super().__init__(404, "not_found", f"{resource}不存在")
