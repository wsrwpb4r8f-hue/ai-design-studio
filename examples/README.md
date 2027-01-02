# Examples — runnable offline, no API key

Each script is self-contained, uses only modules from this repository and its
existing dependencies (`build123d`, `trimesh`, `numpy`), makes **zero network
calls** and needs **no API key or LLM/VLM provider**.

Run them from the repository root with the same Python environment you used
for `pip install -e .` (for example a virtualenv):

```bash
python examples/01_templates_and_glb.py
python examples/02_projects_workbench.py
python examples/03_prompt_engineering.py
```

| Script | What it demonstrates | Real outputs |
|---|---|---|
| `01_templates_and_glb.py` | Built-in parametric part templates (`ais.templates`) → real build123d model → real STEP bytes → glTF 2.0 binary export (`ais.export`) | `shaft_stepped` bbox/volume, `spacer_standoff.step`, `spacer_standoff.glb` (written to a fresh temp dir, or `--out-dir DIR`) |
| `02_projects_workbench.py` | Project / version workbench (`ais.projects`): immutable snapshots, branch from an old version, structured diff, non-destructive rollback, integrity check | v1/v2 snapshots, branch `exp-light`, params diff, rollback snapshot v3, integrity `ok=True` |
| `03_prompt_engineering.py` | Prompt engineering rules (`ais.prompt_eng`): original-vs-optimized comparison, deterministic contradiction rules, transparent rule-based design-route ranking | optimized prompt + completeness/confidence, 2 contradiction findings, top-3 route ranking |

Notes and honest limits:

- These scripts are **library-level** demonstrations. To try the HTTP API + Web UI,
  start the server and open the built-in OpenAPI docs:

  ```bash
  ais serve --host 127.0.0.1 --port 8000
  # Web UI:   http://127.0.0.1:8000/
  # API docs: http://127.0.0.1:8000/api/docs   (OpenAPI JSON: /api/openapi.json)
  ```

  See [`docs/API.md`](../docs/API.md) for the full route index.
- `03_prompt_engineering.py` is deterministic rule logic — it is **not** FEA,
  simulation, or a price quote, and it makes no LLM calls.
- `02_projects_workbench.py` writes only inside a temporary directory (or the
  directory you pass as the first argument).
- Docker is optional: `docker compose up --build` builds the root `Dockerfile`
  and serves on `127.0.0.1:8000` with live-VLM / multi-engine / render execute
  switches off by default.
