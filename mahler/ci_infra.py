"""Dependency-registry outages and rate limits seen in failed CI logs (mahler#2108).

A red check whose failed-job log shows a registry 429/503/timeout is transient
infrastructure, not a code fault: the conductor reruns it after a backoff
without charging an attempt. Kept narrow on purpose."""

import re

INFRA_BACKOFF_MINUTES = 10
INFRA_MAX_RERUNS = 3

_HOSTS = (r"(?:repo\.maven\.apache\.org|repo1\.maven\.org|dl\.google\.com|"
          r"plugins\.gradle\.org|registry\.npmjs\.org|pypi\.org|files\.pythonhosted\.org)")
_NEAR = r"[^\n]{0,300}"

INFRA_PATTERNS = (
    ("registry-429", re.compile(
        r"(?:status code 429|429 Too Many Requests|Too Many Requests)" + _NEAR + _HOSTS
        + r"|" + _HOSTS + _NEAR + r"(?:status code 429|\b429\b|Too Many Requests)"
        + r"|Received status code 429 from server: Too Many Requests", re.I)),
    ("gradle-could-not-get", re.compile(
        r"Could not (?:GET|resolve)" + _NEAR + r"https?://" + _HOSTS, re.I)),
    ("npm-network", re.compile(
        r"(?:ETIMEDOUT|ECONNRESET)" + _NEAR + r"registry\.npmjs\.org"
        + r"|registry\.npmjs\.org" + _NEAR + r"(?:ETIMEDOUT|ECONNRESET)", re.I)),
    ("pip-read-timeout", re.compile(r"ReadTimeoutError")),
    ("registry-503", re.compile(
        r"503 Service Unavailable" + _NEAR + _HOSTS + r"|" + _HOSTS + _NEAR
        + r"503 Service Unavailable", re.I)),
)


def classify(text):
    """Name of the first infra pattern matching ``text``, else None."""
    for name, rx in INFRA_PATTERNS:
        if rx.search(text or ""):
            return name
    return None
