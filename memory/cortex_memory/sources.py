"""Where a file comes from, and which files a source holds (ADR-016 §3.4).

- A file of a synced spec — a release in Cortex's store, ``~/.cortex/versions/<version>``, or the
  copy ``cortex sync`` made of one in the project — is in the source ``cortex-spec@<version>``,
  never in the one whose folder holds the copy. A copy can be edited: it has a ref of its own, as a
  checkout has, and no other project reads it. A spec read from a checkout is its repository's.
- Any other file is in the nearest git repository holding it, identified by its ``origin`` remote,
  normalised to ``host/path``.
- A file in no repository, or in one without a remote, is in a local source, identified by its
  absolute path: indexed on this machine, never pushed. So are the files of the cascade that a
  repository ignores — the developer's own —, in a local source at that repository's root.

What a source holds does not depend on who reads it: the markdown of its cascade roots' layer
folders and its context files — class ``cascade`` —, and the markdown of its docs roots — class
``docs``. Which source is a project's spec, its team's folder or one of its services is the
project's view (``project_sources``), resolved by the caller.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import stat
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

MEMORY_FILE = "cortex-memory.toml"
TEAM_FILE = "cortex.team.toml"
PROJECT_FILE = "cortex.toml"
LOCAL_FILE = "cortex.local.toml"
LAYERS = ("roles", "capabilities", "workflows", "personalities")
CONTEXT_FILES = ("project-overview.md", "project-context.md")
MARKDOWN = (".md", ".mdx")
SPEC_COPY = ".synced"             # what `cortex sync` writes at the root of a copy of the spec
OVERLAY_HEADER = "<!-- OVERLAY"
_SMALL = 1 << 20                   # bytes: no file `_small` reads comes near it
log = logging.getLogger(__name__)
# Folders a local source never walks into: dependency trees, as the service scan skips them.
_SKIPPED_DIRS = {".git", "node_modules", "vendor", ".venv", "__pycache__"}


class SourceError(ValueError):
    """A source that cannot be read as written: the message names the file and what to change."""


class Unparsed(SourceError):
    """A file of settings that is there and does not parse: one too large, or nested too deep, too."""


# -- remotes -----------------------------------------------------------------------------------

_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$")
_SCP = re.compile(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.*)$")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def normalise_remote(url: str) -> Optional[str]:
    """``host/path`` for a remote, or ``None`` when it names a local path, or holds a password that
    cannot be told from the path: one with a ``/`` left as it is, or in a URL that lost its
    ``https://``, whose ``@`` then falls in the path.

    The scheme, the credentials, the port, a query, a trailing ``/`` and a final ``.git`` are dropped; the
    scp-like form ``git@host:org/repo`` reads as ``ssh://`` with the path after the colon; the host
    is lowercased, never the path. Known limits: a path's case is kept; a host whose SSH and HTTPS
    paths differ gives two sources; two servers on one host, on two ports, give one.
    """
    url = url.strip()
    if not url or url.startswith(("/", "./", "../", "~", "\\")) or _DRIVE.match(url):
        return None
    scheme = _SCHEME.match(url)
    if scheme:
        if scheme.group(1).lower() == "file":
            return None
        authority, _, path = re.split(r"[?#]", scheme.group(2))[0].partition("/")
    else:
        scp = _SCP.match(url)
        if not scp:
            return None
        authority, path = scp.group(1), scp.group(2)
    if "@" in path:
        return None
    host = authority.rpartition("@")[2]
    if host.startswith("["):                       # an IPv6 address keeps its colons
        host = host[:host.index("]") + 1] if "]" in host else host
    else:
        host = host.partition(":")[0]
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    if not host or not path:
        return None
    return f"{host.lower()}/{path}"


# -- git ---------------------------------------------------------------------------------------

#: The variables that point git at one repository, which a hook exports, and those that change how a
#: pathspec matches: the `cortex` command's list (`cli/cortex_cli/config.py`, ``GIT_LOCAL``).
_GIT_LOCAL = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE", "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE", "GIT_COMMON_DIR",
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
})


if os.name == "nt":            # Windows looks for a program in the current folder, a project's, before `PATH`
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"


def git(root: object, *args: str, **how) -> subprocess.CompletedProcess:
    """git, asked of the folder ``root`` and not of the repository a hook's variables name; listing
    files, it starts no monitor, which a repository's configuration names as a command."""
    environ = {key: value for key, value in os.environ.items() if key.upper() not in _GIT_LOCAL}
    if "stdout" not in how:
        how["capture_output"] = True
    return subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", *args], env=environ, **how)


def _git(root: Path, *args: str) -> Optional[str]:
    try:
        done = git(root, *args, encoding="utf-8", errors="surrogateescape")     # a name is bytes: `Tree` sorts them
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def _holds_git(folder: Path) -> bool:
    return os.path.isfile(folder / ".git") or os.path.lexists(folder / ".git" / "HEAD")


def repository_root(path: Path) -> Optional[Path]:
    """The top of the git repository holding ``path``, or ``None``: the nearest folder that holds a
    ``.git``. Git is asked of that one alone: it takes any folder laid out as a bare repository for
    one, and a project can commit such a folder, whose configuration names another or a command."""
    start = (path if os.path.isdir(path) else path.parent).resolve()
    top = next(filter(_holds_git, (start, *start.parents)), None)
    try:
        inside = git(top, "rev-parse", "--is-inside-work-tree").stdout.strip() if top else b"false"
    except OSError:                                       # no git on this machine: every folder is a local one
        return None
    return None if inside == b"false" else top            # nothing said: git refuses it, see `Source.refused`


def origin(root: Path) -> Optional[str]:
    """The ``origin`` remote as ``git remote get-url`` gives it — ``insteadOf`` applied."""
    found = _git(root, "remote", "get-url", "origin")
    return found.strip() if found and found.strip() else None


# -- sources -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Source:
    id: str                   # "github.com/xod-labs/cortex", "cortex-spec@1.9.0", or an absolute path
    kind: str                 # "git", "spec" or "local"
    root: str                 # the checkout, store folder or folder the files are read from
    ref: str                  # locally "local:<checkout>"; "" for the store's spec; on a server, the branch
    spec_version: str = ""

    @property
    def refused(self) -> bool:
        """A repository that git refuses to read — another user's, a broken configuration —: its folder
        alone names it, and reading it says what git answers."""
        return self.kind == "git" and self.id == self.root

    @property
    def pushable(self) -> bool:
        return self.kind != "local"


def cortex_home(environ: Mapping[str, str] = os.environ) -> Path:
    home = environ.get("CORTEX_HOME")
    return Path(home) if home else Path.home() / ".cortex"


def spec_version_of(path: Path, environ: Mapping[str, str] = os.environ) -> Optional[str]:
    """The version of the synced spec at ``path``, when it is a release in Cortex's store."""
    versions = (cortex_home(environ) / "versions").resolve()
    try:
        relative = path.resolve().relative_to(versions)
    except ValueError:
        return None
    return relative.parts[0] if relative.parts else None


def _small(path: Path, whole: bool = True) -> bytes:
    """The bytes of a file read to find a project's sources, before what git tracks is known: a project
    can make it a link to anything. A device or a pipe has no end, and none of these files is large:
    ``OSError`` for either — but the start alone of a large one when it is not asked ``whole``."""
    if not os.path.isfile(path):
        raise OSError(errno.EINVAL, "not a file", str(path))
    with open(path, "rb") as handle:
        data = handle.read(_SMALL + 1)                    # its size is not asked: one of `/proc` says 0
    if whole and len(data) > _SMALL:
        raise OSError(errno.EFBIG, os.strerror(errno.EFBIG), str(path))
    return data


def _copied_version(path: Path) -> Optional[str]:
    """The version of the copy of a release at ``path``; ``None`` for any other folder."""
    try:
        version = json.loads(_small(path / SPEC_COPY).decode("utf-8")).get("version")
    except (OSError, ValueError, AttributeError, RecursionError):
        return None
    return version if isinstance(version, str) and version else None


def _posix(path: Path) -> str:
    return path.resolve().as_posix()


def local_source(folder: Path) -> Source:
    root = _posix(folder)
    return Source(root, "local", root, f"local:{root}")


def _repository(path: Path) -> Tuple[Optional[Path], Optional[str]]:
    """The repository holding ``path``, and the name its remote gives it; ``None`` for each it lacks."""
    repo = repository_root(path)
    return repo, normalise_remote(origin(repo) or "") if repo else None


def source_for(path: Path, environ: Mapping[str, str] = os.environ) -> Source:
    """The source a folder's files belong to, read locally."""
    version = spec_version_of(path, environ)
    if version is not None:
        store = cortex_home(environ) / "versions" / version
        return Source(f"cortex-spec@{version}", "spec", _posix(store), "", version)
    version = _copied_version(path)
    if version is not None:
        return Source(f"cortex-spec@{version}", "spec", _posix(path), f"local:{_posix(path)}", version)
    repo, name = _repository(path)
    if repo is None or os.path.isfile(path / SPEC_COPY):        # a copy of a checkout, which names no version
        return local_source(path)
    if name is None and _git(repo, "rev-parse", "--git-dir"):
        return local_source(repo)
    name = name or _posix(repo)
    return Source(name, "git", _posix(repo), f"local:{_posix(repo)}")


# -- trees: the files a source is read from ----------------------------------------------------

def _is_text(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class Tree:
    """A source's files, as relative posix paths, and how to read one. A copy of the spec in it is
    left out: it is a source of its own. So is a name that is not UTF-8, which no point can hold.
    ``left_out`` lists those names, and what the caller left out, each with why, to be said. ``read``
    takes a path, and the bytes a file may hold when it is bounded: past them, it is ``Unparsed``."""

    def __init__(self, paths: Iterable[str], read: Callable[..., bytes], left_out: Iterable[Tuple[str, str]] = ()):
        listed = set(paths)
        paths = {p for p in listed if _is_text(p)}
        self.left_out = sorted([*left_out, *((p, "its name is not UTF-8, and is never read") for p in listed - paths)])
        self.left_out = [(p.encode("utf-8", "replace").decode(), why) for p, why in self.left_out]
        copies = tuple(p[:-len(SPEC_COPY)] for p in paths if p.endswith("/" + SPEC_COPY))
        self.paths = sorted(p for p in paths if not p.startswith(copies))
        self._read = read

    def read(self, path: str) -> bytes:
        return self._read(path)

    def text(self, path: str) -> str:
        return self.read(path).decode("utf-8-sig", errors="replace")      # a byte order mark is no text

    def settings(self, path: str) -> Dict[str, object]:
        """A TOML file's keys, or ``Unparsed``."""
        text = self._read(path, _SMALL).decode("utf-8-sig", errors="replace")
        try:
            return tomllib.loads(text)
        except ValueError as error:
            raise Unparsed(f"{path}: {error}") from None
        except RecursionError:
            raise Unparsed(f"{path}: its values are nested too deep") from None

    def has(self, path: str) -> bool:
        return path in self._set

    @property
    def _set(self):
        cached = getattr(self, "_cached", None)
        if cached is None:
            cached = self._cached = set(self.paths)
        return cached


def _is_link(path: Path) -> bool:
    """A symbolic link, or a junction of Windows: `cortex sync` makes one for `cortex/` in link mode."""
    if os.path.islink(path):
        return True
    if hasattr(os.path, "isjunction"):                    # Python 3.12
        return os.path.isjunction(path)
    try:
        return getattr(os.lstat(path), "st_reparse_tag", None) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)
    except OSError:
        return False


def _walk(root: Path, skip_repositories: bool) -> Tuple[List[str], List[Tuple[str, str]]]:
    """The files below ``root``, and what has a file's name and is none, a named pipe say: opened, it could
    be waited on with no end."""
    found, left_out = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        keep = []
        for name in sorted(dirnames):
            child = here / name
            if name in _SKIPPED_DIRS or _is_link(child):
                continue
            if skip_repositories and os.path.exists(child / ".git"):
                continue                      # a repository of its own: a source of its own
            keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            if _is_link(here / name):
                continue
            path = (here / name).relative_to(root).as_posix()
            with contextlib.suppress(OSError):            # gone, or out of reach: reading it says so
                if not stat.S_ISREG(os.lstat(here / name).st_mode):
                    left_out.append((path, "it is no regular file, and is never opened"))
                    continue
            found.append(path)
    return found, left_out


#: The files of the cascade, at any depth, as git's pathspecs; and what tells a copy of the spec.
_CASCADE = (*(f":(glob)**/{name}" for name in (*CONTEXT_FILES, SPEC_COPY)),
            *(f":(glob)**/agents/**/*{suffix}" for suffix in MARKDOWN))


def _unlinked(root: Path, paths: Iterable[str]) -> List[str]:
    """The files of ``paths`` that are neither a link nor behind one: a link may lead out of the
    repository, and git holds its target's name, not its text. One that is there and cannot be reached
    is an error: left out, it would leave the index."""
    links: Dict[Path, bool] = {root: False}

    def linked(path: Path) -> bool:
        if path not in links:
            links[path] = linked(path.parent) or _is_link(path)
        return links[path]

    def there(rel: str) -> bool:
        try:
            return stat.S_ISREG(os.stat(root / rel).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as error:
            raise SourceError(f"{rel} cannot be read — {error.strerror or error}") from None
    return [p for p in paths if not linked(root / p) and there(p)]


def _listed(root: Path, *args: str) -> List[str]:
    """The files ``git ls-files`` lists. One that fails is an error: read as none, it would empty the
    source in the index."""
    listed = _git(root, "ls-files", "-z", "--exclude-standard", *args)
    if listed is None:
        raise SourceError(f"git cannot list the files of {root}: `git -C {root} ls-files` says why")
    return [p for p in listed.split("\0") if p]


def _ignored(root: Path) -> List[str]:
    """The files of the cascade that the repository at ``root`` ignores, its dependency trees left out."""
    listed = _listed(root, "--others", "--ignored", "--", *_CASCADE)
    return _unlinked(root, (p for p in listed if not _SKIPPED_DIRS.intersection(p.split("/"))))


def working_tree(source: Source) -> Tree:
    """A source's files on disk: a repository's tracked and untracked files, ignored ones left out;
    a local folder's files, its nested repositories left out — at the root of a repository that has
    a source of its own, those of the cascade it ignores —; a spec's whole folder."""
    root, left_out = Path(source.root), []
    if source.kind == "git":
        paths = _unlinked(root, _listed(root, "--cached", "--others"))
    elif source.kind == "local" and _repository(root)[1] is not None and not (root / SPEC_COPY).is_file():
        paths = _ignored(root)
    else:
        paths, left_out = _walk(root, skip_repositories=source.kind == "local")

    def read(rel: str, limit: Optional[int] = None) -> bytes:
        try:
            with open(root / rel, "rb") as handle:
                data = handle.read(-1 if limit is None else limit + 1)
        except OSError as error:
            raise SourceError(f"{rel} cannot be read — {error.strerror or error}") from None
        if limit is not None and len(data) > limit:
            raise Unparsed(f"{rel}: it is larger than {limit >> 20} MiB, and is not read")
        return data

    return Tree(paths, read, left_out)


def commit_tree(source: Source, commit: str) -> Tree:
    """A repository's files at ``commit``, read with ``git show``: neither an uncommitted change
    nor an ignored file is in it."""
    root = Path(source.root)
    listed = _git(root, "ls-tree", "-r", "-z", commit)                 # "<mode> <type> <hash>\t<path>"
    if listed is None:
        raise SourceError(f"{source.id}: commit {commit} is not in {root}")

    def read(rel: str, limit: Optional[int] = None) -> bytes:
        if limit is not None and int(_git(root, "cat-file", "-s", f"{commit}:{rel}") or 0) > limit:
            raise Unparsed(f"{rel}: it is larger than {limit >> 20} MiB, and is not read")
        done = git(root, "show", f"{commit}:{rel}")
        if done.returncode:
            raise SourceError(f"{source.id}: git cannot read {rel} of the commit {commit}")
        return done.stdout

    entries = (entry.split("\t", 1) for entry in listed.split("\0") if entry)
    return Tree([path for meta, path in entries if meta.startswith("100")], read)      # a file: no link, no submodule


# -- what a source holds -----------------------------------------------------------------------

@dataclass
class Selection:
    files: List[Tuple[str, str]] = field(default_factory=list)       # (path, class), sorted
    skipped: List[Tuple[str, str]] = field(default_factory=list)     # (path, why)


def _checked_folder(value: object, name: str, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SourceError(f"{name}: `{key}` holds {value!r}, not a folder of the repository")
    text = value.strip().replace("\\", "/") if "\\" not in value else None
    if text is None or text.startswith("/") or re.match(r"^[A-Za-z]:", value) \
            or ".." in PurePosixPath(text).parts:
        raise SourceError(f"{name}: `{key}` names {value!r}, outside the repository — "
                          "name a relative path inside it, without `..`")
    clean = PurePosixPath(text).as_posix()
    return "." if clean in ("", ".") else clean.strip("/")


def memory_settings(tree: Tree) -> Dict[str, List[str]]:
    """The repository's ``cortex-memory.toml``, checked: ``docs`` and ``cascade``, folders of it."""
    if not tree.has(MEMORY_FILE):
        return {}
    data = tree.settings(MEMORY_FILE)
    unknown = sorted(set(data) - {"docs", "cascade"})
    if unknown:
        raise SourceError(f"{MEMORY_FILE}: unknown key {unknown[0]!r} — it takes `docs` and `cascade`")
    settings = {}
    for key in ("docs", "cascade"):
        if key in data:
            values = data[key]
            if not isinstance(values, list):
                raise SourceError(f"{MEMORY_FILE}: `{key}` is a list of folders, as `{key} = [\"…\"]`")
            settings[key] = [_checked_folder(v, MEMORY_FILE, key) for v in values]
    return settings


def _renamed_team_folder(tree: Tree) -> Optional[str]:
    if not tree.has(PROJECT_FILE):
        return None
    try:
        value = tree.settings(PROJECT_FILE).get("agents")
    except Unparsed:
        return None
    try:
        return _checked_folder(value, PROJECT_FILE, "agents") if isinstance(value, str) else None
    except SourceError:
        return None                     # the binary refuses it; the engine reads the default


def _under(path: str, folder: str) -> bool:
    return folder == "." or path == folder or path.startswith(folder + "/")


def _inside(path: str, folder: str) -> str:
    return path if folder == "." else path[len(folder) + 1:]


def select(tree: Tree, docs: Optional[Sequence[str]] = None) -> Selection:
    """The files a source holds, each in one class — ``cascade`` first —, and the layer files of
    an unmarked root it skipped. ``docs`` replaces the docs roots, for a local index alone."""
    settings = memory_settings(tree)
    markdown = [p for p in tree.paths if p.endswith(MARKDOWN)]

    roots = set()
    for path in markdown:                                   # every agents/ folder, at any depth
        parts = path.split("/")
        for i, part in enumerate(parts[:-1]):
            if part == "agents":
                roots.add("/".join(parts[:i + 1]))
    renamed = _renamed_team_folder(tree)
    if renamed and renamed != ".":
        roots.add(renamed)
    marked = tree.has(TEAM_FILE) or "." in settings.get("cascade", [])
    roots.update(f for f in settings.get("cascade", []) if f != ".")
    if marked:
        roots.add(".")

    classes: Dict[str, str] = {}
    skipped = [(p, why) for p, why in tree.left_out if p.endswith(MARKDOWN) or p == MEMORY_FILE]
    for path in markdown:
        name = path.rsplit("/", 1)[-1]
        if name in CONTEXT_FILES:
            classes[path] = "cascade"
            continue
        for root in sorted(roots):
            if _under(path, root) and _inside(path, root).split("/", 1)[0] in LAYERS:
                classes[path] = "cascade"
                break
        else:
            if path.split("/", 1)[0] in LAYERS and "/" in path:          # a layer folder at an unmarked root
                if tree.text(path).lstrip("﻿ \t\r\n").startswith(OVERLAY_HEADER):
                    classes[path] = "cascade"
                else:
                    skipped.append((path, "no overlay header, and the repository's root is not marked as a "
                                          "team's folder: commit `cascade = [\".\"]` in cortex-memory.toml, "
                                          "or the team's file, to read it"))

    roots_docs = settings.get("docs", ["docs"]) if docs is None else [
        _checked_folder(d.replace(os.sep, "/"), "--docs, or CORTEX_MEMORY_DOCS", "docs") for d in docs]
    for path in markdown:
        if path in classes:
            continue
        if any(_under(path, d) for d in roots_docs):
            classes[path] = "docs"
    return Selection(sorted(classes.items()), skipped)


# -- a project's view --------------------------------------------------------------------------

@dataclass(frozen=True)
class ProjectSource:
    source: Source
    roles: Tuple[Tuple[str, str], ...]        # (role, alias): spec, team, service and its alias, developer, docs


_ALIAS = re.compile(r"<!--\s*@alias:\s*@?([^\s>]+)\s*-->")


def _alias(service: Path) -> str:
    try:
        first = _small(service / "project-overview.md", whole=False).decode("utf-8", errors="replace").splitlines()[:3]
    except OSError:
        first = []
    for line in first:
        found = _ALIAS.search(line[:1000])                # it reads a long line again from each `<!--`
        if found:
            return found.group(1)
    return service.name


def _spec_folder(root: Path) -> Optional[Path]:
    try:
        spec = tomllib.loads(_small(root / LOCAL_FILE).decode("utf-8")).get("spec")
    except (OSError, ValueError, RecursionError):
        spec = None
    if isinstance(spec, str) and spec:
        folder = Path(spec) if Path(spec).is_absolute() else root / spec
        return folder if os.path.isdir(folder) else None
    return root / "cortex" if os.path.isdir(root / "cortex") else None


def _links(folder: Path, root: Path) -> List[Path]:
    """The links the system follows to open ``folder``, from ``root``, a real path, when it is written
    from there; each where it really is. A ``..`` leaves the folder a link leads to, not the one that
    holds the link — but on Windows, which reads it as text."""
    if os.name == "nt":
        folder = Path(os.path.normpath(folder))
    at, links = root if root in folder.parents else Path(folder.anchor), []
    parts = list(folder.parts[len(at.parts):])
    while parts and len(links) < 64:                      # no system follows more, and a loop ends
        part = parts.pop(0)
        if part == "..":
            at = at.parent
            continue
        at = at / part
        if _is_link(at):
            links.append(at)
            target = Path(os.readlink(at).removeprefix("\\\\?\\"))              # as Windows writes a junction's
            at, parts = (Path(target.anchor), [*target.parts[1:], *parts]) if target.anchor else (
                at.parent, [*target.parts, *parts])
    return links


def _tracked(path: Path, holder: Path) -> bool:
    """Whether the repository ``holder`` tracks ``path``, a link or a project's file, or cannot say. The
    files are compared, not their names: a disk may open one by another case, accent or short name."""
    link, listed = _is_link(path), _git(holder, "ls-files", "-s", "-z")
    if listed is None:
        return True
    for entry in filter(None, listed.split("\0")):
        mode, name = entry.split(" ", 1)[0], entry.split("\t", 1)[1]
        if mode == "120000" if link else name.lower().endswith(path.name):
            with contextlib.suppress(OSError):
                if os.path.samestat(os.lstat(path), os.lstat(holder / name)):
                    return True
    return False


def _walks_into(source: Source, folder: Path) -> bool:
    """Whether a local source's walk reads ``folder``: below its root, no repository between them."""
    root = Path(source.root)
    return source.kind == "local" and root in folder.parents and not any(
        os.path.exists(at / ".git") for at in (folder, *folder.parents) if root in at.parents)


def project_sources(project_root: Path, extra: Sequence[Path] = (),
                    environ: Mapping[str, str] = os.environ) -> List[ProjectSource]:
    """The sources a project reads, each with its roles in it. ``extra`` — ``CORTEX_MEMORY_SOURCES``
    — adds checkouts of repositories, a documentation repository among them: role ``docs``."""
    from cortex_core.cascade import loose_agents          # the core resolves the cascade
    from cortex_core.workspace import services

    root = Path(project_root).resolve()

    def led_out(folder: Path, by: str) -> bool:
        """Whether a repository leads ``folder`` out of the project: by a link it tracks — each that
        holds the link is asked, a submodule for its own —, or by the project's file ``by``. A clone would
        choose what is read on this machine. What git does not track is the developer's own, and leads
        anywhere; Cortex's store holds nothing of theirs."""
        real, top = folder.resolve(), repository_root(root) or root
        if root == real or root in real.parents or spec_version_of(real, environ) is not None:
            return False
        links = [path for path in _links(folder, root) if top in path.parents]
        # past a link of the developer's, `..` goes where the file that writes it says
        for path in links if links and ".." not in folder.parts else [*links, root / by]:
            # each repository that holds it is asked: one can track a file below the `.git` of another
            holders = {repository_root(at) for at in path.parents
                       if at == top or top in at.parents and _holds_git(at)}
            if any(_tracked(path, holder) for holder in holders if holder is not None):
                log.warning("%s is not read: %s, which the repository tracks, leads out of the project", folder,
                            Path(os.path.relpath(path, root)).as_posix())
                return True
        return False

    roles: Dict[Source, List[Tuple[str, str]]] = {}
    ignored: Dict[str, List[str]] = {}

    def add(source: Source, role: str, alias: str = "") -> None:
        found = roles.setdefault(source, [])
        if (role, alias) not in found:
            found.append((role, alias))

    def add_folder(folder: Path, role: str, alias: str = "", own: str = "") -> None:
        """A folder's source, and beside a repository's, the local one of what it ignores there."""
        source = source_for(folder, environ)
        if source.kind == "local" and folder != root and _walks_into(root_source, folder.resolve()):
            source = root_source                  # in no repository, as the root it is in: read once
        add(source, own if own and source.kind == "local" else role, alias)
        if source.kind != "git" or source.refused:
            return
        mine = local_source(Path(source.root))
        if source.root not in ignored:
            try:
                ignored[source.root] = working_tree(mine).paths
            except SourceError:                   # said when the repository is read: the others are read all the same
                ignored[source.root] = []
        inside = Path(os.path.relpath(folder.resolve(), source.root)).as_posix()
        if any(_under(path, inside) for path in ignored[source.root]):
            add(mine, own or role, alias)

    root_source = source_for(root, environ)
    add_folder(root, "team", own="developer")
    spec = _spec_folder(root)
    if spec is not None and led_out(spec, LOCAL_FILE):
        spec = None
    if spec is not None:
        add(source_for(spec, environ), "spec")
    agents = None
    with contextlib.suppress(OSError, RecursionError):
        _small(root / PROJECT_FILE)                       # the core's reader takes a file of any size
        agents = loose_agents(str(root))
    team = root / (agents if isinstance(agents, str) and agents else "agents")
    team_read = os.path.isdir(team) and not led_out(team, PROJECT_FILE)
    if team_read:
        add_folder(team, "team")
    for service in services(str(root), base_root=str(spec) if spec else None,
                            team_folder=str(team) if team_read else None):
        if _is_text(service):
            add_folder(Path(service), "service", _alias(Path(service)))
        else:
            log.warning("%s is not read: its name is not UTF-8", service.encode("utf-8", "replace").decode())
    for folder in extra:
        add(source_for(Path(folder).resolve(), environ), "docs")
    return [ProjectSource(s, tuple(r)) for s, r in roles.items()]


def extra_sources(environ: Mapping[str, str] = os.environ) -> List[Path]:
    """The checkouts ``CORTEX_MEMORY_SOURCES`` names, joined by the system's path separator."""
    value = environ.get("CORTEX_MEMORY_SOURCES", "")
    return [Path(p) for p in value.split(os.pathsep) if p]
