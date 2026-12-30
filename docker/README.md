# docker/ — kernel-level sandbox tier (Dockerfile + reference run command)

`ais/sandbox/linux.py` (subprocess + rlimit + audit hook) is the Phase 1 default
in-process sandbox. Where Docker is available (CI / production), run the exact
same `ais/sandbox/runner.py` inside this image with **kernel-level** isolation:

- **non-root user** (`USER 10001:10001`);
- **`--network=none`** → kernel-level S2 network deny (no netns traffic at all,
  including DNS / localhost / outbound);
- **`--read-only`** root filesystem + only the per-task workdir bind-mounted rw →
  kernel-level S3 "write only the task temp dir";
- **`--cap-drop=ALL --no-new-privileges --pids-limit --memory --cpus --ulimit`**
  → S4 resource caps on top of the runner's own rlimit/audit hook.

> Honest status: this Dockerfile and command are written and structurally
> validated in-tree, but **not built or executed** in the M5-prep sandbox (no
> Docker there). Build/run happens on a Docker-capable host or CI runner.

## Reference command

```bash
# 1) Build the sandbox image (pinned engine: build123d 0.15.* + nanocct 8.0.*)
docker build -f docker/Dockerfile.sandbox -t ais-sandbox:0.15 .

# 2) Prepare a per-task workdir (the ONLY writable path inside the container)
WORK="/tmp/ais-sandbox-task-$$"
mkdir -p "$WORK"
cp tests/parts/scripts/P01.py "$WORK/script.py"
printf '%s' '{"length":100,"width":60,"thickness":8,"hole_d":6,"hole_inset":10,"corner_r":5}' > "$WORK/params.json"

# 3) Run ais/sandbox/runner.py as non-root with --network=none --read-only
docker run --rm \
  --network=none \
  --read-only \
  --user 10001:10001 \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --memory=2048m --cpus=1 --pids-limit=64 \
  --ulimit fsize=67108864 --ulimit nofile=128 \
  --mount type=bind,src="$WORK",dst=/work \
  ais-sandbox:0.15 \
  --workdir /work \
  --script /work/script.py \
  --params /work/params.json \
  --out result.json \
  --formats step,stl

# 4) Inspect results produced inside the workdir
ls -l "$WORK"              # result.json, part.step, part.stl
cat "$WORK/result.json"    # ok=true, error_code=null, model_volume, env_keys [...]
```

Notes:
- The container entrypoint is `python -I -B /app/ais/sandbox/runner.py`; the
  `--workdir` must be the mounted writable directory (TMPDIR/TEMP/HOME are
  redirected to `/work` in the image).
- The runner's environment is cleared by the parent gateway when driven via
  `ais`; when invoked directly as above the container env contains no secrets
  (only the fixed `ENV` list in the Dockerfile — never put API keys in it).
- Everything the runner writes goes to `/work`; `--read-only` blocks writes
  anywhere else in the root filesystem.
