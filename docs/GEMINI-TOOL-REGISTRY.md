# Gemini tool-name compatibility (GLP-1)

Inspected installed **agy 1.6.1**, reported by `agy --version`, on
2026-12-19. No account or credential files were read or changed.

## Evidence

The installed distribution is a standalone executable. Its embedded package
documentation was inspected with:

```sh
agy --version
agy --help
agy help agent
strings "$(command -v agy)" > /tmp/agy-package-strings.txt
rg -n 'tools: \[read_file|When taking actions|Exact pattern matching|Locate files and directories|precise editing tools|finish.*tool' /tmp/agy-package-strings.txt
```

Relevant embedded documentation excerpts:

- `migrate-agent-settings` documents native custom-agent frontmatter:
  `tools: [read_file, edit_file, write_file, run_command, manage_task, search_web]`.
- The coding tool instructions name `grep_search`, `find_by_name`, `view_file`,
  `write_to_file`, `edit_file`, `multi_replace_file_content`, and `list_dir`
  as specialized tools.
- The local-search priority table documents `grep_search` as exact pattern
  matching across the filesystem and `find_by_name` as locating files and
  directories by name.
- Editing instructions explicitly name `replace_file_content`.
- The embedded workflow documentation describes returning results by calling
  the `finish` tool.

[The versioned fixture](../tests/fixtures/agy/registry-1.6.1.json) records the
execution-lane names documented by that installed package. It is a documented
subset, **not an exhaustive runtime registry dump**. The regression test checks
all allowlisted names, generated agent frontmatter and permission allow rules
against this independent list, for implementation and review. Update this
evidence from the installed package when upgrading agy; do not add guessed
aliases to satisfy the test. Strings elsewhere in the binary, including protocol
fields named `delete_file` or `list_directory`, do not prove registration.

| Capability | Mapping or technical gap |
| --- | --- |
| Delete file/directory | Gap: no documented native delete tool; reported executor errors confirm `delete_file` and `delete_directory` are unregistered. Both remain excluded and denied. Receipts record deletion as refused. |
| Directory listing | `list_dir`; `find_by_name` also supports locating directories by name. |
| Content search | `grep_search`; `search_files` is excluded. |

Listing and search retain PR 180's path, glob, protected-entry, symlink,
recursive-descendant and bounded-scan checks. Deletion cannot be authorized
through an unsupported alias. Model-directed commands remain refused.

## Manual startup smoke check

`agy --help` and `agy help agent` expose no settings-validation/dry-run mode or
registry-list command. `agy help tools` and `agy help components` report unknown
subcommands. `--help` only parses help: it does **not** validate the agent tool
list or construct an executor. The plugin `validate` command validates plugin
packages, not session settings.

On a host that permits agy initialization, build both lane configurations using
the actual settings and agent generators below. This uses an isolated home and
synthetic workspace, and leaves the artifacts available for inspection:

```sh
PYTHONPATH=src python3 - <<'PY'
import json
import tempfile
from pathlib import Path
from agent_bridge.execution import gemini_task

root = Path(tempfile.mkdtemp(prefix="agy-startup-smoke-"))
(root / "home").mkdir()
for lane in ("execution", "review"):
    workspace = root / lane
    workspace.mkdir()
    (workspace / ".git").mkdir()  # Stop ancestor customization discovery.
    (workspace / "marker.txt").write_text("synthetic smoke fixture\n")
    gemini_task._install_worktree_guards(workspace, "smoke", readonly=lane == "review")
    gemini_task._scoped_settings(workspace, root / f"{lane}.json", readonly=lane == "review")
print(root)
PY
```

Set `smoke_root` to the printed directory and `agy_bin` to the absolute CLI
executable. From each lane directory, launch the CLI with the isolated home:

```sh
cd "$smoke_root/execution"
HOME="$smoke_root/home" XDG_CONFIG_HOME="$smoke_root/home" XDG_CACHE_HOME="$smoke_root/home" \
  "$agy_bin" --no-server --sandbox --disable-slash-commands \
  --settings "$smoke_root/execution.json" --agent smoke
```

Repeat for `review` using `review.json`. Confirm startup has no unknown-component
errors. If executor construction is deferred until the first turn, a task-free
startup is inconclusive: on a separately authenticated disposable test profile,
manually request “Read marker.txt and finish; do not change files.” Confirm an
actual read and finish without unknown-component errors. This last step uses
inference; it is not an offline validation mode. Do not copy production
credentials into the smoke home. Remove the temporary directory afterward.

In the restricted correction environment, even `agy --no-server agent` with an
empty temporary home failed before initialization with
`listen tcp 127.0.0.1:0: bind: operation not permitted`. Therefore no live
executor validation or model/tool dispatch is claimed here. Offline tests cover
the fixture compatibility check and actual hook subprocess decisions.

## Correction verification

The new registry-name test passes with the corrected allowlist and was also run
against PR 180's original gate constants: it rejects exactly `delete_directory`,
`delete_file`, `list_directory`, and `search_files`.

In this restricted environment, the Gemini module ran 26 tests: 23 passed, two
failed to bind local HTTP servers, and the queue end-to-end check failed at
verification with verdict `read`. The unchanged base gate/task code reproduces
that same queue failure. Running the 23 runnable tests separately passed. These
results do not establish live agy execution or Windows behavior.
