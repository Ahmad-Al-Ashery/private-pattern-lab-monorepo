# Versioning: packages, tags and apps

## How it works

- **Packages** (`packages/`*) are shared code. A release is a git tag `<package>-vX.Y.Z`, for example `aml-etl-v1.1.0`.
- **Apps** (`apps/`*) are separate uv projects. Each has its own `.venv` and `uv.lock`, and each pins every package to a tag in its `pyproject.toml`:
  ```toml
  [tool.uv.sources]
  patternlab-aml-etl = { git = "ssh://git@github.com-raptorx/Ahmad-Al-Ashery/pattern-lab-monorepo.git", tag = "aml-etl-v1.1.0", subdirectory = "packages/aml-etl" }
  ```
- **Root workspace ("dev")**: the root `pyproject.toml` installs every package from the live `packages/` folder as editable. It has no tags, so it always runs your current code.

Editing `packages/` changes nothing in any app until you release a new tag and move the app's pin to it.

### What `uv sync` does

`uv sync` only installs packages into a `.venv`. It never changes your code.


| Where you run it                                                         | What it installs                                                                                                        |
| ------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| Root folder (`uv sync`)                                                  | Packages from the live `packages/` folder, into the root `.venv`                                                        |
| An app (`python run.py sync <app>`, which is `cd apps/<app> && uv sync`) | Packages from the **tags** in that app's `pyproject.toml`, into that app's `.venv`, and it updates that app's `uv.lock` |




### What `uv run pytest` at the root does

It runs the tests under `packages/` against your live code (`testpaths = ["packages"]`). It's an optional safety check before a release. It does not test any app. To test an app in its own environment, run `python run.py test <app>`.

---



## Who uses what

Find out from the pins, not from memory:

```bash
python run.py versions                                            # patternlab-* version per project
grep -rn 'tag = "' apps/*/pyproject.toml apps/training/*/pyproject.toml
grep -rln 'patternlab-ato-gnn' apps --include=pyproject.toml      # which apps use one package
cd apps/<app> && uv tree                                          # full dependency tree of one app
cd apps/<app> && uv tree --invert --package patternlab-ato-gnn    # what pulls a package in
```

Pins as of the last check (re-run `python run.py versions` to confirm):


| Package         | App (tag)                                |
| --------------- | ---------------------------------------- |
| aml-etl         | training/AML (1.0.0), inference (1.1.0)  |
| aml-graphtoken  | training/AML (1.0.0), inference (1.0.0)  |
| mule-etl        | training/Mule (1.0.0), inference (1.0.0) |
| mule-graphtoken | training/Mule (1.0.0), inference (1.0.0) |
| ato-gnn         | training/ATO (1.0.0), inference (1.0.0)  |
| ato-graphtoken  | training/ATO (1.0.0), inference (1.0.0)  |
| sequence        | inference (1.0.0)                        |
| none            | BuildingDataSet, benchmark               |


**Packages that depend on packages:** `ato-graphtoken` requires `patternlab-ato-gnn>=1.0,<2`. Releasing `ato-gnn` 2.0 means `ato-graphtoken` has to change too, or `uv lock` fails in every app that uses both. Check `dependencies` in `packages/*/pyproject.toml`.

---



## Situation A: Change only app code

The change is only under `apps/<app>/`, `env/`, or root files such as `.gitignore`.

1. Edit the files.
2. Commit and push as usual, in one commit or several.

You don't need a release, a tag, or a sync. Apps aren't pinned by anything, so the code people get is whatever is on `main`.

> Exception: if you changed the `dependencies` in `apps/<app>/pyproject.toml`, run `python run.py sync <app>` and commit the updated `apps/<app>/uv.lock` together with it.

---



## Situation B: Change a package while developing (no tag yet)



### B1. Test the package on its own

1. Edit `packages/<pkg>/...`.
2. From the root:
  ```bash
   uv sync          # root .venv now has your live package code
   uv run pytest    # run the package tests
  ```



### B2. Try an app against your uncommitted package code

1. In `apps/<app>/pyproject.toml`, under `[tool.uv.sources]`, **temporarily** replace the `git`/`tag` line with a local path:
  ```toml
   patternlab-aml-etl = { path = "../../packages/aml-etl", editable = true }      # apps/<app>
   patternlab-aml-etl = { path = "../../../packages/aml-etl", editable = true }   # apps/training/<app>
  ```
   `editable = true` is for live development: it links the app at the local package, so later edits show up without another sync.
2. Install it:
  ```bash
   python run.py sync <app>
  ```
   The app now runs your live package code.
3. Run and test the app as usual: `python run.py <app> ...`.
4. **When you're done, undo the override and don't commit it:**
  ```bash
   git checkout apps/<app>/pyproject.toml apps/<app>/uv.lock
   python run.py sync <app>        # back to the pinned tag
  ```

> To test from a pushed branch instead of local files, use
> `{ git = "...", branch = "my-branch", subdirectory = "packages/<pkg>" }` or `rev = "<sha>"`. This is temporary too: don't commit it.

---



## Situation C: Release a new package version (create the tag)

The package work is finished and you want a version that apps can pin.

1. Commit your package changes. Make sure `packages/<pkg>/` holds only what you want released (see the note below).
2. Optional: from the root, run `uv sync` and `uv run pytest`.
3. Release:
  ```bash
   python scripts/release.py <pkg> X.Y.Z --push
  ```
   This script:
  1. Sets `version = "X.Y.Z"` in `packages/<pkg>/pyproject.toml`.
  2. Runs `git add packages/<pkg>/` and commits `Release <pkg> X.Y.Z`. **This is commit 1.**
  3. Creates the tag `<pkg>-vX.Y.Z` **on commit 1**.
  4. With `--push`, pushes the commit and the tag to GitHub. Apps download by tag from GitHub, so a tag that exists only on your machine can't be used.
    tes:
    It adds the **whole** `packages/<pkg>/` folder, so any uncommitted edits there go into the release.
    It refuses a tag that already exists, so you can't release the same version twice.
    Choose the version: patch `X.Y.Z+1` for fixes, minor `X.Y+1.0` for new features that stay compatible, major `X+1.0.0` for breaking changes. A major bump can break the ranges other packages declare (see "Packages that depend on packages").

No app changes yet. Every app stays on its old tag until you do Situation D.

---



## Situation D: Move an app to a new package tag

The tag from Situation C is already pushed.

1. In `apps/<app>/pyproject.toml`, change **only the tag**:
  ```toml
   patternlab-aml-etl = { git = "...", tag = "aml-etl-v1.2.0", subdirectory = "packages/aml-etl" }
  ```
2. Sync **that app**, not the root:
  ```bash
   python run.py sync <app>
  ```
   This downloads the new tag, rewrites `apps/<app>/uv.lock`, and installs it into the app's `.venv`. Running `uv sync` at the root would ignore the app completely.
3. Optional: `python run.py test <app>` and run the app.
4. Commit both files together. **This is commit 2.**
  ```bash
   git add apps/<app>/pyproject.toml apps/<app>/uv.lock
   git commit -m "<app>: use <pkg> X.Y.Z"
   git push
  ```
   Committing the `uv.lock` means teammates, servers and the Docker build get exactly the versions you tested.

Repeat for each app you want to move, in one commit or one per app. Apps you don't touch stay on the old tag. For example, training/AML can stay on aml-etl 1.0.0 while inference uses 1.1.0.

---



## A package change from start to finish

```
edit packages/<pkg>         -> B1 / B2 while developing (no tag, nothing committed in apps)
commit package work         -> normal commit(s)
release.py <pkg> X.Y.Z      -> commit 1 + tag <pkg>-vX.Y.Z (pushed)
change tag in app           -> Situation D
python run.py sync <app>    -> updates the app's uv.lock + .venv
commit app pyproject + lock -> commit 2 (no tag)
```

The tag always points to commit 1 (the package). Commit 2 only refers to that tag by name, so the tag has to be pushed first.

## Quick reference


| I changed...                   | Release?     | Tag?             | Sync                                                    | Commits                                 |
| ------------------------------ | ------------ | ---------------- | ------------------------------------------------------- | --------------------------------------- |
| Only app code                  | No           | No               | None (unless the app's dependencies changed)            | 1 normal commit                         |
| Package, still developing      | No           | No               | Root `uv sync`, or a temporary path override in the app | None in apps                            |
| Package, ready to release      | `release.py` | Yes, on commit 1 | None                                                    | Commit 1                                |
| App should use the new package | No           | No               | `python run.py sync <app>`                              | Commit 2 (`pyproject.toml` + `uv.lock`) |


