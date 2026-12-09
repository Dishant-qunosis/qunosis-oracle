# Audit report: OCI Free Tier sniper (2026-12-09)

## 1. Project understanding

| File | Purpose |
|---|---|
| `oracle_sniper.py` | The only program. Reads env vars, authenticates to OCI with an API key (user OCID + tenancy OCID + fingerprint + PEM key, via the official `oci` Python SDK), and calls `ComputeClient.launch_instance` in a loop until Oracle has capacity. Emails the result over SMTP. |
| `.github/workflows/oci-sniper.yml` | Runs the script every 15 min (`schedule`) or by hand (`workflow_dispatch`); disables itself after success. |
| `requirements.txt` | `oci` SDK. |
| `README.md` | Setup guide. |
| `.gitignore` | Keeps keys and `.env` out of git. |

Execution flow (original): load config at import time → find instance with same `DISPLAY_NAME`
→ pick first AD, a public subnet with an internet gateway, newest Ubuntu image → loop for
`RUN_MINUTES` (25): try each size (`2:12`, `1:6`); capacity error → next size, then sleep 60 s;
429 → sleep 180 s; any "limit" text → next size, and if all sizes hit it, email + **disable the
workflow**; anything else → crash. On success: wait for RUNNING, email IP/OCID, output `done=true`
→ workflow step runs `gh workflow disable`.

Defaults: region `ap-mumbai-1`, shape `VM.Standard.A1.Flex`, sizes `2 OCPU/12 GB` then `1/6`,
Ubuntu 24.04 aarch64 image (auto), boot volume 100 GB, first AD only. No local state: OCI
itself (list instances by name) is the source of truth.

## 2. Problems identified

| # | Problem | Root cause | Impact |
|---|---|---|---|
| 1 | Runs didn't line up with the 15-min schedule; many runs showed as *cancelled* | Each run lasted ~26 min (`RUN_MINUTES=25` + setup) under a 15-min cron with a concurrency lock. GitHub keeps only one *pending* run per group and cancels the older pending one, so runs started back-to-back at irregular times and every other trigger was cancelled. Combined with GitHub's normal best-effort delays this looks like "not running every 15 min". | Confusing history; no real missing coverage, but impossible to tell healthy from broken. |
| 2 | Any non-capacity 5xx, timeout or network blip killed the whole run | Only capacity/429/"limit" were handled; everything else re-raised → exit 1. | Red runs, lost attempts. |
| 3 | Possible **duplicate instance** | No idempotency token on `launch_instance`; after a client-side timeout where the launch succeeded server-side, the next attempt would launch again (on a Pay-As-You-Go account the second one could be billed). | Duplicate / paid resources. |
| 4 | Instance created but no email, ever | If an error happened after the launch (e.g. while waiting for RUNNING), the run crashed; the next run found the instance, said "already exists", set `done=true` and disabled the workflow without ever sending the IP/OCID. | You never learn the instance exists. |
| 5 | "Limit" detection too broad, and it **permanently disabled** the workflow | `"limit" in message` matched unrelated errors; all-sizes-limited → `done=true` → workflow disabled. | A misclassified error could stop the schedule for good. |
| 6 | Only the first availability domain was tried | `ads[0]` | In 3-AD regions (Ashburn, Phoenix, Frankfurt, …) two thirds of the capacity pool was never tried. |
| 7 | No authentication / region pre-check | First real call was the instance listing; no check that `OCI_REGION` is subscribed or is the home region. | Unclear errors; risk of launching a billed instance outside the home region. |
| 8 | Weak config validation | Only presence was checked; a key pasted with literal `\n` (common with secrets) or a wrong OCID type failed later with cryptic SDK errors. | Hard to troubleshoot. |
| 9 | No exponential backoff / jitter, fixed 180 s on 429 | Fixed intervals. | Hammering under throttling. |
| 10 | Logs hard to read in Actions | Time-only stamps, no run id/attempt/AD/status/code/decision, no summary, no annotations. | Hard to diagnose. |
| 11 | Untestable | All config read and validated at import time with `sys.exit`. | No way to test without credentials. |
| 12 | Private-repo cost | Runs back-to-back ≈ 1,440 min/day ≈ 43,000 min/month vs 2,000 free (the README's `*/30` advice still ≈ 2,900+). | Minutes run out in a day if the repo is private. |

Checked and **not** a problem: the YAML is valid; `schedule` is at the correct level; the cron
`*/15 * * * *` is correct and quoted; `workflow_dispatch` is fine; `actions/checkout@v7` and
`actions/setup-python@v7` tags exist (verified with `git ls-remote`); `actions: write` is
sufficient for `gh workflow disable`; no job-level `if:` blocks execution; secrets are available
to scheduled runs on the default branch; the SDK's circuit breaker is off by default in the
installed SDK (now explicitly disabled anyway).

Could not check (no git repo / remote locally, no GitHub access): whether the workflow is on the
default branch, whether it is currently disabled (self-disable after success, 60-day inactivity,
or fork), whether the repo is public or private, and the actual run history.

## 3. Changes implemented

- **`oracle_sniper.py`** (same single-file architecture, same env vars, same redaction/email):
  config moved into `load_config()` → `Config` dataclass with full validation; error
  classifier `classify()`; auth + home-region pre-check; all ADs tried; idempotency tokens;
  existence re-check after ambiguous errors; backoff with jitter; transient-tolerant state
  polling; structured logs, GitHub annotations and step summary; explicit result codes;
  `DRY_RUN` mode; informational quota check via the Limits API; client timeouts.
- **`.github/workflows/oci-sniper.yml`**: run-context step (event, run id, schedule, branch);
  `dry_run` input; `timeout-minutes: 25`; passes the new variables; disable step logs the reason.
  Structure, secrets, concurrency group and self-disable kept.
- **`tests/test_oracle_sniper.py`** (new): 40 offline tests with mocked OCI responses.
- **`requirements.txt`**: `oci>=2.130.0,<3` (stops a future major version breaking runs).
- **`README.md`**: new behaviour, result table, new variables, dry run, schedule
  troubleshooting, corrected private-repo minute maths, how to run tests.

## 4. Oracle Cloud improvements

Error → decision (all logged with `status`, `code`, `category`, `decision`, `next_delay`):

| OCI answer | category | decision |
|---|---|---|
| 500 `InternalError` "Out of host capacity", any "…capacity…" | capacity | next AD/size; then steady interval ±20 % jitter |
| 429 `TooManyRequests` | rate_limit | exponential backoff + jitter (60→120→240 s, cap 300) |
| other 5xx, 409 `IncorrectState`, timeouts, connection errors | transient | same backoff; check if the instance exists; reuse idempotency token; give up for this run after 8 in a row |
| 400 `LimitExceeded` / `QuotaExceeded` / "service limit" | limit_exceeded | try the next (smaller) size; if every size refused → stop, exit 2 |
| 401 `NotAuthenticated` | auth | stop before any launch, exit 2 |
| 403/404 `NotAuthorizedOrNotFound` | auth | stop, exit 2 (IAM policy or wrong OCID) |
| 400 `InvalidParameter` etc. | config | stop, exit 2 |

Capacity errors deliberately use a steady interval rather than growing backoff: free capacity
appears at random moments, so backing off further would only lower your odds; exponential
backoff is used where it helps (throttling and outages).

Duplicate prevention: one run at a time (workflow concurrency) + check for an existing instance
at start + OCI `opc-retry-token` reused only after ambiguous failures + existence re-check before
retrying after an ambiguous error + workflow disables itself after `created`/`exists`.

## 5. GitHub Actions improvements

See problem 1. With `RUN_MINUTES=12` (+ ~1 min setup) a run ends before the next 15-min
trigger, so each trigger gets its own run instead of being queued/cancelled. Scheduled runs
are still best-effort (GitHub may start them late or skip some under load). Failures (exit 2)
show red but **never disable the schedule**; only `created`/`exists` disable it. The run summary
page shows the `result` table and an error/warning annotation.

## 6. Testing results

Passed (run locally with Python 3.13, `oci` 2.194.0):
- `py_compile` syntax check.
- `pip install oci pyyaml` from PyPI into a clean venv.
- Workflow YAML parsed (PyYAML); triggers, cron, input, concurrency, timeout, steps verified.
- Script run with an empty environment → lists all 5 missing settings, `result=config_error`, exit 2.
- 40/40 unit tests: config validation (missing values, bad OCIDs/fingerprint/key/SSH key, `\n`
  keys, sizes, region); error classification (capacity, 429, LimitExceeded, QuotaExceeded,
  401, 404, InvalidParameter, 503, 409, timeouts); backoff bounds; redaction; success; capacity
  then success; capacity until window ends; fresh tokens after capacity; existing instance
  blocks launch; terminated instance ignored; timeout-but-created detected without a second
  launch; token reuse after 503; exponential 429 backoff; limit on big size then small fits;
  limit on all sizes; auth failure before launch; non-home region blocked; unsubscribed region;
  all ADs tried; unknown AD rejected; instance terminated right after launch; still
  provisioning; dry run never launches; no public subnet; logs contain no OCIDs/keys/AD prefix;
  `main()` outputs/exit codes; real SDK client construction with a throwaway key.

**Not verified** (no OCI credentials or GitHub access available here):
- Authentication and every call against real OCI, including the exact wording of OCI error
  messages in 2026 (classification relies on documented codes plus the word "capacity").
- The Limits API names `standard-a1-core-count` / `vm-standard-e2-1-micro-count` (only logged,
  never used to block a launch).
- Actual provisioning, email delivery, and the workflow running on GitHub (incl. `gh workflow disable`).
- The README's "A1: 2 OCPU / 12 GB since mid-2026" Always Free figure (left unchanged).

## 7. Required GitHub secrets and variables

Secrets (Settings → Secrets and variables → Actions → *Secrets*):

| Secret | Required |
|---|---|
| `OCI_USER_OCID`, `OCI_TENANCY_OCID`, `OCI_FINGERPRINT`, `OCI_PRIVATE_KEY`, `SSH_PUBLIC_KEY` | yes |
| `SMTP_USER`, `SMTP_PASS` | for email (strongly recommended; IP/OCID are only sent by email) |
| `EMAIL_TO`, `OCI_KEY_PASSPHRASE`, `OCI_COMPARTMENT_OCID`, `OCI_SUBNET_OCID`, `OCI_IMAGE_OCID`, `OCI_AVAILABILITY_DOMAIN` | optional |

Variables (*Variables* tab, all optional): `OCI_REGION` (default `ap-mumbai-1`; **set it to your
home region**), `SHAPE`, `SHAPE_CONFIGS`, `BOOT_VOLUME_GB`, `DISPLAY_NAME`, `OS_NAME`,
`OS_VERSION`, `RUN_MINUTES`, `RETRY_INTERVAL_SECONDS`, `ALLOW_NON_HOME_REGION`.

## 8. Deployment

This folder is not a git repository (it looks like an extracted zip), so:

1. If you already have the GitHub repo: clone it, copy these files over it (keep `.github/`,
   `tests/`), check `git status` shows no keys, commit and push **to the default branch**.
   If not: create a repo (public keeps Actions free), then `git init`, `git add .`, commit,
   `git branch -M main`, `git remote add origin <url>`, `git push -u origin main`.
2. Add the secrets/variables above.
3. Actions tab → enable workflows if asked; open *OCI A1 Sniper* → if it says *disabled*, click
   **Enable workflow**.
4. **Run workflow** with *Dry run* ticked → expect `result=dry_run_ok`. Fix anything it reports.
5. Run it once without dry run, then leave the schedule on. Expect a run roughly every 15 min,
   sometimes later.

## 9. Remaining limitations

- No code can create A1 capacity: success depends entirely on Oracle freeing hardware in your
  home region. It can take days or weeks.
- GitHub scheduled runs are best-effort: delays of 5–30 min and occasional skipped runs are
  normal; schedules stop after 60 days without repo activity.
- Between runs (and during GitHub delays) nobody is polling, so coverage is ~80 %, not 100 %.
  For continuous polling, run the script on an always-on machine with a large `RUN_MINUTES`.
- Private repos: `*/15` cannot fit the 2,000 free minutes.
- If the instance is launched and then reclaimed later, the workflow (already disabled) won't
  notice; re-enable it.
