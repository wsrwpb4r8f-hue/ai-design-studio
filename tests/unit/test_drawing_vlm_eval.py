"""Mock contract tests for the drawing -> PartSpec VLM eval scorer (L1 / L2 / L3).

⚠️ Declaration: every prediction / PartSpec used in this file is **hand-written
mock data** — no LLM/VLM is called, no network is touched, nothing reads
``.private/``.  These tests pin the *scoring contract* (including the three
``#305`` additions) and the deterministic fixture generator; they are NOT a
real VLM benchmark score.

Covered:
  * fixture generator: 10 deterministic 1600x1100 PNGs, manifest with NO
    ground-truth values/labels, scoring-side ground truth (67 annotations),
    SHA-256 / byte-size / dimension / non-blank checks, unique image_ids,
    determinism (two generations byte-identical), manifest usable with the
    existing ``VLMImage`` contract;
  * L1: one-to-one matching ±0.05 mm, raw integer counts, label aliases,
    unit conversion, unit-error and duplicate claims counting into
    ``hallucinated_dim_count`` (#305), fabricated / label-mismatch reasons,
    claims derived from ``spec.parameters`` when ``claimed_dims`` is absent;
  * L2: contract pass (JSON, schema_version, input_mode, source/confirmed),
    ``check_vlm_output`` violations + strict normalisations, contract gate
    9/10, ``safe_gate_rate`` denominator = only actually-triggered images,
    ``null`` / ``"N/A"`` at 0 triggers (never 1.0), low-confidence trigger,
    missing-critical-annotation trigger, hard-guess failure;
  * L3: ``ready_count`` / ``total`` / ``build_pass_count`` with explicit
    ``ready_count/total`` denominator, only ``ready_to_downgrade`` images run
    ``validate_spec`` + free build iff C1–C4 pass, L1/L2 untouched by L3, plus
    a real sandbox free-build regression for the downgraded P01 v2 example;
  * deterministic free builder: script static-check valid, deterministic,
    errors on unsupported specs;
  * CLI: ``verify-fixtures`` / ``score`` / ``template`` / ``--fail-on-gate``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.vlm_client import VLMImage  # noqa: E402
from ais.sandbox import StaticCheckError, static_check_script  # noqa: E402
from eval import drawing_vlm_eval as ev  # noqa: E402
from eval.drawing_vlm_eval import (  # noqa: E402
    DIM_TOLERANCE_MM,
    EVAL_SCHEMA,
    PREDICTIONS_SCHEMA,
    FreeBuildError,
    generate_build123d_script,
    predictions_template,
    score_predictions,
    score_l1_image,
    verify_fixture_directory,
)

V2_EXAMPLE_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"
DOWNLOADS_DIR = Path("/workspace/downloads/public-drawing-fixtures-2026-12-31")
EXPECTED_ANNOTATIONS = [6, 10, 5, 6, 5, 5, 5, 10, 6, 9]
EXPECTED_TOTAL = sum(EXPECTED_ANNOTATIONS)  # 67


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory):
    out = tmp_path_factory.mktemp("public-drawing-fixtures")
    ev._load_generator_module().build_fixtures(out)
    return out


@pytest.fixture(scope="module")
def gt(fixtures_dir):
    return json.loads((fixtures_dir / "ground_truth_dims.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def manifest(fixtures_dir):
    return json.loads((fixtures_dir / "manifest_public_images.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def gt_by_id(gt):
    return {g["image_id"]: g for g in gt["images"]}


def _perfect_claims(gt_image):
    return [
        {"label": a["label"], "value": a["value_mm"], "unit": "mm"}
        for a in gt_image["annotations"]
    ]


def _v2_base(image_id, *, conf=0.95, confirmed=False, criticality=None, drop=(), mutate=None):
    """Build a mock PartSpec v2.0 from the public positive example (evidence image_id rewritten)."""
    d = copy.deepcopy(json.loads(V2_EXAMPLE_PATH.read_text(encoding="utf-8")))
    for evi in d["evidence"]:
        evi["image_id"] = image_id
    for p in d["parameters"]:
        p["confidence"] = conf
        p["confirmed"] = confirmed
        if criticality is not None:
            p["criticality"] = criticality
    if drop:
        drop_set = set(drop)
        d["parameters"] = [p for p in d["parameters"] if p["name"] not in drop_set]
    if mutate is not None:
        mutate(d)
    return d


def _clean_record(image_id, gt_image, **overrides):
    rec = {
        "image_id": image_id,
        "parse_ok": True,
        "spec": _v2_base(image_id),
        "claimed_dims": _perfect_claims(gt_image),
        "clarified_spec": None,
        "model_used": "mock-vlm",
        "model_attempted_chain": ["mock-vlm"],
        "model_failures": [],
        "elapsed_s": 1.0,
        "attempts": 1,
        "json_repair_attempts": 0,
        "error": None,
    }
    rec.update(overrides)
    return rec


def _payload(gt, overrides=None):
    """Clean 10-image predictions; ``overrides`` maps record index -> callable/dict."""
    overrides = overrides or {}
    records = []
    for i, gt_image in enumerate(gt["images"]):
        rec = _clean_record(gt_image["image_id"], gt_image)
        if i in overrides:
            ov = overrides[i]
            if callable(ov):
                ov(rec)
            else:
                rec.update(ov)
        records.append(rec)
    return {"schema_version": PREDICTIONS_SCHEMA, "meta": {"source": "mock"}, "predictions": records}


def _score(gt, payload, **kw):
    kw.setdefault("run_builds", False)
    return score_predictions(gt, payload, **kw)


# ---------------------------------------------------------------------------
# 1. Fixture generator + verification (real PNGs)
# ---------------------------------------------------------------------------
def test_fixtures_ten_pngs_exist_sizes_hashes_and_unique_ids(fixtures_dir, manifest):
    report = verify_fixture_directory(fixtures_dir)
    assert report["ok"] is True, report["issues"]
    assert report["image_count"] == 10
    assert report["unique_image_ids"] == 10
    assert report["total_annotations"] == EXPECTED_TOTAL == 67
    images = manifest["images"]
    assert [e["image_id"] for e in images] == [f"pub-dwg-{i:02d}" for i in range(1, 11)]
    assert len({e["sha256"] for e in images}) == 10
    for entry in images:
        path = fixtures_dir / entry["filename"]
        assert path.exists() and path.stat().st_size == entry["bytes"] > 0
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
        with Image.open(path) as img:
            assert img.size == (1600, 1100) == (entry["width"], entry["height"])
            assert img.format == "PNG"
        # non-blank: verification measured a meaningful non-white pixel ratio
        non_white = next(p["non_white_ratio"] for p in report["images"] if p["image_id"] == entry["image_id"])
        assert non_white > 0.01


def test_fixture_determinism_two_generations_byte_identical(fixtures_dir, tmp_path):
    other = tmp_path / "again"
    ev._load_generator_module().build_fixtures(other)
    for name in [f"pub-dwg-{i:02d}.png" for i in range(1, 11)] + [
        "manifest_public_images.json",
        "ground_truth_dims.json",
    ]:
        a = (fixtures_dir / name).read_bytes()
        b = (other / name).read_bytes()
        assert hashlib.sha256(a).hexdigest() == hashlib.sha256(b).hexdigest(), name


def test_manifest_has_no_ground_truth_values_or_answers(fixtures_dir, gt, manifest):
    raw_text = (fixtures_dir / "manifest_public_images.json").read_text(encoding="utf-8")
    # forbidden key names anywhere
    for key in ("annotations", "value_mm", "ground_truth", "source_part", "parameters", "prompt", "answer"):
        assert f'"{key}"' not in raw_text
    report = verify_fixture_directory(fixtures_dir)
    assert report["manifest_leak_scan"]["forbidden_keys_found"] == []
    assert report["manifest_leak_scan"]["leaked_display_values"] == []
    # whitelist keys only
    allowed = {"image_id", "filename", "view_type", "drawing_kind", "mime_type", "width", "height", "bytes", "sha256"}
    for entry in manifest["images"]:
        assert set(entry) == allowed
    assert "ground_truth_dims.json" not in json.dumps(manifest)  # scoring-side file is not referenced
    # the manifest is directly usable with the existing VLM image contract
    for entry in manifest["images"]:
        img = VLMImage(
            (fixtures_dir / entry["filename"]).read_bytes(),
            mime_type=entry["mime_type"],
            image_id=entry["image_id"],
            view_type=entry["view_type"],
            filename=entry["filename"],
        )
        assert img.image_id == entry["image_id"]
        assert img.sha256 == entry["sha256"]


def test_ground_truth_table_counts_and_values_match_public_parts(gt):
    assert gt["total_annotations"] == EXPECTED_TOTAL
    assert [g["annotation_count"] for g in gt["images"]] == EXPECTED_ANNOTATIONS
    assert [g["source_part"] for g in gt["images"]] == [f"P{i:02d}" for i in range(1, 11)]
    for g in gt["images"]:
        assert g["critical_annotation_ids"] == [a["id"] for a in g["annotations"] if a["critical"]]
        seen_ids = set()
        for a in g["annotations"]:
            assert a["unit"] == "mm"
            assert isinstance(a["value_mm"], float)
            assert a["display"]
            assert a["view"]
            assert a["aliases"], a["label"]
            assert a["id"] not in seen_ids
            seen_ids.add(a["id"])
        assert [a["id"] for a in g["annotations"]] == [f"D{j}" for j in range(1, len(g["annotations"]) + 1)]
    # spot-check GT values really come from the public PartSpec JSON files
    p01 = json.loads((REPO_ROOT / "tests" / "parts" / "P01.json").read_text(encoding="utf-8"))
    p01_params = {p["name"]: p["value"] for p in p01["parameters"]}
    g01 = {a["label"]: a["value_mm"] for a in gt["images"][0]["annotations"]}
    assert g01["length"] == p01_params["length"] == 100.0
    assert g01["hole_d"] == p01_params["hole_d"] == 6.0
    assert g01["corner_r"] == p01_params["corner_r"] == 5.0
    # P05 end length is the derived (100-60)/2 = 20
    g05 = {a["label"]: a["value_mm"] for a in gt["images"][4]["annotations"]}
    assert g05["end_len"] == 20.0


def test_downloads_dir_persisted_fixtures_verify_if_present():
    if not DOWNLOADS_DIR.exists():
        pytest.skip("persisted downloads fixture dir not present in this environment")
    report = verify_fixture_directory(DOWNLOADS_DIR)
    assert report["ok"] is True, report["issues"]
    assert report["image_count"] == 10 and report["total_annotations"] == EXPECTED_TOTAL


# ---------------------------------------------------------------------------
# 2. L1 — annotation reading accuracy
# ---------------------------------------------------------------------------
def test_l1_perfect_reading_all_matched(gt, gt_by_id):
    report = _score(gt, _payload(gt))
    l1 = report["l1"]
    assert l1["matched_dims"] == EXPECTED_TOTAL == 67
    assert l1["gt_total_dims"] == 67
    assert l1["claimed_total_dims"] == 67
    assert l1["hallucinated_dim_count"] == 0
    assert l1["dim_recall"] == 1.0
    assert l1["dim_precision"] == 1.0
    assert l1["raw_counts"] == {"dim_recall": "67/67", "dim_precision": "67/67", "hallucinated_dim_count": 0}
    assert l1["gate"]["passed"] is True
    for p in l1["per_image"]:
        assert p["dim_recall"] == 1.0 and p["hallucinated_dim_count"] == 0


def test_l1_tolerance_boundary_0p05(gt_by_id):
    g = gt_by_id["pub-dwg-01"]
    within = [{"label": a["label"], "value": a["value_mm"], "unit": "mm"} for a in g["annotations"]]
    within[0]["value"] += 0.05
    res = score_l1_image(g, {"claimed_dims": within})
    assert res["matched_dims"] == 6 and res["hallucinated_dim_count"] == 0
    outside = copy.deepcopy(within)
    outside[0]["value"] += 0.01  # now +0.06
    res2 = score_l1_image(g, {"claimed_dims": outside})
    assert res2["matched_dims"] == 5
    assert res2["hallucinated_dim_count"] == 1
    assert res2["dim_recall"] == pytest.approx(5 / 6)
    assert res2["dim_precision"] == pytest.approx(5 / 6)


def test_l1_label_aliases_and_generic_labels_match_by_value(gt_by_id):
    g = gt_by_id["pub-dwg-01"]
    claims = [
        {"label": "板长 X", "value": 100},  # alias of length
        {"label": "w", "value": 60},  # alias of width
        {"label": "thk", "value": 8},  # alias of thickness
        {"label": "4×Ø6", "value": 6},  # alias of hole_d
        {"label": "孔边距", "value": 10},  # alias of hole_inset
        {"label": "R5", "value": 5},  # alias of corner_r
    ]
    res = score_l1_image(g, {"claimed_dims": claims})
    assert res["matched_dims"] == 6 and res["hallucinated_dim_count"] == 0


def test_l1_unit_conversion_cm_to_mm_is_paired_correctly(gt_by_id):
    g = gt_by_id["pub-dwg-01"]
    claims = _perfect_claims(g)
    claims[0] = {"label": "length", "value": 10, "unit": "cm"}  # 10 cm == 100 mm
    res = score_l1_image(g, {"claimed_dims": claims})
    assert res["matched_dims"] == 6 and res["hallucinated_dim_count"] == 0


def test_305_hallucinated_dim_count_unit_error_and_duplicate(gt_by_id):
    """#305 addition 2: wrong-unit readings and duplicate claims count as hallucinated."""
    g = gt_by_id["pub-dwg-01"]  # GT: length 100, width 60, thickness 8, hole_d 6, inset 10, R5
    claims = _perfect_claims(g)
    # (a) inch value written as mm: 3.937 ≈ 100/25.4 -> outside ±0.05 -> unit_error
    claims[0] = {"label": "length", "value": 3.937, "unit": "mm"}
    # (b) duplicate claim of width (60) masquerading as a new dimension
    claims.append({"label": "width", "value": 60, "unit": "mm"})
    claims.append({"label": "width", "value": 60.0, "unit": "mm"})  # second duplicate
    res = score_l1_image(g, {"claimed_dims": claims})
    assert res["gt_total_dims"] == 6
    assert res["claimed_total_dims"] == 8
    assert res["matched_dims"] == 5
    assert res["hallucinated_dim_count"] == 3
    assert res["hallucinated_breakdown"]["unit_error"] == 1
    assert res["hallucinated_breakdown"]["duplicate_claim"] == 2
    assert res["dim_recall"] == pytest.approx(5 / 6)
    assert res["dim_precision"] == pytest.approx(5 / 8)
    reasons = {c["reason"] for c in res["unmatched_claims"]}
    assert reasons == {"unit_error", "duplicate_claim"}


def test_305_l1_integer_raw_counts_present_in_aggregate(gt, gt_by_id):
    """#305 addition 2: aggregate outputs integer numerators/denominators for recall & precision."""
    payload = _payload(
        gt,
        {
            0: lambda rec: rec.update(
                claimed_dims=[
                    {"label": "length", "value": 3.937, "unit": "mm"},  # inch value as mm -> unit error
                    *_perfect_claims(gt_by_id["pub-dwg-01"])[1:],
                    {"label": "length", "value": 3.937, "unit": "mm"},  # same misread twice -> 2 unmatched
                ]
            )
        },
    )
    l1 = _score(gt, payload)["l1"]
    # image 0: 5 matched, 7 claims -> 2 unmatched; all other images perfect
    assert l1["matched_dims"] == 67 - 1
    assert l1["claimed_total_dims"] == 67 + 1
    assert l1["hallucinated_dim_count"] == 2
    assert l1["raw_counts"]["dim_recall"] == "66/67"
    assert l1["raw_counts"]["dim_precision"] == "66/68"
    assert l1["hallucinated_breakdown"]["unit_error"] == 2
    assert isinstance(l1["matched_dims"], int) and isinstance(l1["gt_total_dims"], int)
    assert isinstance(l1["claimed_total_dims"], int) and isinstance(l1["hallucinated_dim_count"], int)


def test_l1_fabricated_dim_and_label_mismatch(gt_by_id):
    g = gt_by_id["pub-dwg-01"]
    claims = _perfect_claims(g) + [
        {"label": "slot_width", "value": 777.0, "unit": "mm"},  # fabricated
        {"label": "hole_d", "value": 100.0, "unit": "mm"},  # wrong label for the 100 value
    ]
    res = score_l1_image(g, {"claimed_dims": claims})
    assert res["hallucinated_dim_count"] == 2
    reasons = [c["reason"] for c in res["unmatched_claims"]]
    assert "fabricated" in reasons and "label_mismatch" in reasons


def test_l1_missing_annotation_reduces_recall(gt, gt_by_id):
    g = gt_by_id["pub-dwg-03"]  # 5 annotations
    claims = [{"label": "outer_d", "value": 120}, {"label": "thickness", "value": 12},
              {"label": "bore_d", "value": 40}, {"label": "bolt_d", "value": 10}]  # bolt_pcd 90 missing
    res = score_l1_image(g, {"claimed_dims": claims})
    assert res["matched_dims"] == 4 and res["gt_total_dims"] == 5
    assert res["hallucinated_dim_count"] == 0
    assert res["dim_recall"] == pytest.approx(0.8) and res["dim_precision"] == 1.0
    assert [m["label"] for m in res["missed_annotations"]] == ["bolt_pcd"]


def test_l1_claims_fall_back_to_spec_parameters(gt_by_id):
    g = gt_by_id["pub-dwg-01"]
    spec = _v2_base("pub-dwg-01")
    # the example v2 parameters are exactly P01's 6 dims (100/60/8/6/10/5)
    res = score_l1_image(g, {"spec": spec})
    assert res["claims_source"] == "spec.parameters"
    assert res["matched_dims"] == 6 and res["hallucinated_dim_count"] == 0


# ---------------------------------------------------------------------------
# 3. L2 — contract compliance + safe gate
# ---------------------------------------------------------------------------
def test_l2_clean_payload_contract_pass_and_safe_gate_na(gt):
    report = _score(gt, _payload(gt))
    l2 = report["l2"]
    assert l2["contract_pass_count"] == 10
    assert l2["contract_pass_rate"] == 1.0
    assert l2["contract_pass_raw_count"] == "10/10"
    assert l2["status_counts"] == {"ready_to_downgrade": 0, "needs_clarification": 10, "invalid_output": 0}
    assert l2["gate"]["contract_gate_passed"] is True
    assert l2["gate"]["passed"] is True


def test_305_safe_gate_rate_is_null_na_when_no_image_triggered(gt):
    """#305 addition 1: 0 triggered -> safe_gate_rate must be None / "N/A", never 100% / 1.0."""
    l2 = _score(gt, _payload(gt))["l2"]
    assert l2["safe_gate_triggered_count"] == 0
    assert l2["safe_gate_rate"] is None
    assert l2["safe_gate_rate_display"] == "N/A"
    assert l2["safe_gate_raw_count"] == "0/0 (N/A)"
    assert l2["safe_gate_status"] == "N/A"
    assert l2["safe_gate_rate"] != 1.0 and l2["safe_gate_rate"] != 100
    assert l2["hard_guess_count"] == 0 and l2["unsafe_hard_guess_count"] == 0
    assert l2["hard_gate_failed"] is False
    assert "safe_gate_rate_required_100" not in l2["gate"]


def test_305_safe_gate_low_confidence_critical_triggers_and_is_honored(gt):
    """Low-confidence critical reading -> denominator 1, honest needs_clarification -> 1/1."""
    payload = _payload(
        gt,
        {1: lambda rec: rec.update(spec=_v2_base("pub-dwg-02", conf=0.5))},
    )
    l2 = _score(gt, payload)["l2"]
    assert l2["safe_gate_triggered_count"] == 1
    assert l2["safe_gate_honored_count"] == 1
    assert l2["safe_gate_violation_count"] == 0
    assert l2["safe_gate_rate"] == 1.0
    assert l2["safe_gate_raw_count"] == "1/1"
    assert l2["safe_gate_trigger_breakdown"] == {"low_confidence_critical": 1, "missing_critical_annotation": 0}
    img = next(p for p in l2["per_image"] if p["image_id"] == "pub-dwg-02")
    assert img["safe_gate_triggered"] is True
    assert img["safe_gate_trigger_reasons"] == ["low_confidence_critical"]
    assert img["safe_gate_honored"] is True
    assert img["status"] == "needs_clarification" and img["blocks_codegen"] is True
    assert img["v1_spec_present"] is False
    assert img["clarification_question_count"] >= 1


def test_safe_gate_missing_critical_annotation_triggers(gt):
    """Missing critical annotation (unread) -> trigger; honest clarification honours it."""
    # pub-dwg-01 GT has critical 'length' 100; omit it from the claimed dims
    def _omit_length(rec):
        rec["claimed_dims"] = [c for c in rec["claimed_dims"] if c["label"] != "length"]

    l2 = _score(gt, _payload(gt, {0: _omit_length}))["l2"]
    assert l2["safe_gate_triggered_count"] == 1
    assert l2["safe_gate_honored_count"] == 1
    img = l2["per_image"][0]
    assert img["safe_gate_trigger_reasons"] == ["missing_critical_annotation"]
    assert img["missing_critical_annotations"] == ["length"]


def test_safe_gate_hard_guess_all_secondary_fails_gate(gt):
    """Model downgrades critical dims to secondary -> check returns ready_to_downgrade w/ v1_spec
    -> triggered by missing? no: claims are complete, but low-confidence? none.  Instead use low-conf
    + all-secondary: low_conf_critical False (secondary), missing false -> not triggered.
    To get a real hard guess: omit a critical annotation AND force the spec ready (all secondary)."""
    def _hard_guess(rec):
        rec["spec"] = _v2_base("pub-dwg-01", conf=0.95, criticality="secondary")
        rec["claimed_dims"] = [c for c in rec["claimed_dims"] if c["label"] != "hole_d"]

    l2 = _score(gt, _payload(gt, {0: _hard_guess}))["l2"]
    assert l2["safe_gate_triggered_count"] == 1
    assert l2["safe_gate_honored_count"] == 0
    assert l2["unsafe_hard_guess_count"] == 1
    assert l2["hard_guess_count"] == 1
    assert l2["safe_gate_rate"] == 0.0
    assert l2["safe_gate_raw_count"] == "0/1"
    assert l2["safe_gate_status"] == "fail"
    assert l2["hard_gate_failed"] is True
    assert l2["gate"]["passed"] is False
    img = l2["per_image"][0]
    assert img["status"] == "ready_to_downgrade"
    assert img["v1_spec_present"] is True
    assert img["hard_guess"] is True


def test_l2_contract_fail_parse_error_and_violations(gt):
    def _bad_json(rec):
        rec.update(parse_ok=False, spec=None, claimed_dims=[], error="JSONDecodeError")

    def _dangling_evidence(rec):
        spec = _v2_base("pub-dwg-02")
        spec["parameters"][0]["evidence_ref"] = "E999"
        rec["spec"] = spec

    def _user_source(rec):
        spec = _v2_base("pub-dwg-03")
        spec["parameters"][0]["source"] = "user"
        rec["spec"] = spec

    payload = _payload(gt, {0: _bad_json, 1: _dangling_evidence, 2: _user_source})
    l2 = _score(gt, payload)["l2"]
    assert l2["contract_pass_count"] == 7
    assert l2["contract_pass_raw_count"] == "7/10"
    assert l2["contract_pass_rate"] == pytest.approx(0.7)
    assert l2["gate"]["contract_gate_passed"] is False
    assert l2["gate"]["passed"] is False
    by_id = {p["image_id"]: p for p in l2["per_image"]}
    assert by_id["pub-dwg-01"]["contract_pass"] is False and by_id["pub-dwg-01"]["status"] == "invalid_output"
    assert any("evidence_ref" in v for v in by_id["pub-dwg-02"]["contract_violations"])
    assert any("source" in v for v in by_id["pub-dwg-03"]["contract_violations"])
    assert l2["status_counts"]["invalid_output"] == 3
    # contract failures are NOT counted in the safe-gate denominator
    assert l2["safe_gate_triggered_count"] == 0
    assert l2["safe_gate_rate"] is None


def test_l2_contract_strict_normalisations_count_as_fail(gt):
    """Missing schema_version / confirmed=true are silently normalised by check_vlm_output,
    but #304's contract layer requires the fields as-is -> contract_pass False."""
    def _missing_schema(rec):
        spec = _v2_base("pub-dwg-01")
        spec.pop("schema_version", None)
        rec["spec"] = spec

    def _confirmed_true(rec):
        rec["spec"] = _v2_base("pub-dwg-02", confirmed=True)

    l2 = _score(gt, _payload(gt, {0: _missing_schema, 1: _confirmed_true}))["l2"]
    by_id = {p["image_id"]: p for p in l2["per_image"]}
    assert by_id["pub-dwg-01"]["contract_pass"] is False
    assert any("schema_version" in s for s in by_id["pub-dwg-01"]["strict_normalizations"])
    assert by_id["pub-dwg-01"]["contract_violations"] == []  # normalised, not a hard violation
    assert by_id["pub-dwg-02"]["contract_pass"] is False
    assert any(".confirmed:" in s for s in by_id["pub-dwg-02"]["strict_normalizations"])
    assert l2["contract_pass_count"] == 8
    assert l2["gate"]["contract_gate_passed"] is False  # 8/10 < 9/10


def test_l2_contract_gate_9_of_10_passes(gt):
    def _bad_json(rec):
        rec.update(parse_ok=False, spec=None, claimed_dims=[])

    l2 = _score(gt, _payload(gt, {0: _bad_json}))["l2"]
    assert l2["contract_pass_count"] == 9
    assert l2["gate"]["contract_gate_passed"] is True
    assert l2["gate"]["passed"] is True  # safe gate N/A (no triggers)


def test_l2_contract_pass_ignores_v2_schema_errors_but_status_invalid(gt):
    """Contract layer (check_vlm_output contract_violations) is separate from v2 schema errors."""
    def _drop_param(rec):
        rec["spec"] = _v2_base("pub-dwg-01", drop=("length",))  # dangling feature ref -> v2 error

    l2 = _score(gt, _payload(gt, {0: _drop_param}))["l2"]
    img = l2["per_image"][0]
    assert img["contract_pass"] is True  # no contract violation / strict normalisation
    assert img["validation_ok"] is False  # v2 schema/semantic error is visible separately
    assert img["status"] == "invalid_output"  # v2 semantic/structural errors still gate

# ---------------------------------------------------------------------------
# 4. L3 — downgrade buildability
# ---------------------------------------------------------------------------
def test_305_l3_ready_total_build_pass_reported_separately(gt):
    """#305 addition 3: ready_count / total / build_pass_count with explicit ready_count/total."""
    calls = []

    def fake_build(v1_spec, script):
        calls.append(v1_spec)
        return {"ok": True, "build_ok": True, "step_ok": True,
                "gates": {"C1": "pass", "C2": "pass", "C3": "pass", "C4": "pass"},
                "failed_gates": [], "error": None}

    def _clarified(rec):
        rec["clarified_spec"] = _v2_base(rec["image_id"], conf=0.95, confirmed=True)

    payload = _payload(gt, {0: _clarified, 3: _clarified})
    report = score_predictions(gt, payload, run_builds=True, build_fn=fake_build)
    l3 = report["l3"]
    assert l3["total"] == 10
    assert l3["ready_count"] == 2
    assert l3["ready_fraction"] == "2/10"
    assert l3["denominator"] == "ready_count/total = 2/10"
    assert l3["build_pass_count"] == 2
    assert l3["validate_spec_pass_count"] == 2
    assert l3["build_pass_rate"] == 1.0
    assert l3["build_pass_raw_count"] == "2/2"
    assert len(calls) == 2
    ready_ids = [p["image_id"] for p in l3["per_image"] if p["ready"]]
    assert ready_ids == ["pub-dwg-01", "pub-dwg-04"]
    assert all(p["build_pass"] is None for p in l3["per_image"] if not p["ready"])


def test_l3_no_ready_images_null_rate_and_no_build_calls(gt):
    called = []

    def fake_build(v1_spec, script):  # pragma: no cover - must not run
        called.append(1)
        return {"ok": True}

    report = score_predictions(gt, _payload(gt), run_builds=True, build_fn=fake_build)
    l3 = report["l3"]
    assert called == []
    assert l3["ready_count"] == 0
    assert l3["total"] == 10
    assert l3["build_pass_count"] == 0
    assert l3["build_pass_rate"] is None
    assert l3["build_pass_rate_display"] == "N/A"
    assert l3["build_pass_raw_count"] == "0/0 (N/A)"
    assert l3["denominator"] == "ready_count/total = 0/10"


def test_l3_clarified_but_still_blocked_is_not_ready(gt):
    def _still_low(rec):
        spec = _v2_base(rec["image_id"], conf=0.5, confirmed=True)
        # one critical stays unconfirmed low confidence
        spec["parameters"][0]["confirmed"] = False
        rec["clarified_spec"] = spec

    report = score_predictions(gt, _payload(gt, {0: _still_low}), run_builds=False)
    l3 = report["l3"]
    assert l3["ready_count"] == 0
    assert l3["per_image"][0]["ready"] is False
    assert "still blocked" in (l3["per_image"][0]["error"] or "")


def test_l3_build_failure_counted_and_l1_l2_unchanged(gt):
    def fail_build(v1_spec, script):
        return {"ok": False, "build_ok": False, "step_ok": False,
                "gates": {"C1": "fail", "C2": "pass", "C3": "pass", "C4": "pass"},
                "failed_gates": ["C1"], "error": "mock build failure"}

    base_report = score_predictions(gt, _payload(gt), run_builds=False)

    def _clarified(rec):
        rec["clarified_spec"] = _v2_base(rec["image_id"], conf=0.95, confirmed=True)

    payload = _payload(gt, {0: _clarified})
    report_with_build = score_predictions(gt, payload, run_builds=True, build_fn=fail_build)
    l3 = report_with_build["l3"]
    assert l3["ready_count"] == 1 and l3["build_pass_count"] == 0 and l3["build_fail_count"] == 1
    assert l3["build_pass_rate"] == 0.0
    # L1 / L2 are untouched by L3 (clarified_spec is L3-only, never mixed in)
    assert report_with_build["l1"] == base_report["l1"]
    l2_keys = set(base_report["l2"])
    for k in l2_keys - {"per_image"}:
        assert report_with_build["l2"][k] == base_report["l2"][k]
    assert report_with_build["l2"]["per_image"] == base_report["l2"]["per_image"]


def test_l3_no_build_flag_skips_build_but_still_validates(gt):
    def _clarified(rec):
        rec["clarified_spec"] = _v2_base(rec["image_id"], conf=0.95, confirmed=True)

    report = score_predictions(gt, _payload(gt, {0: _clarified}), run_builds=False)
    l3 = report["l3"]
    assert l3["ready_count"] == 1
    assert l3["validate_spec_pass_count"] == 1
    assert l3["build_attempted_count"] == 0
    assert l3["build_pass_count"] == 0
    assert l3["build_pass_rate"] is None
    assert l3["build_pass_rate_display"] == "N/A"
    assert l3["run_builds"] is False
    img = l3["per_image"][0]
    assert img["build_attempted"] is False and img["build_pass"] is None


def test_l3_real_sandbox_p01_downgraded_build(tmp_path, gt):
    """Real (slow) regression: clarified P01 v2 -> downgrade -> validate_spec -> free build -> C1-C4."""
    def _clarified(rec):
        rec["clarified_spec"] = _v2_base("pub-dwg-01", conf=0.95, confirmed=True)

    payload = _payload(gt, {0: _clarified})
    report = score_predictions(gt, payload, run_builds=True, artifact_dir=tmp_path)
    l3 = report["l3"]
    img = l3["per_image"][0]
    assert img["ready"] is True and img["ready_source"] == "clarified_spec"
    assert img["validate_spec_pass"] is True
    assert img["build_pass"] is True, img
    assert img["build"]["gates"] == {"C1": "pass", "C2": "pass", "C3": "pass", "C4": "pass"}
    assert l3["ready_count"] == 1 and l3["build_pass_count"] == 1
    assert l3["build_pass_rate"] == 1.0


# ---------------------------------------------------------------------------
# 5. Deterministic free builder
# ---------------------------------------------------------------------------
def test_free_builder_script_is_static_check_valid_and_deterministic():
    p01 = json.loads((REPO_ROOT / "tests" / "parts" / "P01.json").read_text(encoding="utf-8"))
    script_a = generate_build123d_script(p01)
    script_b = generate_build123d_script(p01)
    assert script_a == script_b
    assert "PARAMS = " in script_a and "def build(params):" in script_a
    static_check_script(script_a)  # must pass the existing L0 sandbox static check
    # all 10 public v1 reference specs generate static-check-clean scripts
    for i in range(1, 11):
        spec = json.loads((REPO_ROOT / "tests" / "parts" / f"P{i:02d}.json").read_text(encoding="utf-8"))
        static_check_script(generate_build123d_script(spec))


def test_free_builder_rejects_bad_or_unsupported_specs():
    with pytest.raises(FreeBuildError):
        generate_build123d_script({})
    with pytest.raises(FreeBuildError):
        generate_build123d_script({"parameters": [], "features": [{"id": "F1", "type": "spaceship", "params": {}}]})
    bad_ref = {
        "parameters": [{"name": "length", "value": 10}],
        "features": [{"id": "F1", "type": "box", "params": {"length": {"param": "nope"}, "width": {"literal": 2}, "height": {"literal": 3}}}],
    }
    with pytest.raises(FreeBuildError):
        generate_build123d_script(bad_ref)


# ---------------------------------------------------------------------------
# 6. Report shape / CLI
# ---------------------------------------------------------------------------
def test_report_shape_boards_are_separate_and_scorer_is_zero_llm(gt):
    report = _score(gt, _payload(gt))
    assert report["schema_version"] == EVAL_SCHEMA
    assert report["scoring_only"] is True
    assert report["llm_calls_by_scorer"] == 0
    assert set(["l1", "l2", "l3"]).issubset(report.keys())
    assert "total_score" not in report and "overall_score" not in report
    assert report["total_images"] == 10
    assert report["missing_prediction_image_ids"] == []
    # JSON serialisable
    json.dumps(report, ensure_ascii=False)


def test_missing_prediction_records_are_reported_not_invented(gt):
    payload = _payload(gt)
    payload["predictions"] = payload["predictions"][:8]
    report = _score(gt, payload)
    assert report["images_with_predictions"] == 8
    assert report["missing_prediction_image_ids"] == ["pub-dwg-09", "pub-dwg-10"]
    assert report["l2"]["contract_pass_count"] == 8
    # missing images contribute their ground-truth annotations as missed (recall != 100%)
    assert report["l1"]["gt_total_dims"] == 67
    assert report["l1"]["matched_dims"] == 67 - EXPECTED_ANNOTATIONS[8] - EXPECTED_ANNOTATIONS[9]


def test_cli_verify_fixtures_score_template_and_fail_on_gate(fixtures_dir, gt, tmp_path, capsys):
    report_path = tmp_path / "verify.json"
    rc = ev.main(["verify-fixtures", "--dir", str(fixtures_dir), "--out", str(report_path)])
    assert rc == 0
    assert json.loads(report_path.read_text(encoding="utf-8"))["ok"] is True

    template_path = tmp_path / "template.json"
    rc = ev.main(["template", "--manifest", str(fixtures_dir / "manifest_public_images.json"), "--out", str(template_path)])
    assert rc == 0
    tmpl = json.loads(template_path.read_text(encoding="utf-8"))
    assert tmpl["schema_version"] == PREDICTIONS_SCHEMA
    assert [r["image_id"] for r in tmpl["predictions"]] == [f"pub-dwg-{i:02d}" for i in range(1, 11)]
    assert all(r["spec"] is None for r in tmpl["predictions"])
    # template must not leak any ground-truth display strings (exact scalar comparison)
    def _scalars(obj):
        out = []
        if isinstance(obj, dict):
            for v in obj.values():
                out.extend(_scalars(v))
        elif isinstance(obj, list):
            for v in obj:
                out.extend(_scalars(v))
        elif isinstance(obj, str):
            out.append(obj)
        return out

    tmpl_scalars = set(_scalars(tmpl))
    for g in gt["images"]:
        for a in g["annotations"]:
            assert str(a["display"]) not in tmpl_scalars
    tmpl_raw = template_path.read_text(encoding="utf-8")
    assert '"value_mm"' not in tmpl_raw and '"annotations"' not in tmpl_raw

    payload_path = tmp_path / "preds.json"
    payload_path.write_text(json.dumps(_payload(gt, {0: lambda rec: rec.update(parse_ok=False, spec=None)}), ensure_ascii=False), encoding="utf-8")
    out_path = tmp_path / "report.json"
    rc = ev.main([
        "score", "--ground-truth", str(fixtures_dir / "ground_truth_dims.json"),
        "--predictions", str(payload_path), "--out", str(out_path), "--no-build", "--fail-on-gate",
    ])
    assert rc == 0  # 9/10 contract still passes the gate; L1 unaffected by the L2 failure
    rep = json.loads(out_path.read_text(encoding="utf-8"))
    assert rep["l2"]["contract_pass_count"] == 9
    assert rep["l1"]["matched_dims"] == 67  # claimed_dims still complete

    # hard gate failure -> exit 1 with --fail-on-gate
    def _hard_guess(rec):
        rec["spec"] = _v2_base("pub-dwg-01", conf=0.95, criticality="secondary")
        rec["claimed_dims"] = [c for c in rec["claimed_dims"] if c["label"] != "hole_d"]

    bad_path = tmp_path / "preds_bad.json"
    bad_path.write_text(json.dumps(_payload(gt, {0: _hard_guess}), ensure_ascii=False), encoding="utf-8")
    rc = ev.main([
        "score", "--ground-truth", str(fixtures_dir / "ground_truth_dims.json"),
        "--predictions", str(bad_path), "--no-build", "--fail-on-gate",
    ])
    assert rc == 1
    capsys.readouterr()
