# AGENTS.md

## Repository Role & Source of Truth

Clash / Surge / Subconverter rule-list and config repository (no app build or automated unit-test suite).

- **Edit sources only**:
  - `*.list` (root and slice directories)
  - `Subconverter-base/` configs/scripts: `*.ps1`, `*.bat`, `*.py`, `*.toml`, `*.ini`, `*.tpl`, `dlc-mapping.json`, `Clash-General.yaml`, `Extra-Node.yaml`, `Free-Sub.yaml`, `Surfboard-General.conf`
  - `.github/workflows/*.yml` and `.gitignore`
  - `readme.md`
- **Never hand-edit generated files** (overwritten on every regeneration / CI run):
  - `Clash-RuleSet-Classical/**`
  - `Clash-RuleSet-MRS/**`
  - 18 slice-index Markdown files: `{AI-Oversea,Apple,Domestic,Game,GlobalMedia,PROXY}.md` at repo root plus their mirrors in `Clash-RuleSet-Classical/` and `Clash-RuleSet-MRS/`.
- **Generated vs source**: `Subconverter-base/mihomo`, `results.json` and `results.txt` are gitignored (`.gitignore` also covers `__pycache__/`, `*.log`, `*.tmp`, `venv/`); `.venv/` self-ignores via its own `.venv/.gitignore`. Only `readme.md` + the 11 root `.list` + 6 root `.md` + `.gitignore` are tracked at the repo root.

## Rule Architecture & `.list` Conventions

- **Big list ⊇ slice (`大表 ⊇ 切片`, not 1-to-1 mirrors)**:
  - `Domestic.list` ↔ `Domestic-Services/`
  - `PROXY.list` ↔ `PROXY/`
  - `GlobalMedia.list` ↔ `Global-Services/` (note: `GlobalMedia.md` also links cross-directory `Apple/AppleMedia.list`)
  - `Apple.list` ↔ `Apple/`
  - `Game.list` ↔ `Game/`
  - `AI-Oversea.list` ↔ `AI-Oversea/`
  - `CCC-CN.list` ↔ `CCC-CN/`
  - `CCC-Global.list` ↔ `CCC-Global/` (CCC pairs have no slice-index `.md`; only the 6 above do)
  - When adding rules to a sliced group, keep both the slice `.list` and the corresponding group in the root big `.list` in sync.
- **Standalone lists**: `CN-IP.list`, `Microsoft.list`, `SpeedTest.list`, `Adblock/Adblock.list`, and `Special/*.list` have no paired slice directory.
- **Excluded non-rule `.list` files** (skipped and deleted from `Clash-RuleSet-Classical/` by `convert-list-to-classical-yaml.ps1`):
  - `Special/sources.list` (Ubuntu apt sources)
  - `Special/qBittorrent Search Plugin/Search Plugin.list` (raw URLs)
  - Their stale outputs are removed if present; the `Special/qBittorrent Search Plugin/` output dir stays empty.
- **Header & formatting rules**:
  - Group headers MUST use double-hash markers: `## > <Group>` (top-level), `## >> <Subgroup>`, and `## <Section>` for section titles, each followed by exactly one space. Do not use legacy single `# >` / `# >>`, nor space-less `##>Foo`. A full-tree scan of all 507 `.list` files reports 0 violations; plain `# 注释` lines and commented-out `#DOMAIN-…` rules are allowed (e.g. `#浏览器简洁模式下屏蔽界面资讯加载` in `Adblock/Adblock.list`).
  - Plain `#` comment lines are legal and are copied verbatim into the Classical YAML payload (so a stale `## >Foo` in a `.list` shows up in the generated YAML too — normalize the source, not the output).
  - All 507 source `.list` files are UTF-8 (no BOM) with CRLF (`\r\n`) line endings; `supplement-from-dlc.py` preserves per-file newlines (majority CRLF/LF decision), whereas `convert-list-to-classical-yaml.ps1` writes UTF-8 with BOM.
  - Supported rule types: `DOMAIN-SUFFIX`, `DOMAIN`, `DOMAIN-KEYWORD`, `DOMAIN-REGEX`, `IP-CIDR`, `IP-CIDR6` (CIDR entries use `,no-resolve`; 35,807 do, 23 legacy entries don't), plus `USER-AGENT` and `PROCESS-NAME`. Supplemented entries are ordered `DOMAIN-SUFFIX` → `DOMAIN` → `DOMAIN-KEYWORD` → `DOMAIN-REGEX`.
  - Conversion filtering: `USER-AGENT` lines are dropped in Classical YAML; `PROCESS-NAME` stays in Classical YAML but is ignored in MRS (along with `DOMAIN-KEYWORD` / `DOMAIN-REGEX`, which land in the script's `UnsupportedItems` report).
  - Special filename mapping: root `CN-IP.list` outputs `Clash-RuleSet-Classical/CN-IP-classical.yaml` (not `CN-IP.yaml`; legacy `CN-IP.yaml` is removed). `Clash-RuleSet-Classical/CN-IP-ipcidr.yaml` is maintained separately.
- **Subconverter configs (`Subconverter-base/`)** — all 14 profiles reference `all-base.tpl`:
  - Base profiles with both `.toml` + `.ini`: `AIO`, `CordCloud`.
  - `-NoReject` with both `.toml` + `.ini`: `AIO-NoReject`, `AllSub-NoReject`, `MultiSub-NoReject`, `CordCloud-NoReject`.
  - `-AdBlock` exists **TOML only**: `AllSub-AdBlock.toml`, `MultiSub-AdBlock.toml` (no `.ini`, and there is no `AIO-AdBlock` / `CordCloud-AdBlock`).
  - `AllSub` and `MultiSub` have **no base** profile — only `-AdBlock` / `-NoReject`.
  - The `Adblock/Adblock.list` ruleset line is **enabled** in base `AIO`/`CordCloud` and in the `-AdBlock` profiles, and **commented out** in every `-NoReject` profile. Config changes usually need to be mirrored across `.toml` and `.ini`, except the TOML-only `-AdBlock` variants.

## Commands & Toolchain

Run the conversion pipeline **strictly in this order** (step 2 `-Clean` deletes `Clash-RuleSet-MRS/`, wiping its `.md` files, so step 3 must run last):

```powershell
# 1. Source .list -> Clash-RuleSet-Classical/*.yaml
pwsh -NoProfile -ExecutionPolicy Bypass -File Subconverter-base/convert-list-to-classical-yaml.ps1

# 2. Classical YAML -> Clash-RuleSet-MRS/*.{domain,ipcidr}.mrs (-Clean full rebuild)
pwsh -NoProfile -ExecutionPolicy Bypass -File Subconverter-base/convert-classical-to-mrs.ps1 -Clean

# 3. Root + Classical + MRS slice-index .md (Python stdlib only)
python Subconverter-base/gen-slice-index-md.py
```

(Windows wrappers `Subconverter-base/convert-list-to-classical-yaml.bat` and `convert-classical-to-mrs.bat` invoke the same `.ps1` scripts.)

- **Platform & build requirements**:
  - The `.ps1` scripts match excluded paths with Windows `\` separators, so conversion runs assume Windows (`pwsh` 7).
  - `convert-classical-to-mrs.ps1` requires `go` in `PATH` and `Subconverter-base/mihomo` (`metacubex/mihomo` branch `Meta`, auto-cloned if missing — the clone log line says "Alpha branch" but the actual `-b Meta`; built to `$env:TEMP\mihomo-ruleset-convert.exe`). Domain rules map `DOMAIN,x -> x` and `DOMAIN-SUFFIX,x -> +.x`; mixed domain+CIDR YAMLs are split into `<stem>.domain.mrs` and `<stem>.ipcidr.mrs`.
- **DLC deduplication & supplement** (Python stdlib only; mapping in `Subconverter-base/dlc-mapping.json`):
  ```bash
  # Preview without modifying files (or pass --data-dir path/to/domain-list-community/data)
  python Subconverter-base/supplement-from-dlc.py --clone --dry-run --report dlc-report.md
  ```
  - New rules are deduplicated against **all** repo `.list` files and appended to the matched slice + big-list groups (does not regenerate YAML/MRS/MD).
  - **Two-sided completion (双边补全)**: for a paired mapping, a DLC rule present in the big-list group but missing from the slice file is appended to the slice (slices may therefore repeat a rule that another slice already has, e.g. AcFun/KuaiShou), and a DLC rule present in the slice but missing from the whole big-list file is appended to the big-list group. A one-sided deletion is thus repaired on the next run in either direction.
  - **Group sync (`syncs`)**: an optional top-level `syncs` list in `dlc-mapping.json` keeps declared groups in bidirectional sync, independent of dlc. Each entry has `members` (`file`, `group`, optional `header`/`position`) and optional `types` (default the four `DOMAIN*` types). Every member receives the union of all members' matching rules, appended in `CLASH_ORDER`; `USER-AGENT`/`PROCESS-NAME`/CIDR lines are not synced unless listed in `types`. The `AcFun.list` ↔ `KuaiShou.list` `## >> AcFun` pair is declared this way.
  - **Atomic big-list write**: the big-list group is located before writing; if it is missing the script writes *neither* side, prints `[error]`, and exits `1` (exit 0 otherwise). This prevents the unrecoverable state where a slice gets rules the big list can never receive.
  - Mapping fields: `file`, `group` (matched case-insensitively against the `## > X` line), optional `header` (full header line — required when the target is a `## >>` subgroup or a `## 段名` section), optional `slice` (explicit slice path, used when a subgroup name is ambiguous across slices, e.g. BMW's `## >> Alphabet` vs Google's `## >> Alphabet Inc.`), `categories`, `exclude_attrs` (default `[]` — nothing excluded), optional `subgroups` (ordered `[{ "header": "## >> X", "attrs": ["!cn"] }, …]`; rules are split into the first matching subgroup of both the slice and the big list, an entry without `attrs` is the fallback, and `!cn` matches `@!cn`/`@-cn`), and optional `mirrors` (`[{ "attrs": ["ads"], "file": "Adblock/Adblock.list", "group": "X-ads" }]`; matching rules are additionally mirrored into that group, deduped against the mirror file only, and a mirror runs even when the primary target had no new entries). The legacy `include_attrs` allowlist is still supported but no entry uses it any more.
  - **Order matters**: when one dlc category `include:` another (e.g. `alphabet` includes `google`), the included one must be mapped **first**, otherwise it claims the shared domains and the other mapping sees 0 new rules.
  - The `## 段名` top-level section in a big list (e.g. `## 🙈 Google` in `PROXY.list`) is a marker, not a container: its block ends at the next `## >` header.
- **Node-rename regex checker** (`Subconverter-base/test_rename_rules.py`, manual-only, not in CI):
  ```bash
  python Subconverter-base/test_rename_rules.py --toml Subconverter-base/AllSub-AdBlock.toml --out ""
  ```
  Requires Python 3.11+ (`tomllib`, falls back to `tomli`/`toml`) and third-party `regex` (auto-pip-installs if missing; use `--require-regex` to error instead of falling back to `re`). Pass `--out ""` to avoid writing gitignored `Subconverter-base/results.json`.

## CI/CD & Operational Gotchas

- **`.github/workflows/rules.yml` (`convert` job)**:
  - Triggers on push to `master` touching `**.list`, the 4 conversion scripts (`.ps1`/`.bat`), `gen-slice-index-md.py`, or `rules.yml` (does not run on PRs). **Editing `supplement-from-dlc.py` or `dlc-mapping.json` alone does NOT trigger it** — touch a `.list` or dispatch manually.
  - Runs the 3-step pipeline on `windows-latest`, then **amends the triggering commit (`git commit --amend --no-edit`) and force-pushes (`--force-with-lease`) to `master`** to squash generated outputs into a single commit.
  - After pushing to `master`, local `master` will diverge once CI finishes; sync with `git pull --rebase` (do not blindly push or re-commit generated outputs). Local regeneration is optional for verification before pushing. `gh run watch <id> --repo LM-Firefly/Rules --exit-status` waits for it.
- **`.github/workflows/rules.yml` (`supplement` job)**:
  - Runs weekly (`17 3 * * 1` UTC) or via `workflow_dispatch` (`task=supplement`); clones dlc into `dlc-src/`, runs the supplement, and opens a PR from branch `automation/dlc-supplement` with `add-paths: *.list` / `**/*.list` **only** — edits to `dlc-mapping.json` or the script are never committed by this job and must be committed by hand. Merging that PR to `master` triggers `convert`.
- **`.github/workflows/push.yml`**:
  - Triggers on every push but only acts on `refs/heads/master`, dispatching `submodule.yml` on sibling repo `LM-Firefly/subconverter` (`simpleweb` branch) via `secrets.REPO_TOKEN`.
- **Known `gen-slice-index-md.py` warnings** (expected, not regressions):
  - `PROXY/Garena.list` — duplicate of `Game/Garena.list`, and `PROXY.list` has no `## > Garena` group; it is appended at the end of `PROXY.md`.
  - `PROXY/Google.list` — the big list's heading is the section `## 🙈 Google` (`PROXY.list:3598`), not a `## >` group, so the slice never overlaps any group and is appended last in `PROXY.md`. Its two mirrors link the converted artifacts instead: `Clash-RuleSet-Classical/PROXY/Google.yaml` and `Clash-RuleSet-MRS/PROXY/Google.domain.mrs`.
- **dlc coverage**: `dlc-mapping.json` maps 348 categories out of the 1,563 in `v2fly/domain-list-community`; a `--dry-run` reporting `新增 0 条` is the normal steady state.
