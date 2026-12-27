"""Released versions of the Pandrator repository, read before a checkout.

Installing, updating and repairing take the released version. Between two
releases the default branch holds merged work that no release has yet, so
cloning it would put unreleased code under the old version number.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from dulwich import porcelain
from packaging.version import InvalidVersion, Version

from .context import ManagerContext
from .tls import dulwich_config_with_ca

_RELEASE_TAG = re.compile(rb"^refs/tags/(v\.?(\d+\.\d+\.\d+))$")


@dataclass(frozen=True, slots=True)
class ReleaseTag:
    name: str
    """The tag as the repository names it, for example ``v.0.21.0``."""

    version: str
    object_id: str
    """What the repository names the tag with: a commit, or a tag object."""


def release_tags(context: ManagerContext, repo_url: str) -> tuple[ReleaseTag, ...]:
    config, _selection = dulwich_config_with_ca(context.environment)
    result = porcelain.ls_remote(repo_url, config=config, quiet=True)
    found: list[ReleaseTag] = []
    for ref, object_id in result.refs.items():
        match = _RELEASE_TAG.match(ref)
        if match and object_id:
            found.append(
                ReleaseTag(
                    name=match.group(1).decode("ascii"),
                    version=match.group(2).decode("ascii"),
                    object_id=object_id.decode("ascii"),
                )
            )
    return tuple(found)


def newest_release(context: ManagerContext, repo_url: str) -> ReleaseTag | None:
    return max(
        release_tags(context, repo_url),
        key=lambda tag: Version(tag.version),
        default=None,
    )


def is_newer(version: str, installed: str) -> bool:
    """Whether a release is newer than what is installed; yes if nobody can tell."""

    try:
        return Version(version) > Version(installed)
    except InvalidVersion:
        return True


def release_of_version(
    context: ManagerContext, repo_url: str, version: str
) -> ReleaseTag | None:
    try:
        wanted = Version(version)
    except InvalidVersion:
        return None
    return next(
        (
            tag
            for tag in release_tags(context, repo_url)
            if Version(tag.version) == wanted
        ),
        None,
    )
