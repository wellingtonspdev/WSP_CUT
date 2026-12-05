"""Which user the current code is running for.

Web requests get it from the session cookie (set by the middleware in server.py). Background threads have no
request, so they set it themselves from the job, recording or post they are working on. Every module that
touches user data asks here, which is what keeps one user's creators, clips and accounts away from
another's."""
import collections
import contextlib
import contextvars

_uid = contextvars.ContextVar("peakcut_uid", default=None)


class NoUser(RuntimeError):
    pass


def uid() -> str:
    u = _uid.get()
    if u is None:
        raise NoUser("No signed-in user in this context")
    return u


def uid_or_none():
    return _uid.get()


def set_uid(u):
    """For a thread that works for one user for its whole life."""
    _uid.set(u)


@contextlib.contextmanager
def as_user(u):
    token = _uid.set(u)
    try:
        yield
    finally:
        _uid.reset(token)


def bind(fn):
    """Wrap fn so it runs as the current user, even on another thread (threads do not inherit this)."""
    u = _uid.get()

    def run(*a, **k):
        token = _uid.set(u)
        try:
            return fn(*a, **k)
        finally:
            _uid.reset(token)

    return run


# Per-user total and per-section counters that go up whenever something they can see changes.
# Clients sending only ?v= get full backward-compatible payloads; clients sending section versions
# (?jv=&lv=&cv=&pv=&sv=) receive only the sections that actually changed.
SECTIONS = ("jobs", "live", "creators", "posts", "settings", "perf")
_ver = collections.defaultdict(int)
_sec_ver: dict[str, dict[str, int]] = {}


def _sec_map(u: str) -> dict[str, int]:
    m = _sec_ver.get(u)
    if m is None:
        m = {s: 0 for s in SECTIONS}
        _sec_ver[u] = m
    return m


def bump(u=None, section: str = "all"):
    u = u or _uid.get()
    if not u:
        return
    _ver[u] += 1
    m = _sec_map(u)
    if section in m:
        m[section] += 1
    else:
        for s in SECTIONS:
            m[s] += 1


def version(u=None) -> int:
    return _ver[u or uid()]


def versions(u=None) -> dict[str, int]:
    user_id = u or uid()
    return {"v": _ver[user_id], **_sec_map(user_id)}
