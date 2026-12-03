"""Download state independent of widgets, filtering and engine implementation."""
from dataclasses import dataclass, field
from collections.abc import MutableMapping


@dataclass
class DownloadJob:
    item: object
    checked: bool = True
    status: str = "Pending"
    progress: dict = field(default_factory=dict)
    path: str = ""
    size: int = 0
    error: str = ""


@dataclass
class DownloadBatch:
    jobs: dict[str, DownloadJob]

    @property
    def keys(self):
        return tuple(self.jobs)

    def summary(self):
        jobs = tuple(self.jobs.values())
        complete = sum(j.status == "Complete" for j in jobs)
        failed = sum(j.status == "Error" for j in jobs)
        stopped = sum(j.status in ("Paused", "Cancelled") for j in jobs)
        progress = sum(100 if j.status == "Complete" else max(0, min(100,
                       float(j.progress.get("percent", 0)))) for j in jobs)
        return len(jobs), complete, failed, stopped, progress / max(1, len(jobs))


class JobField(MutableMapping):
    """Mapping adapter while controllers migrate to typed job records."""
    defaults = {"checked": False, "status": "Pending", "progress": dict,
                "path": "", "size": 0, "error": ""}

    def __init__(self, session, field_name):
        self.session, self.field_name = session, field_name

    def __getitem__(self, key):
        return getattr(self.session.jobs[key], self.field_name)

    def __setitem__(self, key, value):
        if self.field_name == "item" and key not in self.session.jobs:
            self.session.jobs[key] = DownloadJob(value)
        else:
            setattr(self.session.jobs[key], self.field_name, value)

    def __delitem__(self, key):
        if self.field_name == "item":
            del self.session.jobs[key]
        else:
            default = self.defaults[self.field_name]
            setattr(self.session.jobs[key], self.field_name,
                    default() if callable(default) else default)

    def __iter__(self):
        return iter(self.session.jobs)

    def __len__(self):
        return len(self.session.jobs)

    def clear(self):
        for key in list(self):
            del self[key]


class DownloadSession:
    def __init__(self):
        self.jobs: dict[str, DownloadJob] = {}
        self.batch = None

    def field(self, name):
        return JobField(self, name)

    def begin(self, keys):
        self.batch = DownloadBatch({key: self.jobs[key] for key in dict.fromkeys(keys)})
        for job in self.batch.jobs.values():
            job.status = "Queued"
            job.progress = {}
            job.error = ""
        return self.batch


def job_field(name):
    def get(owner):
        return owner.session.field(name)

    def set_value(owner, values):
        field_map = owner.session.field(name)
        field_map.clear()
        field_map.update(values)
    return property(get, set_value)
