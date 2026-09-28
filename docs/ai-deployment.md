# Shared AI GPU deployment

MAT-243 supplies the **local installation/deployment contract**, not evidence of a
registered runner or a successful GPU deployment. The single OCR instance serves
both test and prod. A short OCR interruption during replacement is intentional.
Backend, Airflow, PostgreSQL, existing model volumes and `mate-qwen-pilot` are not
stopped, deleted or reconfigured by these tools.

## Fixed boundaries

| Item | Contract |
| --- | --- |
| Repository/image | `ghcr.io/mate-pjt/mate-ai@sha256:<64 lowercase hex>` |
| Root command | `/usr/local/sbin/mate-deploy-ai <digest-reference>` |
| GitHub runner label | `mate-ai-deploy` (register only with `mate-pjt/mate-ai`) |
| Unix account | `mate-runner-ai`, locked, `/usr/sbin/nologin`, private group only |
| Runner directory | `/var/lib/mate-actions-ai/runner`, runner-owned `0700` |
| Runner service | `mate-ai-runner.service`, never runs as root |
| Compose source | root-owned `/opt/mate/ops/compose/ai.yaml` |
| Secret configuration | root-owned `/etc/mate/ai/runtime.json`, mode `0600` |
| Deployment state | root-owned `/var/lib/mate-ai/deployment.json`, mode `0600` |
| Container | `mate-ai`; retained rollback container `mate-ai-previous` |
| Host ports | `127.0.0.1:8100`, `10.60.0.2:8100`, never `0.0.0.0:8100` |

The runner can invoke **one** sudo command, not Docker, a shell, arbitrary Python,
Backend deployment, runtime identities, registry credentials, or configuration
files. The executable's isolated absolute Python shebang and one-argument check
are mandatory; sudoers wildcard/regular-expression interpretation is not used.
Child commands receive a new fixed environment, a fixed Docker socket and cwd `/`.
Docker/Compose command output is captured but never printed, including failures.

The root helper is self-contained: it does not import the Backend deployment
engine or depend on the parked Backend runner change. The input snapshot and all
installed ancestors must be root-owned and not group/world-writable. Symlinks and
multiply linked files are rejected. A nonblocking file lock serializes deployment.

## Model and readiness lifecycle

1. Validate root-owned inputs, current/previous digest state and managed container
   labels. An interrupted transaction (`phase != idle`) or manual drift stops the
   operation instead of guessing which container to remove.
2. Pull the exact image while the current server remains up. Verify Linux amd64,
   UID `10001:10001`, matching repository digest, no image-declared volumes,
   expected Python distribution versions and a baked, nonsymlink model tree.
   This metadata check has no GPU, secrets or network.
3. Record `replacing` durably. Remove only an already-stopped, validated
   two-generations-old rollback container, if present. Stop the current AI
   container with a 45-second grace period and retain it by renaming it.
4. Run the candidate's actual `PaddleOcrEngine.load()` under `--network none` and
   GPU device `0`. It checks CUDA selection and synthetic text detection and
   recognition, then synchronizes the GPU. This occurs **after** the old model is
   stopped; the two OCR model instances never intentionally run together.
5. Start the fixed Compose service and wait up to 360 seconds for the exact
   current image's `/internal/health/ready` response `200 {"status":"UP"}`.
   `UP` requires the production worker's actual GPU warmup, not process liveness.
6. On success record current/previous digests. On failure stop/remove only this
   attempt's candidate, rename/start the retained old container with its original
   environment and settings, and verify its readiness. If warmup cleanup or
   rollback fails, retain the recovery marker and exit unsuccessfully. A remaining
   warmup container prevents starting the old model alongside it.

Each digest uses its own Compose project name. A renamed old container therefore
cannot be adopted and replaced by the candidate's `compose up` operation.
Same-digest retries check readiness without a restart, but reject a token,
allowlist, confidence or environment mismatch with the running container instead
of reporting success for unapplied configuration. Do not use this operation
as a token/config rotation mechanism; coordinate and review such changes
separately. Rollback deliberately preserves the old container's configuration.

`/models/official_models` stays inside the read-only image. There is **no** named
volume over `/models`, so an old cache cannot hide new model files. Only
`locks`, `func_ret`, `temp` and `/tmp` receive size-limited writable tmpfs mounts.
PaddleX 3.7's writable locations and pre-existing-model reuse were checked against
its [cache source](https://github.com/PaddlePaddle/PaddleX/blob/v3.7.0/paddlex/utils/cache.py)
and [model resolver](https://github.com/PaddlePaddle/PaddleX/blob/v3.7.0/paddlex/inference/utils/official_models.py).
This is still subject to a real offline GPU smoke on the intended VM before
activation. Missing models, CUDA errors or Qwen memory contention fail readiness;
the tool does not stop Qwen or increase GPU/RAM limits to make a check pass.

No model volume, image, network or unrelated container is pruned. The single
service uses Docker's existing `bridge` network, not per-digest Compose networks;
release project names therefore do not accumulate subnets. Retained Docker
images require separate reviewed maintenance. The one
retained old container is enough for immediate automatic rollback, not an
unlimited deployment history. Docker engine failures or a reboot during
replacement require operator recovery; the helper will not force a retry.

## Runtime configuration and test/prod agreement

Create this file through a private root editor or approved secret provisioning,
not a command that echoes secrets into terminal history. The following is only
the schema: placeholders intentionally fail validation.

```json
{
  "shared_token": "SET_FROM_APPROVED_SECRET",
  "download_allowed_hosts": [
    "mate-test-documents-bucket-REPLACE.s3.ap-northeast-2.amazonaws.com",
    "mate-prod-documents-bucket-REPLACE.s3.ap-northeast-2.amazonaws.com"
  ],
  "minimum_confidence": 0.8,
  "backends": {
    "test": {
      "base_url": "http://10.60.0.2:8100",
      "internal_token": "SAME_APPROVED_SECRET",
      "document_host": "EXACT_TEST_S3_HOST"
    },
    "prod": {
      "base_url": "http://10.60.0.2:8100",
      "internal_token": "SAME_APPROVED_SECRET",
      "document_host": "EXACT_PROD_S3_HOST"
    }
  }
}
```

Only these keys are accepted. Both backend URL snapshots must match the shared
VPN endpoint, both tokens must constant-time-compare equal to the shared token,
and both exact document bucket hosts must be in the two-entry allowlist.
Wildcards, arbitrary hosts, public URLs, broad S3 service hosts, localhost
downloads, HTTP downloads, missing confidence and missing/short tokens fail
closed. The config reader does not evaluate shell or dotenv syntax.

The `backends` entries are **operator-verified snapshots, not live AWS reads**.
Before first activation, compare them privately with current Parameter Store
`/mate/{test,prod}/backend/mate.company-document.ocr.base-url` and
`mate.company-document.ocr.internal-token`, and the current document S3 output
hosts. Report only match/mismatch, never token values or config contents. Repeat
after either backend contract changes. The AI runner receives no AWS identity;
successful JSON validation alone does not prove that deployed Backend settings
are current. Leave automatic CD disabled until that check and GPU smoke pass.

## Installation and first activation (operator gates)

Preparation has not been run on a VM by the local tests. Use a separately reviewed
**root-owned snapshot under `/var/lib`**, including `prepare_ai_runner.py`,
`deploy_ai.py`, `compose/ai.yaml` and `systemd/mate-ai-runner.service`; compare
the copied files against approved source hashes before execution. Do not execute
a mutable runner checkout or a user-writable `/home`/`/tmp` tree as root. Required
system parents, including `/etc/mate`, must already be root-owned and safe.

1. Run `sudo /usr/bin/python3 -I <reviewed-snapshot>/ops/prepare_ai_runner.py`.
   Default mode is read-only. It checks sudo implementation, existing paths,
   account/group boundaries, service unit/drop-ins, and sudoers syntax.
2. After reviewing that result, run the same command with `--apply`. It creates
   only the account, private directories, fixed deploy script/Compose/unit,
   initial state (if absent), and sudo policy **last**. Existing different managed
   files are refused, not overwritten. Existing state is never reset. Partial
   failures leave state for inspection; do not automatically delete/retry it.
3. Independently verify `sudo -l -U mate-runner-ai` permits only the single fixed
   deployment command. The preparer validates its own policy and private groups,
   but cannot certify unrelated global sudo policies or GitHub authorization.
4. Register a dedicated official GitHub runner as this Unix account, label
   `mate-ai-deploy`, repo `mate-pjt/mate-ai`, no PR/untrusted workload. Verify the
   approved runner package checksum and architecture; do not run its `svc.sh` as
   root. Then explicitly reload systemd and enable/start the reviewed unit.
   Preparation does not download/register/start anything and does not create or
   inspect registration tokens.
5. Provision private runtime JSON, verify backend snapshots, root registry pull
   access, Docker Compose support, NVIDIA Container Toolkit, GPU `0`, free disk
   and existing Qwen memory usage. Do not grant the runner the Docker group.
6. Review first deployment digest and allow the short shared OCR interruption.
   Invoke `sudo /usr/local/sbin/mate-deploy-ai <approved-digest>`. The helper itself
   performs offline GPU smoke before serving. Verify local/VPN readiness and
   test/prod authenticated synthetic OCR with approved S3 fixtures separately.
7. Only after those results, enable repository variable `MATE_AI_DEPLOY_ENABLED`
   for the already-reviewed CI path. A functioning workflow without a runner,
   root preparation, private config and successful GPU smoke is not live CD.

The GPU service is automatically restarted by Docker after a normal host reboot.
The WireGuard address must exist for the private port bind; verify VM boot order
before activation. Failed bind causes deployment rollback instead of public
port fallback. Reboot during a recorded replacement needs manual reconciliation.

The VPN hub must explicitly forward TCP 8100 from the approved Mac peer to the
VM peer, including established replies. The bootstrap keeps this exception
alongside SSH, test PostgreSQL and Mailpit, before the peer-ingress DROP rule.
VM-local readiness alone does not verify this forwarding path. No public 8100
security-group ingress is required or permitted by this change.

For an existing VPN hub, the bootstrap edit alone does not update its running
firewall. Review and back up the root-only WireGuard config, update only the
matching PostUp/PostDown port lists and corresponding live rules, and verify
VPN readiness without restarting WireGuard. Preserve the existing SSH exception.
Do not dump the config: it contains the private key. A reviewed root-only backup
is needed for rollback. This persists across reboot; the source handles future
EC2 creation. The instance uses `user_data_replace_on_change=True`, so a later
Pulumi preview may propose replacement. Do not apply that replacement merely to
reconcile this live ACL correction; review it as a separate VPN maintenance step.

## Recovery

Read only non-secret deployment state and inspect targeted container names,
image references, labels and running status. Do not dump `docker inspect` or
environment into shared logs. Preserve `deployment.json`, old image and retained
container. Determine whether `mate-ai-warmup` or the candidate still owns GPU 0
before starting another model. Only an operator should reconcile a non-idle
record after checking real state. There is no automated state-reset, volume-delete
or `docker system prune` escape hatch.

## Local verification

```sh
.venv/bin/pytest -q tests/test_deploy_ai.py tests/test_ai_runner.py tests/test_ai_compose.py
.venv/bin/ruff check ops/deploy_ai.py ops/prepare_ai_runner.py tests/test_deploy_ai.py tests/test_ai_runner.py tests/test_ai_compose.py
.venv/bin/ruff format --check ops/deploy_ai.py ops/prepare_ai_runner.py tests/test_deploy_ai.py tests/test_ai_runner.py tests/test_ai_compose.py
```

Run Compose `config --quiet` with synthetic values, an explicit empty env-file,
and an isolated environment. This checks interpolation without printing secrets
or starting containers. Unit tests fake Docker commands and exercise pull/GPU/
create/readiness/rollback failures, no two-model overlap, drift refusal, stale
cache exclusion, sudo boundaries and partial installation failure. They do not
claim actual GPU, driver, model-image, VPN, AWS or runner-registration validation.

Local evidence (2026-09-28): 88 new focused tests passed; the complete repository
suite passed 321 tests with 2 opt-in Docker integration tests skipped after rebasing
this isolated change onto `origin/main` (excluding parked Backend runner changes). Ruff check,
Ruff format check, synthetic Compose rendering and whitespace checks passed.
The suite emitted 94 existing provider deprecation warnings. No real GPU/model
download, runner registration, VM installation, deployment or AWS write was run.
