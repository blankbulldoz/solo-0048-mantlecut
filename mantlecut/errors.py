class Rejected(Exception):
    def __init__(self, code: str, message: str, status: int = 422, details=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details


class CommittedConflict(Rejected):
    """事务内容已提交，但仍需向调用方返回的业务冲突。"""

    def __init__(self, rejected: Rejected):
        super().__init__(rejected.code, str(rejected), rejected.status, rejected.details)
        self.rejected = rejected


def conflict(code: str, message: str, details=None):
    return Rejected(code, message, 409, details)


def missing(label: str):
    return Rejected("not_found", f"未找到{label}", 404)
