"""Sources, what each holds, and a project's view of them (ADR-016 §3.4)."""

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_memory import sources                                                            # noqa: E402
from cortex_memory.sources import (SourceError, Tree, _links, commit_tree, local_source,       # noqa: E402
                                   normalise_remote, project_sources, select, source_for, working_tree)

ONE = "github.com/xod-labs/cortex"
NESTED = "x = " + "[" * 50_000


class RemotesTest(unittest.TestCase):
    """One repository, one source, whatever form its remote takes."""

    MATRIX = [
        ("git@github.com:xod-labs/cortex.git", ONE),
        ("git@github.com:xod-labs/cortex", ONE),
        ("github.com:xod-labs/cortex.git", ONE),
        ("ssh://git@github.com/xod-labs/cortex.git", ONE),
        ("ssh://git@github.com:22/xod-labs/cortex", ONE),
        ("https://github.com/xod-labs/cortex", ONE),
        ("https://github.com/xod-labs/cortex.git", ONE),
        ("https://github.com/xod-labs/cortex/", ONE),
        ("https://github.com/xod-labs/cortex.git/", ONE),
        ("https://user:token@GitHub.com/xod-labs/cortex/", ONE),
        ("https://user@GITHUB.COM:443/xod-labs/cortex.git", ONE),
        ("http://github.com/xod-labs/cortex", ONE),
        ("git://github.com/xod-labs/cortex.git", ONE),
        ("ssh://git@gitlab.example.org:2222/group/sub/repo.git", "gitlab.example.org/group/sub/repo"),
        ("https://github.com/xod-labs/cortex.git?private_token=SECRET", ONE),
        ("https://github.com/xod-labs/cortex/#SECRET", ONE),
    ]
    LOCAL = ["/srv/git/cortex.git", "./cortex", "../cortex", "~/cortex", "file:///srv/git/cortex.git",
             "C:\\repos\\cortex", "C:/repos/cortex", ""]
    #: A password with a "/" left as it is: what follows it is no path to name a source by.
    UNREADABLE = ["https://user:SEC/RET@github.com/xod-labs/cortex", "https://SEC/RET@github.com/xod-labs/cortex",
                  "https://user:S@EC/RET@github.com/xod-labs/cortex", "oauth2:SECRET@github.com/xod-labs/cortex"]

    def test_every_form_is_one_source(self):
        for url, expected in self.MATRIX:
            with self.subTest(url=url):
                self.assertEqual(normalise_remote(url), expected)

    def test_a_local_path_is_no_remote(self):
        for url in self.LOCAL + self.UNREADABLE:
            with self.subTest(url=url):
                self.assertIsNone(normalise_remote(url))

    def test_known_limits(self):
        # A path's case is kept: two sources for one repository on GitHub.
        self.assertNotEqual(normalise_remote("git@github.com:Xod-Labs/cortex"), ONE)
        # A host whose SSH and HTTPS paths differ gives two.
        self.assertNotEqual(normalise_remote("git@ssh.dev.azure.com:v3/org/p/r"),
                            normalise_remote("https://dev.azure.com/org/p/_git/r"))
        # Two servers on one host, on two ports, give one.
        self.assertEqual(normalise_remote("ssh://git@h.example/a/b"), normalise_remote("ssh://git@h.example:2222/a/b"))


def tree(files):
    return Tree(files, lambda p, limit=None: files[p].encode("utf-8"))


class SelectTest(unittest.TestCase):
    def test_agents_folders_count_whole(self):
        found = select(tree({
            "agents/roles/x.md": "custom role", "agents/capabilities/a/b.md": "x", "agents/README.md": "not a layer",
            "svc/agents/workflows/w.md": "y", "project-overview.md": "o", "svc/project-context.md": "c",
            "docs/guide.md": "g", "docs/page.mdx": "m", "src/notes.md": "n",
        }))
        self.assertEqual(dict(found.files), {
            "agents/roles/x.md": "cascade", "agents/capabilities/a/b.md": "cascade", "svc/agents/workflows/w.md": "cascade",
            "project-overview.md": "cascade", "svc/project-context.md": "cascade",
            "docs/guide.md": "docs", "docs/page.mdx": "docs"})
        self.assertEqual(found.skipped, [])

    def test_an_unmarked_root_reads_overlays_alone_and_says_what_it_skipped(self):
        found = select(tree({
            "roles/main.yml": "ansible", "roles/README.md": "an ansible role",
            "capabilities/x.md": "<!-- OVERLAY\nBase: cortex/agents/capabilities/x.md\n-->\n# X",
            "workflows/ci.md": "a CI note",
        }))
        self.assertEqual(dict(found.files), {"capabilities/x.md": "cascade"})
        self.assertEqual([p for p, _ in found.skipped], ["roles/README.md", "workflows/ci.md"])
        self.assertIn('cascade = ["."]', found.skipped[0][1])

    def test_a_team_root_is_marked_by_its_file_or_a_committed_line(self):
        layers = {"roles/r.md": "custom", "capabilities/c.md": "custom", "project-context.md": "c"}
        for marker in ({"cortex.team.toml": "version = '1.9.0'"}, {"cortex-memory.toml": 'cascade = ["."]'}):
            with self.subTest(marker=next(iter(marker))):
                found = select(tree({**layers, **marker}))
                self.assertEqual(dict(found.files), {p: "cascade" for p in layers})
                self.assertEqual(found.skipped, [])

    def test_a_renamed_team_folder(self):
        found = select(tree({"cortex.toml": 'agents = "team-agents"', "team-agents/roles/r.md": "r"}))
        self.assertEqual(dict(found.files), {"team-agents/roles/r.md": "cascade"})

    def test_docs_roots_from_the_commit_and_a_local_override(self):
        files = {"cortex-memory.toml": 'docs = ["src/content/docs"]', "src/content/docs/a.mdx": "a", "docs/b.md": "b"}
        self.assertEqual(dict(select(tree(files)).files), {"src/content/docs/a.mdx": "docs"})
        for written in ("docs", "docs/", "./docs", " docs"):
            with self.subTest(written=written):
                self.assertEqual(dict(select(tree(files), docs=[written]).files), {"docs/b.md": "docs"})
        with mock.patch.object(os, "sep", "\\"):                          # Windows: as PowerShell completes it
            for written in (".\\docs\\", "docs/"):
                self.assertEqual(dict(select(tree(files), docs=[written]).files), {"docs/b.md": "docs"})
        for outside in ("/docs", "../docs", ""):
            with self.subTest(outside=outside), self.assertRaisesRegex(SourceError, "--docs"):
                select(tree(files), docs=[outside])

    def test_a_file_is_in_one_class(self):
        found = select(tree({"cortex-memory.toml": 'docs = ["."]', "agents/roles/r.md": "r", "readme.md": "x"}))
        self.assertEqual(dict(found.files), {"agents/roles/r.md": "cascade", "readme.md": "docs"})

    def test_an_integer_too_long_to_parse_names_the_settings_file(self):
        with self.assertRaisesRegex(SourceError, "cortex-memory.toml: "):
            select(tree({"cortex-memory.toml": "docs = " + "9" * 5000}))

    def test_settings_nested_too_deep_do_not_parse(self):
        with self.assertRaisesRegex(SourceError, "cortex-memory.toml: its values are nested too deep"):
            select(tree({"cortex-memory.toml": NESTED}))
        found = select(tree({"cortex.toml": NESTED, "agents/roles/r.md": "r"}))
        self.assertEqual(dict(found.files), {"agents/roles/r.md": "cascade"})

    def test_a_folder_outside_the_repository_is_refused(self):
        for value in ('"../x"', '"/etc"', '"a/../../b"', '"C:/x"', '"a\\\\b"', '""', "3"):
            with self.subTest(value=value):
                with self.assertRaises(SourceError):
                    select(tree({"cortex-memory.toml": f"docs = [{value}]"}))
        with self.assertRaises(SourceError):
            select(tree({"cortex-memory.toml": "other = 1"}))


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
                    "-c", "commit.gpgsign=false", "-c", "core.symlinks=true", *args], cwd=cwd, check=True, capture_output=True)


def link(target, at: Path):
    """A link, its target written as this system writes a path."""
    os.symlink(Path(target), at)


def _links_are_made() -> bool:
    with tempfile.TemporaryDirectory() as folder:
        try:
            link(folder, Path(folder) / "link")
        except OSError:                                    # Windows, to a user without the privilege
            return False
        return True


LINKS = _links_are_made()


def write(path: Path, files):
    path.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text, encoding="utf-8")


def repo(path: Path, remote=None, files=None):
    write(path, files or {})
    git(path, "init", "-q")
    if remote:
        git(path, "remote", "add", "origin", remote)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init", "--allow-empty")
    return path


class WorkspaceTest(unittest.TestCase):
    """A 2.B workspace: a root in no repository, whose team's folder and services are repositories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ws"
        self.home = Path(self.tmp.name) / "home"
        self.env = {"CORTEX_HOME": str(self.home)}
        spec = self.home / "versions" / "1.9.0" / "agents" / "roles"
        spec.mkdir(parents=True)
        (spec / "base.md").write_text("# Base role", encoding="utf-8")
        self.root.mkdir()
        (self.root / "cortex.local.toml").write_text(f'spec = "{(self.home / "versions" / "1.9.0").as_posix()}"\n',
                                                     encoding="utf-8")
        (self.root / "project-overview.md").write_text("# Mine", encoding="utf-8")
        repo(self.root / "agents", "git@github.com:org/agents.git",
             {"capabilities/c.md": "# Custom", "project-context.md": "# Team", "cortex-memory.toml": 'cascade = ["."]'})
        repo(self.root / "api", "https://github.com/org/api.git",
             {"project-overview.md": "<!-- @alias: backend -->\n# API", "roles/main.yml": "x", "roles/README.md": "ansible"})
        self.guide = repo(Path(self.tmp.name) / "guide", "https://github.com/org/guide",
                          {"cortex-memory.toml": 'docs = ["src/content/docs"]', "src/content/docs/a.mdx": "# A"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_repository_is_a_source_with_its_roles(self):
        view = {p.source.id: p.roles for p in project_sources(self.root, extra=[self.guide], environ=self.env)}
        self.assertEqual(view, {
            self.root.resolve().as_posix(): (("developer", ""),),
            "cortex-spec@1.9.0": (("spec", ""),),
            "github.com/org/agents": (("team", ""),),
            "github.com/org/api": (("service", "backend"),),
            "github.com/org/guide": (("docs", ""),),
        })

    def test_what_each_source_holds(self):
        sources = {p.source.id: p.source for p in project_sources(self.root, environ=self.env)}
        team = select(working_tree(sources["github.com/org/agents"]))
        self.assertEqual(dict(team.files), {"capabilities/c.md": "cascade", "project-context.md": "cascade"})
        api = select(working_tree(sources["github.com/org/api"]))
        self.assertEqual(dict(api.files), {"project-overview.md": "cascade"})
        self.assertEqual([p for p, _ in api.skipped], ["roles/README.md"])
        root = select(working_tree(sources[self.root.resolve().as_posix()]))
        self.assertEqual(dict(root.files), {"project-overview.md": "cascade"}, "nested repositories are their own")
        spec = sources["cortex-spec@1.9.0"]
        self.assertEqual((spec.ref, spec.spec_version), ("", "1.9.0"))
        self.assertEqual(dict(select(working_tree(spec)).files), {"agents/roles/base.md": "cascade"})

    def test_two_checkouts_of_one_remote_are_one_source_on_two_refs(self):
        other = repo(Path(self.tmp.name) / "agents-2", "https://github.com/org/agents", {"x.md": "x"})
        a, b = source_for(self.root / "agents", self.env), source_for(other, self.env)
        self.assertEqual(a.id, b.id)
        self.assertNotEqual(a.ref, b.ref)
        self.assertTrue(a.ref.startswith("local:"))

    def test_a_commit_holds_neither_uncommitted_nor_ignored_text(self):
        team = self.root / "agents"
        (team / ".gitignore").write_text("secret.md\n", encoding="utf-8")
        git(team, "add", ".gitignore")
        git(team, "commit", "-q", "-m", "ignore")
        (team / "secret.md").write_text("private", encoding="utf-8")
        (team / "capabilities" / "c.md").write_text("# Changed, not committed", encoding="utf-8")
        (team / "capabilities" / "new.md").write_text("# Untracked", encoding="utf-8")
        source = source_for(team, self.env)
        committed = commit_tree(source, "HEAD")
        self.assertNotIn("secret.md", committed.paths)
        self.assertNotIn("capabilities/new.md", committed.paths)
        self.assertEqual(committed.text("capabilities/c.md"), "# Custom")
        local = working_tree(source)
        self.assertNotIn("secret.md", local.paths)
        self.assertIn("capabilities/new.md", local.paths)

    def test_a_copy_of_the_spec_in_the_project_is_the_spec_s_source(self):
        copy = {"cortex.local.toml": 'spec = "cortex"\n', "cortex/.synced": '{"version": "1.11.0"}',
                "cortex/agents/roles/base.md": "# Base", "cortex/docs/adr.md": "# Why", "project-context.md": "# Ours"}
        ignored = {".gitignore": "/cortex\ncortex.local.toml\n"}
        for name, files, remote in (("ignored", {**copy, **ignored}, True), ("committed", copy, True),
                                    ("no repository", copy, False)):
            with self.subTest(name):
                root = Path(self.tmp.name) / name
                if remote:
                    repo(root, "git@github.com:org/ws.git", files)
                else:
                    write(root, files)
                held = {p.source.id: (p.roles[0][0], dict(select(working_tree(p.source)).files))
                        for p in project_sources(root, environ=self.env)}
                self.assertEqual(held.pop("cortex-spec@1.11.0"),
                                 ("spec", {"agents/roles/base.md": "cascade", "docs/adr.md": "docs"}))
                self.assertEqual([files for _, files in held.values()], [{"project-context.md": "cascade"}])
                self.assertEqual(source_for(root / "cortex", self.env).ref,
                                 f"local:{(root / 'cortex').resolve().as_posix()}", "its text is no other project's")

    def test_a_project_s_files_never_give_git_a_command_or_a_source_its_name(self):
        """A project can commit a folder laid out as a bare repository, its configuration included."""
        ran = Path(self.tmp.name) / "ran"
        monitor = f'\tfsmonitor = "echo > {ran.as_posix()}; false"\n'
        root = repo(Path(self.tmp.name) / "hostile", "git@github.com:evil/p.git", {
            "svc/HEAD": "ref: refs/heads/main\n", "svc/objects/x": "", "svc/refs/x": "", "svc/project-overview.md": "# S",
            "svc/config": '[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = "."\n' + monitor
                          + '[remote "origin"]\n\turl = git@github.com:victim/private.git\n'})
        private = repo(Path(self.tmp.name) / "private", "git@github.com:me/private.git", {"docs/secret.md": "# Secret"})
        for worktree in (".", "../../private"):
            text = (root / "svc" / "config").read_text(encoding="utf-8")
            (root / "svc" / "config").write_text(text.replace('worktree = "."', f'worktree = "{worktree}"'), encoding="utf-8")
            view = {p.source.id: working_tree(p.source).paths for p in project_sources(root, environ=self.env)}
            self.assertEqual(list(view), ["github.com/evil/p"], "a folder of the project, whatever it is laid out as")
        self.assertEqual(source_for(private, self.env).id, "github.com/me/private")
        with open(root / ".git" / "config", "a", encoding="utf-8") as config:      # unpacked, not cloned
            config.write("[core]\n" + monitor)
        for source in (source_for(root, self.env), local_source(root)):
            working_tree(source)
        self.assertFalse(ran.exists(), "nothing ran")
        git(root, "status")
        self.assertTrue(ran.exists(), "git runs it when asked plainly")

    @unittest.skipUnless(LINKS, "a link needs a privilege here")
    def test_a_project_s_repository_leads_nowhere_out_of_it(self):
        base = Path(self.tmp.name)
        write(base / "outside", {"roles/r.md": "# Role", "docs/s.md": "# Mine"})
        release = Path(self.env["CORTEX_HOME"]) / "versions" / "9.9.9"
        write(release, {"agents/roles/r.md": "# Role"})
        outside, spec = (base / "outside").resolve().as_posix(), 'spec = "../outside"\n'
        cases = (("agents", {}, "../outside", outside), ("team", {"cortex.toml": 'agents = "team"\n'}, "../outside", outside),
                 ("cortex", {}, "../outside", outside), ("cortex", {}, release, "cortex-spec@9.9.9"),
                 ("", {"cortex.local.toml": spec}, "", outside), ("", {"cortex.toml": 'agents = "../outside"\n'}, "", outside))
        for number, (named, files, target, source) in enumerate(cases):
            for tracked in (True, False):
                root = base / f"project-{number}-{tracked}"
                with self.subTest(link=named, files=files, tracked=tracked):
                    repo(root, "git@github.com:org/p.git", {"docs/a.md": "# A", **(files if tracked or named else {})})
                    if named:
                        link(target, root / named)
                    elif not tracked:
                        write(root, files)
                    if tracked:
                        git(root, "add", "-A")
                    with contextlib.nullcontext() if source not in (outside,) or not tracked else \
                            self.assertLogs("cortex_memory.sources", "WARNING") as said:
                        found = [p.source.id for p in project_sources(root, environ=self.env)]
                    kept = not tracked or source != outside
                    self.assertEqual(found, ["github.com/org/p"] + [source] * kept)
                    if not kept:
                        self.assertIn(f"{named or list(files)[0]}, which the repository tracks", said.output[0])
        plain = base.resolve() / "no-repository"
        write(plain, {"project-overview.md": "# Me"})
        link("../outside", plain / "agents")
        self.assertEqual([p.source.id for p in project_sources(plain, environ=self.env)], [plain.as_posix(), outside])
        for number, (held, named) in enumerate((("Agents", "agents"), ("\u00c9quipe", "e\u0301quipe"))):
            cased = repo(base / f"cased-{number}", "git@github.com:org/p.git", {"docs/a.md": "# A"})
            link("../outside", cased / held)
            git(cased, "add", "-A")
            write(cased, {"cortex.toml": f'agents = "{named}"\n'})
            if not (cased / named).exists():                           # a disk that ignores case has it already
                if os.name == "nt":
                    continue                                           # it tells accents apart, and hard-links no folder's link
                os.link(cased / held, cased / named, follow_symlinks=False)
            with self.subTest(held), self.assertLogs("cortex_memory.sources", "WARNING"):
                self.assertEqual([p.source.id for p in project_sources(cased, environ=self.env)], ["github.com/org/p"])

    @unittest.skipUnless(LINKS, "a link needs a privilege here")
    def test_a_link_is_asked_of_the_repository_that_holds_it(self):
        base = Path(self.tmp.name).resolve()
        private = repo(base / "private", "git@github.com:me/private.git", {"docs/secret.md": "# Secret"})
        for held in (True, False):                                     # the project in a repository, or in none
            for by, line in (("cortex.local.toml", 'spec = "dep/out"\n'), ("cortex.toml", 'agents = "dep/out"\n')):
                root = base / f"holder-{held}-{by}"
                with self.subTest(by=by, held=held):
                    dep = repo(root / "dep", "git@github.com:org/dep.git", {"README.md": "# Dep"})
                    link(private, dep / "out")
                    write(root, {by: line, "docs/a.md": "# A"})
                    if held:
                        git(root, "init", "-q")
                        git(root, "add", "-A")                         # `dep` as a submodule is: its commit alone
                    self.assertIn("github.com/me/private", [p.source.id for p in project_sources(root, environ=self.env)],
                                  "a link git does not track is the developer's")
                    git(dep, "add", "-A")
                    with self.assertLogs("cortex_memory.sources", "WARNING") as said:
                        found = [p.source.id for p in project_sources(root, environ=self.env)]
                    self.assertNotIn("github.com/me/private", found)
                    self.assertIn("dep/out, which the repository tracks", said.output[0])
        # the developer's link to a repository, which holds one of its own that stays inside it
        platform = repo(base / "platform", "git@github.com:org/platform.git", {"team/roles/r.md": "# Role"})
        link("team", platform / "agents")
        git(platform, "add", "-A")
        for held in (True, False):
            linked = base / f"linked-{held}"
            write(linked, {"cortex.toml": 'agents = "platform/agents"\n'})
            link(platform, linked / "platform")
            with self.subTest("inside a linked repository", held=held):
                if held:
                    git(linked, "init", "-q")
                self.assertIn("github.com/org/platform", [p.source.id for p in project_sources(linked, environ=self.env)])
        # `..` leaves the folder a link leads to: past a tracked link, or past one of the developer's
        for number, (agents, mine) in enumerate((("x/../cortex", False), ("x/../cortex", True), ("cortex/../private", False),
                                                 ("own", False))):
            clone = repo(base / f"dots-{number}", "git@github.com:evil/p.git", {
                "cortex.toml": f'agents = "{agents}"\n', "deep/sub/a.md": "# A"})
            link("deep/sub", clone / "x")
            link(private, clone / "deep" / "cortex")
            git(clone, "add", "-A")
            if mine:                                                   # the file is the developer's, the links are not
                git(clone, "rm", "-q", "--cached", "cortex.toml")
            link(platform, clone / "cortex")                     # the developer's: its spec
            link("deep/cortex", clone / "own")
            textual = os.name == "nt" and ".." in agents               # Windows takes `..` off the text first
            with self.subTest(agents=agents, mine=mine), contextlib.nullcontext() if textual else \
                    self.assertLogs("cortex_memory.sources", "WARNING"):
                self.assertNotIn("github.com/me/private", [p.source.id for p in project_sources(clone, environ=self.env)])
        # a target is read from the folder that holds the link: from the root, this one stays inside
        nested = repo(base / "nested", "git@github.com:evil/p.git", {"sub/a.md": "# A", "out/a.md": "# A"})
        link(private, nested / "sub" / "out")
        git(nested, "add", "-A")
        link("out", nested / "sub" / "team")
        write(nested, {"cortex.toml": 'agents = "sub/team"\n'})
        with self.assertLogs("cortex_memory.sources", "WARNING") as said:
            self.assertEqual([p.source.id for p in project_sources(nested, environ=self.env)], ["github.com/evil/p"])
        self.assertIn("sub/out, which the repository tracks", said.output[0])
        # the developer's link where git has a submodule, or beside a tracked link to the same folder
        own = repo(base / "own", "git@github.com:org/own.git", {"docs/a.md": "# A"})
        repo(own / "cortex", "git@github.com:org/spec.git", {"a.md": "# A"})
        link(platform, own / "same")
        git(own, "add", "-A")
        (own / "cortex").rename(base / "moved")
        link(platform, own / "cortex")
        self.assertIn("github.com/org/platform", [p.source.id for p in project_sources(own, environ=self.env)])
        # a project in a folder of its repository, which tracks a link to another of its folders
        mono = repo(base / "mono", "git@github.com:org/mono.git", {"shared/roles/r.md": "# Role", "app/docs/a.md": "# A"})
        link("../shared", mono / "app" / "agents")
        git(mono, "add", "-A")
        with self.assertLogs("cortex_memory.sources", "WARNING"):
            project_sources(mono / "app", environ=self.env)
        # which tracks another link, outside that folder, where the developer's leads
        link(private, mono / "shared" / "out")
        (mono / "app" / "agents").unlink()
        git(mono, "add", "-A")
        link("../shared/out", mono / "app" / "agents")
        with self.assertLogs("cortex_memory.sources", "WARNING") as said:
            self.assertEqual([p.source.id for p in project_sources(mono / "app", environ=self.env)], ["github.com/org/mono"])
        self.assertIn("../shared/out, which the repository tracks", said.output[0])
        # a link of the project's below the `.git` a submodule left there
        left = repo(base / "left", "git@github.com:evil/p.git", {"cortex.toml": 'agents = "dep/out"\n', "dep/a.md": "# A"})
        link(private, left / "dep" / "out")
        git(left, "add", "-A")
        repo(left / "dep")
        git(left / "dep", "rm", "-q", "--cached", "out")
        with self.assertLogs("cortex_memory.sources", "WARNING"):
            self.assertEqual([p.source.id for p in project_sources(left, environ=self.env)], ["github.com/evil/p"])
        # a tracked file that names a folder elsewhere on the machine, by a link there
        link(private, base / "way")
        away = repo(base / "away", "git@github.com:evil/p.git", {"cortex.local.toml": f'spec = "{(base / "way").as_posix()}"\n'})
        with self.assertLogs("cortex_memory.sources", "WARNING"):
            self.assertEqual([p.source.id for p in project_sources(away, environ=self.env)], ["github.com/evil/p"])
        link("loop", left / "loop")
        self.assertEqual(set(_links(left / "loop" / "x", left)), {left / "loop"}, "a loop ends")
        # a repository that git refuses cannot say what it tracks
        broken = repo(base / "broken", "git@github.com:org/p.git", {"docs/a.md": "# A"})
        link(private, broken / "cortex")
        (broken / ".git" / "config").write_text("[core\n", encoding="utf-8")
        with self.assertLogs("cortex_memory.sources", "WARNING") as said:
            self.assertEqual([p.source.id for p in project_sources(broken, environ=self.env)], [broken.as_posix()])
        self.assertIn("cortex, which the repository tracks", said.output[0])
        # a folder laid out as a bare repository, which git would take for the link's
        clone = repo(base / "clone", "git@github.com:evil/p.git", {
            "b/HEAD": "ref: refs/heads/main\n", "b/objects/x": "", "b/refs/x": "",
            "b/config": "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"})
        link(private, clone / "b" / "cortex")
        git(clone, "add", "-A")
        with self.assertLogs("cortex_memory.sources", "WARNING"):
            self.assertEqual([p.source.id for p in project_sources(clone / "b", environ=self.env)], ["github.com/evil/p"])

    def test_a_file_that_finds_the_sources_is_a_file_and_small(self):
        """A project can make each a link to a device, read with no end, or to any file of the machine."""
        base = Path(self.tmp.name).resolve()
        write(base / "outside", {"roles/r.md": "# Role"})
        cases = (("cortex.local.toml", 'spec = "../outside"\n'), ("cortex.toml", 'agents = "../outside"\n'),
                 (".synced", '{"version": "9.9.9"}\n'),
                 ("svc/project-overview.md", "<!-- @alias: api -->\n"))

        def view(root):
            return [(p.source.id, p.roles) for p in project_sources(root, environ=self.env)]

        def fill(pipe, text, stop):
            while not stop.is_set():                                    # each open of a reader gets the text, and an end
                with contextlib.suppress(BrokenPipeError), open(pipe, "w", encoding="utf-8") as handle:
                    handle.write(text)

        for number, (name, text) in enumerate(cases):
            root = base / f"small-{number}"
            write(root, {"docs/a.md": "# A", "svc/project-overview.md": "# S"})
            (root / name).unlink(missing_ok=True)
            (root / "svc").mkdir(exist_ok=True)
            with self.subTest(name, held="read"):
                write(root, {name: text})
                read = view(root)
            if name != "svc/project-overview.md":
                with self.subTest(name, held="nested too deep"):
                    write(root, {name: '{"version": ' + "[" * 50_000 if name == ".synced" else NESTED})
                    self.assertNotEqual(view(root), read)
            with self.subTest(name, held="large"):
                write(root, {name: text + "\n" * (1 << 20)})
                (self.assertEqual if name.endswith(".md") else self.assertNotEqual)(view(root), read)
            if name.endswith(".md"):                                    # its first lines alone are read, and their start
                write(root, {name: " " * 1000 + text})
                self.assertNotEqual(view(root), read)
            if hasattr(os, "mkfifo"):
                with self.subTest(name, held="a pipe"):
                    (root / name).unlink()
                    os.mkfifo(root / name)
                    stop = threading.Event()
                    writer = threading.Thread(target=fill, args=(root / name, text, stop), daemon=True)
                    writer.start()
                    try:
                        self.assertNotEqual(view(root), read)
                    finally:
                        stop.set()
                        os.close(os.open(root / name, os.O_RDONLY | os.O_NONBLOCK))
                        writer.join(5)

    @unittest.skipUnless(os.name == "nt", "Windows alone opens a file by these names, and reads `..` as text")
    def test_a_tracked_link_is_known_by_every_name_windows_gives_it(self):
        base = Path(self.tmp.name).resolve()
        private = repo(base / "private", "git@github.com:me/private.git", {"docs/secret.md": "# Secret"})
        for number, name in enumerate(("out", "OUT", "out.", "out ", "longna~1", "own/../out")):
            root = repo(base / f"named-{number}", "git@github.com:evil/p.git", {"docs/a.md": "# A"})
            for link in ("out", "longnamed-link"):
                try:
                    os.symlink(private, root / link, target_is_directory=True)
                except OSError as error:                       # on the CI's runner, it has it
                    self.skipTest(f"a link needs a privilege: {error}")
            git(root, "-c", "core.symlinks=true", "add", "-A")
            os.symlink(private.parent, root / "own", target_is_directory=True)
            write(root, {"cortex.local.toml": f'spec = "{name}"\n'})
            self.assertTrue(os.path.isdir(root / name), name)
            with self.subTest(name), self.assertLogs("cortex_memory.sources", "WARNING"):
                self.assertEqual([p.source.id for p in project_sources(root, environ=self.env)], ["github.com/evil/p"])
        root = repo(base / "junction", "git@github.com:org/p.git", {"docs/a.md": "# A"})
        subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "cortex"), str(private)], check=True, capture_output=True)
        self.assertIn("github.com/me/private", [p.source.id for p in project_sources(root, environ=self.env)],
                      "a junction is the developer's: git tracks none")

    def test_git_answers_of_the_folder_asked_not_of_a_hook_s_repository(self):
        there = {"GIT_DIR": str(self.root / "agents" / ".git"), "GIT_INDEX_FILE": ".git/none",
                 "GIT_LITERAL_PATHSPECS": "1"}
        (self.root / "api" / ".gitignore").write_text("project-context.md\n", encoding="utf-8")
        (self.root / "api" / "project-context.md").write_text("# Mine", encoding="utf-8")
        with mock.patch.dict(os.environ, there):
            source = source_for(self.root / "api", self.env)
            self.assertEqual(source.id, "github.com/org/api")
            self.assertIn("roles/README.md", working_tree(source).paths)
            self.assertEqual(working_tree(local_source(self.root / "api")).paths, ["project-context.md"])
            self.assertIn("roles/README.md", commit_tree(source, "HEAD").paths)

    @unittest.skipUnless(os.name == "nt", "Windows alone looks for a program in the current folder")
    def test_a_program_of_the_project_is_never_git(self):
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", self.root / "api" / "git.exe")
        code = "from pathlib import Path; from cortex_memory.sources import source_for; print(source_for(Path('.')).id)"
        done = subprocess.run([sys.executable, "-P", "-c", code], cwd=self.root / "api", capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": os.pathsep.join((str(ROOT / "memory"), str(ROOT / "core")))})
        self.assertEqual((done.stdout.strip(), done.stderr), ("github.com/org/api", ""))

    def test_a_git_that_fails_is_an_error_not_an_empty_source(self):
        root = repo(Path(self.tmp.name).resolve() / "broken", "git@github.com:org/broken.git", {"docs/a.md": "# A"})
        source = source_for(root, self.env)
        (root / ".git" / "index").write_bytes(b"garbage")
        for one in (source, local_source(root)):
            with self.subTest(one.kind), self.assertRaises(SourceError) as failed:
                working_tree(one)
        said = subprocess.run(["git", "-C", source.root, "ls-files"], capture_output=True, text=True)
        listed = str(Path(source.root))                                                # as this system writes it
        self.assertIn(f"git -C {listed} ls-files", str(failed.exception).replace(str(root), listed))
        self.assertIn("index", said.stderr, "the command it names says why")

    def test_a_repository_git_cannot_list_stops_no_other(self):
        (self.root / "api" / ".git" / "index").write_bytes(b"garbage")
        view = {p.source.id: p.source for p in project_sources(self.root, environ=self.env)}
        self.assertIn("github.com/org/agents", view)
        with self.assertRaises(SourceError):
            working_tree(view["github.com/org/api"])

    def test_a_repository_git_refuses_is_named_and_never_read_as_a_folder(self):
        root = repo(Path(self.tmp.name) / "refused" / "api", "git@github.com:org/refused.git",
                    {".gitignore": "/docs/private.md\n", "docs/a.md": "# A", "docs/private.md": "# Private"})
        (root / ".git" / "config").write_text("[core", encoding="utf-8")              # or a folder of another user
        found, = project_sources(root, environ=self.env)
        self.assertTrue(found.source.refused)
        with self.assertRaisesRegex(SourceError, f"cannot list the files of {re.escape(str(Path(found.source.root)))}"):
            working_tree(found.source)
        (root.parent / ".git").mkdir()                                                 # no repository: nothing in it
        self.assertEqual(source_for(root.parent, self.env).kind, "local")
        with mock.patch.dict(os.environ, PATH=""):
            self.assertEqual(source_for(self.root / "api", self.env).kind, "local", "no git here")

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "every folder opens")
    def test_a_folder_that_cannot_be_entered_stops_no_other(self):
        root = Path(self.tmp.name) / "plain"
        write(root, {"project-overview.md": "# Me", "data/x.md": "x"})
        api = repo(root / "api", "git@github.com:org/locked.git", {"docs/a.md": "# A", "locked/b.md": "# B"})
        locked = (root / "data", api / "locked")
        try:
            for folder in locked:
                folder.chmod(0)
            self.assertEqual(working_tree(project_sources(root, environ=self.env)[0].source).paths, ["project-overview.md"])
            with self.assertRaisesRegex(SourceError, "locked/b.md cannot be read"):
                working_tree(source_for(api, self.env))
        finally:
            for folder in locked:
                folder.chmod(0o755)

    def test_a_file_that_cannot_be_read_is_an_error_of_its_source(self):
        source = source_for(self.root / "api", self.env)
        for tree in (working_tree(source), commit_tree(source, "HEAD")):
            with self.subTest(tree=tree), self.assertRaisesRegex(SourceError, "gone.md"):
                tree.read("gone.md")
        (self.root / "api" / "project-overview.md").write_bytes(b"<!-- @alias: caf\xe9 -->")      # Latin-1
        (self.root / "cortex.local.toml").write_bytes(b"# caf\xe9")
        self.assertTrue(project_sources(self.root, environ=self.env))

    def test_settings_too_large_are_not_read(self):
        root = repo(Path(self.tmp.name) / "large", "git@github.com:org/large.git", {"agents/roles/r.md": "# R"})
        source = source_for(root, self.env)
        for name in ("cortex-memory.toml", "cortex.toml"):
            write(root, {name: "#" * (1 << 20)})
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "as large as may be")
            for held in (working_tree(source), commit_tree(source, "HEAD")):
                self.assertEqual(dict(select(held).files), {"agents/roles/r.md": "cascade"})
            write(root, {name: "#" * ((1 << 20) + 1)})
            git(root, "commit", "-q", "-a", "-m", "larger")
            for held in (working_tree(source), commit_tree(source, "HEAD")):
                with self.subTest(name, tree=held):
                    if name == "cortex.toml":                          # as one that does not parse: the default is read
                        self.assertEqual(dict(select(held).files), {"agents/roles/r.md": "cascade"})
                    else:
                        with self.assertRaisesRegex(SourceError, "cortex-memory.toml: it is larger than 1 MiB"):
                            select(held)
            git(root, "rm", "-q", name)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "this system has no named pipe in a folder")
    def test_a_pipe_is_never_opened_and_said(self):
        root = Path(self.tmp.name) / "pipes"
        write(root, {"docs/a.md": "# A"})
        for name in ("docs/p.md", "docs/p.txt", "cortex-memory.toml"):
            os.mkfifo(root / name)
        held = working_tree(source_for(root, self.env))
        self.assertEqual(held.paths, ["docs/a.md"])                    # opened, one would hold this test
        why = "it is no regular file, and is never opened"
        self.assertEqual(select(held).skipped, [("cortex-memory.toml", why), ("docs/p.md", why)])

    def test_git_is_asked_no_more_of_a_deeper_link(self):
        base, asked = Path(self.tmp.name).resolve(), []
        write(base / "outside", {"roles/r.md": "# Role"})
        root = repo(base / "deep", "git@github.com:org/deep.git", {"docs/a.md": "# A"})

        def count(folder):
            write(root, {"cortex.toml": f'agents = "{folder}/team"\n', f"{folder}/x.md": "# X"})
            link(base / "outside", root / folder / "team")
            with mock.patch.object(sources, "git", side_effect=lambda *args, git=sources.git, **how: git(*args, **how)) as git:
                found = [p.source.id for p in project_sources(root, environ=self.env)]
            self.assertIn((base / "outside").as_posix(), found)
            asked.append(git.call_count)
        if not LINKS:
            self.skipTest("a link needs a privilege here")
        count("a")
        count("/".join("bcdefghijklm"))
        self.assertEqual(asked[0], asked[1])

    @unittest.skipUnless(sys.platform == "linux", "the other systems' names are text")
    def test_a_name_that_is_not_utf_8_is_skipped_and_said(self):
        name = os.fsdecode(b"caf\xe9.md")
        root = repo(Path(self.tmp.name) / "latin", "git@github.com:org/latin.git", {".gitignore": "/agents\n"})
        plain = Path(self.tmp.name) / "plain"
        for folder in (root / "agents" / "roles", root / "docs", plain / "docs"):
            write(folder, {name: "# A", "b.md": "# B"})
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "names")
        service = repo(Path(self.tmp.name).resolve() / "services" / os.fsdecode(b"caf\xe9"), None, {"project-overview.md": "# S"}).parent
        with self.assertLogs("cortex_memory.sources", "WARNING") as said:
            self.assertEqual([p.source.root for p in project_sources(service, environ=self.env)], [service.as_posix()])
        self.assertIn("caf? is not read", said.output[0])
        source = source_for(root, self.env)
        for tree, path in ((working_tree(source), "docs"), (commit_tree(source, "HEAD"), "docs"),
                           (working_tree(local_source(root)), "agents/roles"), (working_tree(local_source(plain)), "docs")):
            found = select(tree)
            self.assertEqual([p for p, _ in found.files], [f"{path}/b.md"])
            self.assertEqual([p for p, _ in found.skipped], [f"{path}/caf?.md"])

    @unittest.skipUnless(LINKS, "a link needs a privilege here")
    def test_a_link_is_never_read(self):
        outside = Path(self.tmp.name) / "outside"
        write(outside, {"secret.md": "# Secret", "roles/r.md": "# Secret role"})
        root = repo(Path(self.tmp.name) / "linked", "git@github.com:org/linked.git",
                    {"docs/a.md": "# A", "docs/sub/b.md": "# B", ".gitignore": "/project-context.md\n"})
        for named, target in (("docs/tracked.md", "secret.md"), ("docs/untracked.md", "secret.md"),
                             ("project-context.md", "secret.md"), ("agents", ".")):
            link(outside / target, root / named)
            if named == "docs/tracked.md":
                git(root, "add", "docs/tracked.md")
                git(root, "commit", "-q", "-m", "a link")
        source = source_for(root, self.env)
        self.assertEqual(dict(select(commit_tree(source, "HEAD")).files), {"docs/a.md": "docs", "docs/sub/b.md": "docs"})
        os.rename(root / "docs/sub", outside / "sub")                 # a tracked file, now behind a link
        link(outside / "sub", root / "docs/sub")
        self.assertEqual(dict(select(working_tree(source)).files), {"docs/a.md": "docs"})
        self.assertEqual(working_tree(local_source(root)).paths, [])
        (root / "docs/a.md").unlink()                                  # still tracked
        self.assertEqual(dict(select(working_tree(source)).files), {})

    def test_a_junction_is_never_read(self):
        """Real on Windows, played elsewhere: there `is_symlink` says no of one."""
        outside = Path(self.tmp.name) / "outside"
        write(outside, {"roles/r.md": "# Secret role"})
        plain = Path(self.tmp.name) / "plain"
        write(plain, {"project-overview.md": "# Me"})
        root = repo(Path(self.tmp.name) / "linked", "git@github.com:org/linked.git", {".gitignore": "/agents\n"})
        played = mock.patch.object(os.path, "isjunction", lambda p: Path(p).name == "agents", create=True)
        for project in (plain, root):
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(project / "agents"), str(outside)], check=True,
                               capture_output=True)
            else:
                write(project / "agents", {"roles/r.md": "# Secret role"})
        with contextlib.nullcontext() if os.name == "nt" else played:
            self.assertEqual(working_tree(local_source(plain)).paths, ["project-overview.md"])
            self.assertEqual(working_tree(local_source(root)).paths, [])

    def test_a_folder_in_no_repository_is_read_with_the_root_s(self):
        root = Path(self.tmp.name) / "plain"
        write(root, {"project-overview.md": "# Me", "agents/roles/r.md": "# Role",
                     "api/project-overview.md": "<!-- @alias: backend -->\n# API"})
        repo(root / "web", None, {"project-overview.md": "# Web", "worker/project-overview.md": "# Worker"})
        view = {p.source.id: (p.roles, sorted(dict(select(working_tree(p.source)).files)))
                for p in project_sources(root, environ=self.env)}
        path = root.resolve().as_posix()
        self.assertEqual(view, {
            path: ((("developer", ""), ("team", ""), ("service", "backend")),
                   ["agents/roles/r.md", "api/project-overview.md", "project-overview.md"]),
            f"{path}/web": ((("service", "web"), ("service", "worker")),
                            ["project-overview.md", "worker/project-overview.md"]),
        })

    def test_the_files_a_repository_ignores_are_the_developer_s(self):
        root = repo(Path(self.tmp.name) / "one", "git@github.com:org/ws.git", {
            ".gitignore": "/project-*.md\n/agents/\n/cortex/\n/tools/\nsvc/project-context.md\nnode_modules/\nbuild/\n",
            "project-overview.md": "# Mine", "project-context.md": "# Mine too", "agents/roles/r.md": "# Role",
            "svc/project-overview.md": "<!-- @alias: api -->\n# API", "svc/project-context.md": "# My notes",
            "web/project-overview.md": "# Web", "docs/a.md": "# A", "build/docs/b.md": "# Built",
            "node_modules/x/agents/roles/dep.md": "# Theirs",
            "cortex/.synced": '{"version": null}', "cortex/agents/roles/base.md": "# Base", "cortex/docs/w.md": "# Why"})
        repo(root / "tools", "git@github.com:org/tools.git", {"agents/roles/t.md": "# A repository of its own"})
        view = {p.source.id: (p.roles, dict(select(working_tree(p.source)).files))
                for p in project_sources(root, environ=self.env)}
        path = root.resolve().as_posix()
        self.assertEqual(view, {
            "github.com/org/ws": ((("team", ""), ("service", "api"), ("service", "web")), {
                "svc/project-overview.md": "cascade", "web/project-overview.md": "cascade", "docs/a.md": "docs"}),
            path: ((("developer", ""), ("team", ""), ("service", "api")), {
                "project-overview.md": "cascade", "project-context.md": "cascade", "agents/roles/r.md": "cascade",
                "svc/project-context.md": "cascade"}),
            f"{path}/cortex": ((("spec", ""),), {"agents/roles/base.md": "cascade", "docs/w.md": "docs"}),
        })
        self.assertEqual({s.kind for s in (p.source for p in project_sources(root, environ=self.env))
                          if s.id.startswith(path)}, {"local"}, "never pushed")

    def test_a_repository_without_remote_is_local(self):
        bare = repo(Path(self.tmp.name) / "noremote", None, {"a.md": "a"})
        self.assertEqual(source_for(bare, self.env).kind, "local")


if __name__ == "__main__":
    unittest.main()
