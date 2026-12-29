__version__ = "0.4.0dev1"


class Problem(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code
        self.details = {}


def require(test, message="Проверьте параметры команды.", code=2):
    if not test:
        raise Problem(message, code)
