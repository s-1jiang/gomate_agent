from app.runtime.context import fingerprint, serializable


def substantive(value):
    value = serializable(value)
    if isinstance(value, dict):
        return {
            key: substantive(item)
            for key, item in value.items()
            if key
            not in {"fetched_at", "retrieved_at", "searched_at", "generated_at", "task_version"}
        }
    if isinstance(value, list):
        return [substantive(item) for item in value]
    return value


class ProgressGuard:
    def __init__(self):
        self.seen = set()

    def changed(self, value):
        digest = fingerprint(substantive(value))
        if digest in self.seen:
            return False
        self.seen.add(digest)
        return True


class ResearchRequired(Exception):
    def __init__(self, feedback):
        self.feedback = feedback
