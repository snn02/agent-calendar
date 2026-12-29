__version__ = "0.3.2rc1"


class Problem(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code
        self.details = {}


def require(test, message="Проверьте параметры команды.", code=2):
    if not test:
        raise Problem(message, code)
