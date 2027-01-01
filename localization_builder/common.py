class BuildError(Exception):
    """An upstream response or local build input is invalid."""


class HTTPStatusError(BuildError):
    """An upstream resource returned a non-success HTTP status."""

    def __init__(self, status: int, url: str):
        super().__init__(f"HTTP {status} fetching {url}")
        self.status = status


def log(message: str) -> None:
    print(message, flush=True)


def log_progress(stage: str, completed: int, total: int) -> None:
    interval = max(1, (total + 19) // 20)
    if completed == total or completed % interval == 0:
        log(f"{stage}: {completed}/{total}")
