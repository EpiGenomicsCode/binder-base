"""Tests for the import_run management command.

Place at binder_backend/binderbase/tests.py (replaces the stub) and run:

    python manage.py test binderbase

Every network call is patched out, so these run offline and deterministically.

Each test here corresponds to a failure that actually occurred during BinderBase
integration, not to a hypothetical. The names say which.
"""
import csv
import io
import json
import os
import shutil
import tempfile
import urllib.error
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from binderbase import accessions, structure
from binderbase.management.commands import import_run as import_run_module
from binderbase.models import Binder, BinderRun, Protein

# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

UNIPROT = "P53396"
RUN_NAME = f"{UNIPROT}-ACLY_HPA022953-20261021"

# A BoltzGen all_designs_metrics.csv names the sequence column "designed_sequence".
# It has no column called "sequence" -- that one only appears in
# final_designs_metrics_<N>.csv, which the pipeline prunes. This is the exact
# shape that imported zero binders while reporting success.
BOLTZGEN_COLUMNS = [
    "id", "final_rank", "designed_sequence", "num_design",
    "design_to_target_iptm", "min_interaction_pae", "quality_score",
    "bb_target_aligned_rmsd_design", "designfolding-bb_rmsd",
    "pass_filters", "file_name",
]

FAKE_ALPHAFOLD = {
    "sequence": "MSAKAISEQTGKELLYKFICTTSAIQNRFKYARVTPDTDWARLLQDHPWLLSQNLVVKPDQLIKRRGKLG",
    "length": 69,
    "gene_name": "ACLY",
    "protein_name": "ATP-citrate synthase",
    "organism": "Homo sapiens",
    "cif_url": "https://example.invalid/model.cif",
    "pae_doc_url": "https://example.invalid/pae.json",
}


def _write_run(root, name=RUN_NAME, n_designs=5, sequence_column="designed_sequence",
               with_meta=True, with_cifs=True, n_rows=None):
    """Build a minimal but structurally faithful run directory."""
    run = os.path.join(root, "runs", name)
    designs = os.path.join(run, "final_ranked_designs", f"final_{n_designs}_designs")
    os.makedirs(designs, exist_ok=True)
    os.makedirs(os.path.join(run, "config"), exist_ok=True)

    cols = [sequence_column if c == "designed_sequence" else c for c in BOLTZGEN_COLUMNS]
    rows = n_designs if n_rows is None else n_rows
    csv_path = os.path.join(run, "final_ranked_designs", "all_designs_metrics.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for i in range(1, rows + 1):
            fname = f"{name.split('-')[1]}_{i:03d}.cif"
            w.writerow({
                "id": f"design_{i}",
                "final_rank": i,
                sequence_column: "AAAAGLAAGRALLPAGLAAGAEG"[: 10 + i],
                "num_design": i,
                "design_to_target_iptm": round(0.9 - i * 0.05, 4),
                "min_interaction_pae": round(3.0 + i, 3),
                "quality_score": round(1.0 - i * 0.1, 3),
                "bb_target_aligned_rmsd_design": round(1.0 + i, 3),
                "designfolding-bb_rmsd": round(0.8 + i * 0.1, 3),
                "pass_filters": "True" if i <= 2 else "False",
                "file_name": fname,
            })
            if with_cifs:
                with open(os.path.join(designs, f"rank{i:03d}_{fname}"), "w") as cf:
                    cf.write("data_test\n#\n")

    with open(os.path.join(run, "steps.yaml"), "w") as fh:
        fh.write("steps:\n- name: folding\n  config_file: config/folding.yaml\n")
    with open(os.path.join(run, "config", "folding.yaml"), "w") as fh:
        fh.write("seed: 42\nsampling_steps: 16\n")
    with open(os.path.join(run, f"{name}.cif"), "w") as fh:
        fh.write("data_target\n#\n")
    if with_meta:
        with open(os.path.join(run, "meta.json"), "w") as fh:
            fh.write(
                '{"UniProt ID": "%s", "Run date": "2026-10-21",'
                ' "Algorithm": "BlitzGen 1.0.0", "Hardware": "A100",'
                ' "Hotspot residues": "764-861", "Triage bio score": 2.15}' % UNIPROT
            )
    return run


class _RunFixtureMixin:
    """setUp shared by the import and promoted-column suites.

    A mixin rather than a base TestCase: subclassing a TestCase re-runs every
    one of its tests in the subclass, which double-reports failures.
    """

    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="binderbase-test-")
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)

        # No network in tests. _download_file is patched to write a stub so the
        # FileField paths are still exercised.
        def fake_download(url, dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w") as fh:
                fh.write("stub")

        patches = [
            mock.patch("binderbase.management.commands.import_run._fetch_alphafold",
                       return_value=dict(FAKE_ALPHAFOLD)),
            mock.patch("binderbase.management.commands.import_run._fetch_biological_function",
                       return_value="Catalyses the cleavage of citrate."),
            mock.patch("binderbase.management.commands.import_run._download_file",
                       side_effect=fake_download),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _import(self):
        with override_settings(MEDIA_ROOT=self.media):
            call_command("import_run", verbosity=0)


class ImportRunTestCase(_RunFixtureMixin, TestCase):

    # -- the regression that motivated this file ----------------------------

    def test_boltzgen_designed_sequence_column_imports_binders(self):
        """all_designs_metrics.csv names the column 'designed_sequence'.

        Before CSV_COLUMN_MAP knew that name, every row failed the
        binder_sequence check and the run imported with binders=0 while
        reporting success.
        """
        _write_run(self.media, n_designs=5)
        self._import()
        self.assertEqual(Binder.objects.count(), 5)
        self.assertEqual(Binder.objects.exclude(binder_sequence="").count(), 5)

    def test_zero_binders_from_populated_csv_is_an_error(self):
        """A CSV with rows but no mappable sequence column must fail loudly.

        Silence here produces a populated database containing no designs.
        """
        _write_run(self.media, n_designs=5, sequence_column="peptide_seq")
        with self.assertRaises(CommandError) as ctx:
            self._import()
        msg = str(ctx.exception)
        self.assertIn("0 binders", msg)
        self.assertIn("binder_sequence", msg)

    # -- core behaviour ------------------------------------------------------

    def test_protein_run_and_metrics_are_populated(self):
        _write_run(self.media, n_designs=3)
        self._import()

        protein = Protein.objects.get(uniprot_id=UNIPROT)
        self.assertEqual(protein.gene_name, "ACLY")
        self.assertTrue(protein.cif_path)

        run = BinderRun.objects.get()
        self.assertEqual(run.algorithm, "BlitzGen 1.0.0")
        self.assertIn("steps", run.steps_config)
        # unmapped meta.json keys must survive into metadata
        self.assertEqual(run.metadata.get("Hotspot residues"), "764-861")

        top = Binder.objects.order_by("final_rank").first()
        self.assertEqual(top.final_rank, 1)
        self.assertAlmostEqual(top.design_to_target_iptm, 0.85, places=4)
        # unmapped CSV columns must survive into metrics
        self.assertIn("bb_target_aligned_rmsd_design", top.metrics)
        self.assertTrue(top.cif_path, "rank-matched CIF should resolve")

    def test_pass_filters_drives_status(self):
        _write_run(self.media, n_designs=5)
        self._import()
        self.assertEqual(Binder.objects.filter(status="success").count(), 2)
        self.assertEqual(Binder.objects.filter(status="failed").count(), 3)

    # -- operational properties ---------------------------------------------

    def test_reimport_is_idempotent(self):
        _write_run(self.media, n_designs=4)
        self._import()
        self._import()
        self.assertEqual(BinderRun.objects.count(), 1)
        self.assertEqual(Binder.objects.count(), 4)

    def test_run_dir_without_date_suffix_is_skipped(self):
        """import_run requires <UNIPROT>-<label>-<YYYYMMDD> and hard-skips anything
        else. A campaign script that omits the date produces runs that silently
        never import."""
        _write_run(self.media, name=f"{UNIPROT}-ACLY_HPA022953")
        self._import()
        self.assertEqual(BinderRun.objects.count(), 0)

    def test_run_without_meta_json_is_skipped(self):
        _write_run(self.media, with_meta=False)
        self._import()
        self.assertEqual(BinderRun.objects.count(), 0)

    def test_binder_without_matching_cif_still_imports(self):
        """Missing structures must not cost us the metrics row."""
        _write_run(self.media, n_designs=3, with_cifs=False)
        self._import()
        self.assertEqual(Binder.objects.count(), 3)
        self.assertEqual(Binder.objects.exclude(cif_path="").count(), 0)


# ---------------------------------------------------------------------------
# locating a design's structure
# ---------------------------------------------------------------------------

from binderbase.management.commands.import_run import (         # noqa: E402
    _find_design_structure,
)


class FindDesignStructureTestCase(TestCase):
    """The CSV names a .cif; what is on disk may be .bcif, .cif, or both.

    Both is not a corrupt state -- it is what a run looks like part way
    through backfill_bcif, and an import that ran against it has to pick the
    same file the backfill is converging on.
    """

    def setUp(self):
        self.designs = tempfile.mkdtemp(prefix="binderbase-designs-")
        self.addCleanup(shutil.rmtree, self.designs, ignore_errors=True)
        self.top = os.path.join(self.designs, "final_30_designs")
        self.refold = os.path.join(self.top, "before_refolding")
        os.makedirs(self.refold)

    def _touch(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, "w") as fh:
            fh.write("data_test\n#\n")
        return path

    def test_finds_text_cif(self):
        want = self._touch(self.top, "rank1_design_0.cif")
        self.assertEqual(
            _find_design_structure(self.designs, 1, "design_0.cif"), want)

    def test_finds_bcif_when_csv_still_names_the_text_file(self):
        """The CSV is written by BoltzGen, before any conversion happens, so
        its file_name column always says .cif."""
        want = self._touch(self.top, "rank1_design_0.bcif")
        self.assertEqual(
            _find_design_structure(self.designs, 1, "design_0.cif"), want)

    def test_bcif_wins_when_both_exist(self):
        self._touch(self.top, "rank1_design_0.cif")
        want = self._touch(self.top, "rank1_design_0.bcif")
        self.assertEqual(
            _find_design_structure(self.designs, 1, "design_0.cif"), want)

    def test_refolded_wins_over_before_refolding(self):
        """Same filename in both directories -- the metrics in the CSV
        describe the refolded structure, so that is the one to point at."""
        want = self._touch(self.top, "rank1_design_0.cif")
        self._touch(self.refold, "rank1_design_0.cif")
        self.assertEqual(
            _find_design_structure(self.designs, 1, "design_0.cif"), want)

    def test_refolded_text_beats_before_refolding_bcif(self):
        """Directory outranks extension: a .bcif in before_refolding is still
        the wrong structure."""
        want = self._touch(self.top, "rank1_design_0.cif")
        self._touch(self.refold, "rank1_design_0.bcif")
        self.assertEqual(
            _find_design_structure(self.designs, 1, "design_0.cif"), want)

    def test_rank_width_does_not_matter(self):
        want = self._touch(self.top, "rank001_design_0.cif")
        self.assertEqual(
            _find_design_structure(self.designs, 1, "design_0.cif"), want)

    def test_rank_must_match_exactly(self):
        """rank1_ and rank10_ share a prefix; the glob matches both and the
        regex is what tells them apart."""
        self._touch(self.top, "rank10_design_0.cif")
        self.assertIsNone(
            _find_design_structure(self.designs, 1, "design_0.cif"))

    def test_missing_structure_is_none(self):
        self.assertIsNone(
            _find_design_structure(self.designs, 1, "design_0.cif"))


# ---------------------------------------------------------------------------
# promoted metric columns
# ---------------------------------------------------------------------------

from io import StringIO                                        # noqa: E402
from django.core.management import call_command as _call        # noqa: E402
from binderbase.metrics import promoted, to_bool, to_float      # noqa: E402


class MetricCastTestCase(TestCase):
    """Everything in `metrics` arrives as a string from csv.DictReader, so the
    casts are the whole correctness surface of the promoted columns."""

    def test_floats_parse_from_strings(self):
        self.assertEqual(to_float("6.92571"), 6.92571)
        self.assertEqual(to_float("-0.5"), -0.5)
        self.assertEqual(to_float(3.0), 3.0)

    def test_non_finite_and_blank_become_null(self):
        # These appear in real pipeline output. Left uncast they would break
        # ordering and comparison on the column.
        for v in ("", None, "nan", "NaN", "inf", "-inf", "n/a", "None"):
            self.assertIsNone(to_float(v), f"{v!r} should cast to None")

    def test_bools_parse_from_csv_text(self):
        for v in ("True", "true", "1", True):
            self.assertIs(to_bool(v), True, f"{v!r}")
        for v in ("False", "false", "0", False):
            self.assertIs(to_bool(v), False, f"{v!r}")
        self.assertIsNone(to_bool("maybe"))
        self.assertIsNone(to_bool(None))

    def test_hyphenated_key_maps_to_identifier(self):
        """'designfolding-bb_rmsd' is not a legal Python name; the mapping must
        be explicit or the column silently stays null."""
        out = promoted({"designfolding-bb_rmsd": "1.25"})
        self.assertEqual(out["designfolding_bb_rmsd"], 1.25)

    def test_absent_keys_are_null_not_an_error(self):
        """BinderBase ingests runs from any design tool, so a run that is not
        from BoltzGen simply will not carry these keys."""
        out = promoted({"something_else": "1"})
        self.assertTrue(all(v is None for v in out.values()))


class PromotedColumnTestCase(_RunFixtureMixin, TestCase):
    """Reuses the import fixture; asserts the columns mirror the JSON."""

    def test_import_populates_columns_without_backfill(self):
        _write_run(self.media, n_designs=5)
        self._import()
        self.assertEqual(
            Binder.objects.filter(bb_target_aligned_rmsd_design__isnull=False).count(), 5,
            "import_run must populate promoted columns, not leave them for a backfill")

    def test_columns_match_the_json_they_mirror(self):
        _write_run(self.media, n_designs=4)
        self._import()
        for b in Binder.objects.all():
            self.assertEqual(b.bb_target_aligned_rmsd_design,
                             float(b.metrics["bb_target_aligned_rmsd_design"]))
            self.assertEqual(b.designfolding_bb_rmsd,
                             float(b.metrics["designfolding-bb_rmsd"]))
            self.assertEqual(b.pass_filters,
                             b.metrics["pass_filters"].strip().lower() == "true")

    def test_columns_are_queryable(self):
        """The point of the exercise: filtering without scanning JSON."""
        _write_run(self.media, n_designs=5)
        self._import()
        # fixture writes bb_target_aligned_rmsd_design = 1.0 + i for i in 1..5
        self.assertEqual(Binder.objects.filter(
            bb_target_aligned_rmsd_design__lt=3.5).count(), 2)
        self.assertEqual(Binder.objects.filter(pass_filters=True).count(), 2)

    def test_backfill_repairs_rows_with_null_columns(self):
        _write_run(self.media, n_designs=5)
        self._import()
        Binder.objects.update(**{f: None for f in
                                 ("min_interaction_pae", "bb_target_aligned_rmsd_design",
                                  "designfolding_bb_rmsd", "pass_filters")})
        self.assertEqual(
            Binder.objects.filter(bb_target_aligned_rmsd_design__isnull=False).count(), 0)
        _call("backfill_metrics", stdout=StringIO())
        self.assertEqual(
            Binder.objects.filter(bb_target_aligned_rmsd_design__isnull=False).count(), 5)

    def test_backfill_is_idempotent(self):
        _write_run(self.media, n_designs=3)
        self._import()
        out = StringIO()
        _call("backfill_metrics", stdout=out)
        self.assertIn("nothing to backfill", out.getvalue())

    def test_scan_reports_coverage_without_writing(self):
        _write_run(self.media, n_designs=3)
        self._import()
        Binder.objects.update(bb_target_aligned_rmsd_design=None)
        out = StringIO()
        _call("backfill_metrics", "--scan", stdout=out)
        self.assertIn("100.0%", out.getvalue())
        # --scan must not repair anything
        self.assertEqual(
            Binder.objects.filter(bb_target_aligned_rmsd_design__isnull=False).count(), 0)


# ---------------------------------------------------------------------------
# run summary endpoint
# ---------------------------------------------------------------------------

from django.test import Client                                  # noqa: E402


class RunBinderTestCase(TestCase):
    def test_detail_is_scoped_to_the_binders_run(self):
        protein = Protein.objects.create(uniprot_id="P12345", sequence="MKV")
        run = BinderRun.objects.create(protein=protein)
        other_run = BinderRun.objects.create(protein=protein)
        binder = Binder.objects.create(run=run, binder_sequence="AG", final_rank=42,
                                       cif_path="runs/design.bcif")

        response = self.client.get(f"/api/runs/{run.id}/binders/{binder.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], binder.id)
        self.assertEqual(response.json()["final_rank"], 42)
        self.assertEqual(response.json()["cif_path"], "runs/design.bcif")
        self.assertEqual(
            self.client.get(f"/api/runs/{other_run.id}/binders/{binder.id}").status_code,
            404,
        )


class RunSummaryTestCase(TestCase):
    """Built on synthetic binders so the arithmetic is checkable by hand.

    The real ACLY run has zero placement hits, which cannot exercise the
    enrichment path at all.
    """

    def setUp(self):
        self.protein = Protein.objects.create(
            uniprot_id="P12345", gene_name="TESTG", sequence="MKV", length=3)
        self.run = BinderRun.objects.create(
            protein=self.protein, algorithm="BlitzGen 1.0.0", hardware="A100",
            run_dir="runs/P12345-TESTG_HPA1-20261023",
            metadata={"Hotspot residues": "10-40", "Crop length": 120,
                      "Container": "blitzgen.sif"})
        # 20 binders, quality_score descending with rank.
        # Placement: ranks 1-5 and 11 are hits (<2.0); 6 hits in 20 overall.
        #   base rate   = 6/20  = 0.30
        #   top-10 rate = 5/10  = 0.50   -> fold 1.67
        hits = {1, 2, 3, 4, 5, 11}
        for i in range(1, 21):
            Binder.objects.create(
                run=self.run, binder_sequence="A" * (10 + i), binder_length=10 + i,
                final_rank=i, quality_score=1.0 - i * 0.01,
                design_to_target_iptm=0.9 - i * 0.02,
                min_interaction_pae=3.0 + i,
                bb_target_aligned_rmsd_design=(1.0 if i in hits else 25.0),
                designfolding_bb_rmsd=(0.9 if i <= 12 else 9.0),
                pass_filters=(i <= 4),
                metrics={"note": "synthetic"},
            )

    def _summary(self, **params):
        resp = Client().get(f"/api/runs/{self.run.id}/summary", params)
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_counts_and_rates(self):
        d = self._summary()
        self.assertEqual(d["counts"], {
            "designs": 20, "passed_filters": 4,
            "placement_hits": 6, "monomer_consistent": 12})
        self.assertAlmostEqual(d["rates"]["placement"], 0.30)
        self.assertAlmostEqual(d["rates"]["monomer"], 0.60)

    def test_enrichment_against_base_rate(self):
        d = self._summary()
        self.assertAlmostEqual(d["enrichment"]["base_rate"], 0.30)
        k10 = next(c for c in d["enrichment"]["curve"] if c["k"] == 10)
        self.assertAlmostEqual(k10["hit_rate"], 0.50)
        self.assertAlmostEqual(k10["fold"], 1.67, places=2)

    def test_enrichment_skips_k_larger_than_the_run(self):
        """20 binders must not produce a k=30 point computed over 20."""
        ks = [c["k"] for c in self._summary()["enrichment"]["curve"]]
        self.assertEqual(ks, [10])

    def test_thresholds_are_query_parameters(self):
        """2 A is a convention, not a property of the data."""
        d = self._summary(placement_threshold=30.0)
        self.assertEqual(d["counts"]["placement_hits"], 20)
        self.assertEqual(d["rates"]["placement_threshold"], 30.0)

    def test_histogram_reports_overflow_separately(self):
        """Clamped outliers must be distinguishable, or the end bar lies.

        The real ACLY run has 56 of 65 in its top placement bin sitting beyond
        the 40 A ceiling, so without this the UI renders "38-40" for what is
        actually ">=38, including values at 100".
        """
        # placement histogram spans 0-40; put one design well past the ceiling
        Binder.objects.create(
            run=self.run, binder_sequence="A" * 30, final_rank=99,
            quality_score=0.0, bb_target_aligned_rmsd_design=100.0, metrics={})
        h = self._summary()["histograms"]["bb_target_aligned_rmsd_design"]
        self.assertEqual(h["n"], 21)
        self.assertEqual(sum(h["counts"]), 21, "clamped values still counted in a bin")
        self.assertEqual(h["overflow"], 1, "but reported separately so the bar is honest")
        self.assertEqual(h["underflow"], 0)

    def test_best_is_the_top_ranked_design(self):
        d = self._summary()
        self.assertEqual(d["best"]["final_rank"], 1)
        self.assertAlmostEqual(d["best"]["bb_target_aligned_rmsd_design"], 1.0)

    def test_target_and_provenance_come_from_metadata(self):
        d = self._summary()
        self.assertEqual(d["target"]["epitope"], "10-40")
        self.assertEqual(d["provenance"]["container"], "blitzgen.sif")
        self.assertEqual(d["provenance"]["algorithm"], "BlitzGen 1.0.0")

    def test_empty_run_does_not_divide_by_zero(self):
        empty = BinderRun.objects.create(
            protein=self.protein, run_dir="runs/P12345-EMPTY-20261023", metadata={})
        d = Client().get(f"/api/runs/{empty.id}/summary").json()
        self.assertEqual(d["counts"]["designs"], 0)
        self.assertEqual(d["rates"]["placement"], 0.0)
        self.assertIsNone(d["best"])
        self.assertEqual(d["enrichment"]["curve"], [])

    def test_run_without_metadata_does_not_error(self):
        bare = BinderRun.objects.create(
            protein=self.protein, run_dir="runs/P12345-BARE-20261023", metadata=None)
        d = Client().get(f"/api/runs/{bare.id}/summary").json()
        self.assertIsNone(d["target"]["epitope"])

    def test_unknown_run_is_404(self):
        self.assertEqual(Client().get("/api/runs/999999/summary").status_code, 404)

    # -- contract with the frontend -----------------------------------------

    def test_summary_payload_shape_is_the_frontend_contract(self):
        """The RunSummary interface in binder_frontend/src/types/index.ts is
        written against these exact keys.

        A rename here does not break the build on either side -- the frontend
        reads JSON, so a missing key arrives as undefined and the run page
        quietly renders blanks. Pinning the shape here is what turns that into
        a failing test instead of an empty panel nobody notices.
        """
        d = self._summary()
        self.assertEqual(
            set(d),
            {"run_id", "protein", "target", "counts", "rates", "best",
             "histograms", "enrichment", "provenance"})
        self.assertEqual(set(d["protein"]), {"id", "uniprot_id", "gene_name"})
        self.assertEqual(set(d["target"]),
                         {"epitope", "crop_length", "structure_source",
                          "masked_faces", "residues", "residue_offset"})
        self.assertEqual(set(d["counts"]),
                         {"designs", "passed_filters", "placement_hits",
                          "monomer_consistent"})
        self.assertEqual(set(d["rates"]),
                         {"pass", "placement", "monomer",
                          "placement_threshold", "monomer_threshold"})
        self.assertEqual(set(d["best"]),
                         {"binder_id", "final_rank", "quality_score",
                          "design_to_target_iptm", "min_interaction_pae",
                          "bb_target_aligned_rmsd_design", "designfolding_bb_rmsd"})
        self.assertEqual(set(d["enrichment"]), {"base_rate", "curve"})
        self.assertEqual(set(d["enrichment"]["curve"][0]), {"k", "hit_rate", "fold"})

    def test_summary_histogram_keys_match_what_the_frontend_draws(self):
        """Two consumers read these by name, so a rename has to fail here.

        RunDetail.tsx charts the first four as the run's distributions;
        binderMetrics.ts keys all five off `histKey` to draw a design's own
        value against its run inside the binder modal. complex_plddt is in the
        payload for the second consumer and is deliberately not on the run
        page, because it is stored 0-1 and an axis labelled from these edges
        would contradict the 0-100 the glossary defines.

        Note the underscore in designfolding_bb_rmsd: the metric is spelled
        'designfolding-bb_rmsd' in the pipeline CSV, and the hyphen is not a
        legal identifier, so the promoted column and this payload use an
        underscore. A chart keyed off the CSV spelling would render nothing.
        """
        h = self._summary()["histograms"]
        self.assertEqual(
            set(h),
            {"design_to_target_iptm", "min_interaction_pae",
             "bb_target_aligned_rmsd_design", "designfolding_bb_rmsd",
             "complex_plddt"})
        for name, hist in h.items():
            self.assertEqual(set(hist),
                             {"edges", "counts", "n", "underflow", "overflow"},
                             f"histogram {name}")
            self.assertEqual(len(hist["edges"]), len(hist["counts"]) + 1)


class RunIndexTestCase(TestCase):
    """GET /api/runs -- the leaderboard that makes a campaign comparable.

    Two runs with deliberately different shapes: one where the designs placed,
    one where none did. A single-run fixture cannot catch the aggregate leaking
    across the GROUP BY, which is the mistake this endpoint is most exposed to.
    """

    def setUp(self):
        self.good_p = Protein.objects.create(
            uniprot_id="P15692", gene_name="VEGFA", sequence="MKV", length=3)
        self.bad_p = Protein.objects.create(
            uniprot_id="P53396", gene_name="ACLY", sequence="MKV", length=3)

        # 10 designs, 4 placed, 6 monomer-consistent, 2 passed.
        self.good = BinderRun.objects.create(
            protein=self.good_p, algorithm="BlitzGen 1.0.0",
            run_dir="runs/P15692-VEGFA_HPA069116-20261029",
            metadata={"Hotspot residues": "239..258",
                      "Binding patch residues": "20"})
        for i in range(1, 11):
            Binder.objects.create(
                run=self.good, binder_sequence="A" * 20, final_rank=i,
                design_to_target_iptm=0.90 - i * 0.01,
                bb_target_aligned_rmsd_design=(1.0 if i <= 4 else 20.0),
                designfolding_bb_rmsd=(0.5 if i <= 6 else 9.0),
                pass_filters=(i <= 2))

        # 5 designs, none placed, none passed. No patch in metadata: this is a
        # run from before select_patch.py, declaring the whole span.
        self.bad = BinderRun.objects.create(
            protein=self.bad_p, algorithm="BlitzGen 1.0.0",
            run_dir="runs/P53396-ACLY_HPA022953-20261021",
            metadata={"Hotspot residues": "764-861"})
        for i in range(1, 6):
            Binder.objects.create(
                run=self.bad, binder_sequence="A" * 20, final_rank=i,
                design_to_target_iptm=0.3,
                bb_target_aligned_rmsd_design=30.0,
                designfolding_bb_rmsd=12.0,
                pass_filters=False)

    def _index(self, **params):
        resp = Client().get("/api/runs", params)
        self.assertEqual(resp.status_code, 200)
        d = resp.json()
        return d, {r["id"]: r for r in d["items"]}

    def test_counts_are_per_run_not_pooled(self):
        """The failure this endpoint invites: one run's binders counted into
        another's row, or every row showing the global total."""
        d, by_id = self._index()
        self.assertEqual(d["total"], 2)
        self.assertEqual(by_id[self.good.id]["designs"], 10)
        self.assertEqual(by_id[self.bad.id]["designs"], 5)
        self.assertEqual(by_id[self.good.id]["placement_hits"], 4)
        self.assertEqual(by_id[self.bad.id]["placement_hits"], 0)
        self.assertEqual(by_id[self.good.id]["monomer_consistent"], 6)
        self.assertEqual(by_id[self.good.id]["passed_filters"], 2)

    def test_rates_divide_by_the_run_s_own_designs(self):
        _, by_id = self._index()
        g = by_id[self.good.id]
        self.assertAlmostEqual(g["placement_rate"], 0.4)
        self.assertAlmostEqual(g["monomer_rate"], 0.6)
        self.assertAlmostEqual(g["pass_rate"], 0.2)
        self.assertAlmostEqual(by_id[self.bad.id]["placement_rate"], 0.0)

    def test_best_placement_is_a_minimum_not_a_maximum(self):
        """Placement is an RMSD. Taking Max here would rank every run by its
        worst design while calling it the best."""
        _, by_id = self._index()
        self.assertAlmostEqual(by_id[self.good.id]["best_placement"], 1.0)
        self.assertAlmostEqual(by_id[self.good.id]["best_iptm"], 0.89)

    def test_thresholds_are_query_parameters(self):
        d, by_id = self._index(placement_threshold=25.0)
        self.assertEqual(by_id[self.good.id]["placement_hits"], 10)
        self.assertEqual(by_id[self.bad.id]["placement_hits"], 0)
        self.assertEqual(d["placement_threshold"], 25.0)

    def test_epitope_comes_from_metadata_in_both_formats(self):
        _, by_id = self._index()
        self.assertEqual(by_id[self.good.id]["epitope"], "239..258")
        self.assertEqual(by_id[self.good.id]["epitope_residues"], 20)
        # Pre-patch run: a span, and no residue count to report.
        self.assertEqual(by_id[self.bad.id]["epitope"], "764-861")
        self.assertIsNone(by_id[self.bad.id]["epitope_residues"])

    def test_run_with_no_binders_does_not_divide_by_zero(self):
        BinderRun.objects.create(
            protein=self.bad_p, run_dir="runs/empty-20261029", metadata={})
        d, _ = self._index()
        empty = next(r for r in d["items"] if r["designs"] == 0)
        self.assertEqual(empty["placement_rate"], 0.0)
        self.assertIsNone(empty["best_placement"])

    def test_run_without_metadata_does_not_error(self):
        BinderRun.objects.create(
            protein=self.bad_p, run_dir="runs/nometa-20261029", metadata=None)
        d, _ = self._index()
        self.assertEqual(d["total"], 3)

    def test_index_payload_shape_is_the_frontend_contract(self):
        """RunListRow in binder_frontend/src/types/index.ts is written against
        these keys. A rename arrives on the client as undefined, so the table
        renders blank columns rather than failing -- pin it here instead."""
        d, _ = self._index()
        self.assertEqual(set(d),
                         {"items", "total", "placement_threshold", "monomer_threshold"})
        self.assertEqual(
            set(d["items"][0]),
            {"id", "protein_id", "run_code", "uniprot_id", "gene_name", "algorithm",
             "run_datetime", "epitope", "epitope_residues", "designs",
             "placement_hits", "monomer_consistent", "passed_filters",
             "placement_rate", "monomer_rate", "pass_rate",
             "best_iptm", "best_placement"})

    def test_index_matches_the_summary_for_the_same_run(self):
        """Two endpoints computing the same four counts by different routes --
        one grouped annotation, one per-run aggregate. They must not drift."""
        _, by_id = self._index()
        row = by_id[self.good.id]
        s = Client().get(f"/api/runs/{self.good.id}/summary").json()
        self.assertEqual(row["designs"], s["counts"]["designs"])
        self.assertEqual(row["placement_hits"], s["counts"]["placement_hits"])
        self.assertEqual(row["monomer_consistent"], s["counts"]["monomer_consistent"])
        self.assertEqual(row["passed_filters"], s["counts"]["passed_filters"])
        self.assertAlmostEqual(row["placement_rate"], s["rates"]["placement"])


class ExportTestCase(TestCase):
    """CSV / FASTA / meta.json downloads.

    All of these stream, so the body arrives as `streaming_content` and
    `response.content` raises -- reading them through a helper keeps that from
    being rediscovered per test.
    """

    def setUp(self):
        self.protein = Protein.objects.create(
            uniprot_id="P15692", gene_name="VEGFA", sequence="MKV", length=3)
        self.run = BinderRun.objects.create(
            protein=self.protein, algorithm="BlitzGen 1.0.0",
            run_dir="runs/P15692-VEGFA_HPA069116-20261029",
            metadata={"Hotspot residues": "239..258",
                      "Binding patch residues": "20",
                      "Container": "blitzgen.sif"})
        for i in range(1, 6):
            Binder.objects.create(
                run=self.run,
                binder_sequence="ACDEFGHIKL" * (6 + i),   # 60-110 aa, > one wrap
                binder_length=10 * (6 + i),
                final_rank=i,
                status="success" if i <= 2 else "failure",
                quality_score=1.0 - i * 0.1,
                design_to_target_iptm=0.9 - i * 0.05,
                min_interaction_pae=2.0 + i,
                bb_target_aligned_rmsd_design=(1.0 if i <= 2 else 20.0),
                designfolding_bb_rmsd=0.8,
                complex_plddt=85.0,
                pass_filters=(i <= 2),
                metrics={"id": 1, "file_name": "x.cif", "extra_metric": i * 10},
            )

    def _body(self, url, **params):
        resp = Client().get(url, params)
        self.assertEqual(resp.status_code, 200)
        return resp, b"".join(resp.streaming_content).decode()

    def _csv(self, url, **params):
        resp, text = self._body(url, **params)
        return resp, list(csv.reader(io.StringIO(text)))

    # -- binders.csv ---------------------------------------------------------

    def test_csv_exports_every_binder_not_one_page(self):
        """The default listing pages at 20. An export that inherited that would
        be the thing it exists to replace."""
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        self.assertEqual(len(rows), 6)          # header + 5
        self.assertEqual(rows[0][0], "binder_id")

    def test_csv_header_is_the_stable_contract(self):
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        self.assertEqual(rows[0], [
            "binder_id", "run_id", "run_code", "uniprot_id", "gene_name",
            "final_rank",
            "status", "pass_filters", "binder_length", "binder_sequence",
            "quality_score", "design_to_target_iptm", "min_interaction_pae",
            "bb_target_aligned_rmsd_design", "bb_rmsd_design",
            "designfolding_bb_rmsd", "complex_plddt", "design_ptm",
            "failure_reason", "cif_path"])

    def test_csv_carries_run_and_protein_identity_on_every_row(self):
        """So concatenating a hundred run exports stays self-describing.

        Keyed off the header rather than by position, because this broke the
        first time a column was inserted ahead of it."""
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        header = rows[0]
        for row in rows[1:]:
            cell = dict(zip(header, row))
            self.assertEqual(cell["run_id"], str(self.run.id))
            self.assertEqual(cell["uniprot_id"], "P15692")
            self.assertEqual(cell["gene_name"], "VEGFA")

    def test_csv_respects_the_status_filter(self):
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv", status="success")
        self.assertEqual(len(rows), 3)
        status = rows[0].index("status")
        self.assertTrue(all(r[status] == "success" for r in rows[1:]))

    def test_csv_respects_the_sort_the_table_was_showing(self):
        """A download that came back in a different order than the table the
        user clicked it from is a bug, not a detail."""
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv",
                            sort="rank", sort_dir="desc")
        rank = rows[0].index("final_rank")
        self.assertEqual([r[rank] for r in rows[1:]], ["5", "4", "3", "2", "1"])

    def test_csv_quotes_a_field_containing_a_comma(self):
        """csv.writer rather than ','.join: a failure reason is free text."""
        Binder.objects.create(
            run=self.run, binder_sequence="AAA", final_rank=99,
            failure_reason='clash, severe; "overlap"')
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        rank = rows[0].index("final_rank")
        row = next(r for r in rows[1:] if r[rank] == "99")
        reason = rows[0].index("failure_reason")
        self.assertEqual(row[reason], 'clash, severe; "overlap"')

    def test_csv_promoted_columns_omit_the_metrics_json(self):
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        self.assertNotIn("extra_metric", rows[0])

    def test_csv_metrics_full_appends_the_pipeline_columns(self):
        _, rows = self._csv(f"/api/runs/{self.run.id}/binders.csv", metrics="full")
        self.assertIn("extra_metric", rows[0])
        # id and file_name are hidden everywhere else; the export must not
        # reintroduce them.
        self.assertNotIn("file_name", rows[0])
        col = rows[0].index("extra_metric")
        self.assertEqual(rows[1][col], "10")

    def test_csv_filename_names_the_target(self):
        resp, _ = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        self.assertEqual(
            resp["Content-Disposition"],
            f'attachment; filename="P15692-VEGFA-run{self.run.id}-binders.csv"')

    def test_csv_unknown_run_is_404(self):
        self.assertEqual(
            Client().get("/api/runs/999999/binders.csv").status_code, 404)

    # -- binders.fasta -------------------------------------------------------

    def test_fasta_has_one_record_per_binder(self):
        _, text = self._body(f"/api/runs/{self.run.id}/binders.fasta")
        self.assertEqual(text.count(">"), 5)

    def test_fasta_defline_carries_the_scoring_metrics(self):
        """A bare sequence file loses the only thing telling two designs
        apart, and the defline is all that survives most alignment tools."""
        _, text = self._body(f"/api/runs/{self.run.id}/binders.fasta")
        first = text.splitlines()[0]
        self.assertTrue(first.startswith(">binder"))
        self.assertIn(f"run={self.run.id}", first)
        self.assertIn("uniprot=P15692", first)
        self.assertIn("gene=VEGFA", first)
        self.assertIn("rank=1", first)
        self.assertIn("iptm=0.85", first)
        self.assertIn("pass=yes", first)

    def test_fasta_identifier_is_unique_per_binder(self):
        _, text = self._body(f"/api/runs/{self.run.id}/binders.fasta")
        ids = [ln.split()[0] for ln in text.splitlines() if ln.startswith(">")]
        self.assertEqual(len(ids), len(set(ids)))

    def test_fasta_wraps_sequences(self):
        _, text = self._body(f"/api/runs/{self.run.id}/binders.fasta")
        seq_lines = [ln for ln in text.splitlines() if ln and not ln.startswith(">")]
        self.assertTrue(seq_lines)
        self.assertTrue(all(len(ln) <= 60 for ln in seq_lines))

    def test_fasta_sequences_round_trip_unchanged(self):
        """Wrapping must not drop or duplicate residues."""
        _, text = self._body(f"/api/runs/{self.run.id}/binders.fasta")
        joined, current = {}, None
        for ln in text.splitlines():
            if ln.startswith(">"):
                current = ln.split("|")[0][7:]
                joined[current] = ""
            elif current:
                joined[current] += ln
        for b in self.run.binder_set.all():
            self.assertEqual(joined[str(b.id)], b.binder_sequence)

    def test_fasta_limit_takes_the_leading_n_in_sort_order(self):
        _, text = self._body(f"/api/runs/{self.run.id}/binders.fasta", limit=2)
        self.assertEqual(text.count(">"), 2)
        self.assertIn("rank=1", text)
        self.assertNotIn("rank=3", text)

    def test_fasta_limit_names_itself_in_the_filename(self):
        resp, _ = self._body(f"/api/runs/{self.run.id}/binders.fasta", limit=2)
        self.assertIn("top2.fasta", resp["Content-Disposition"])

    # -- meta.json -----------------------------------------------------------

    def test_meta_json_returns_the_provenance_record(self):
        resp = Client().get(f"/api/runs/{self.run.id}/meta.json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["Container"], "blitzgen.sif")
        self.assertIn("attachment", resp["Content-Disposition"])

    def test_meta_json_without_metadata_is_an_empty_object(self):
        bare = BinderRun.objects.create(
            protein=self.protein, run_dir="runs/bare-20261029", metadata=None)
        resp = Client().get(f"/api/runs/{bare.id}/meta.json")
        self.assertEqual(json.loads(resp.content), {})

    # -- runs.csv ------------------------------------------------------------

    def test_runs_csv_has_one_row_per_run(self):
        BinderRun.objects.create(
            protein=self.protein, run_dir="runs/second-20261029", metadata={})
        _, rows = self._csv("/api/runs.csv")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][0], "run_id")

    def test_runs_csv_matches_the_index_endpoint(self):
        """Same leaderboard, two renderings. They must not drift."""
        _, rows = self._csv("/api/runs.csv")
        index = Client().get("/api/runs").json()["items"][0]
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual(int(row["designs"]), index["designs"])
        self.assertEqual(int(row["placement_hits"]), index["placement_hits"])
        self.assertAlmostEqual(float(row["placement_rate"]), index["placement_rate"])
        self.assertEqual(row["epitope"], index["epitope"])

    def test_runs_csv_thresholds_reach_both_the_rates_and_the_filename(self):
        resp, rows = self._csv("/api/runs.csv", placement_threshold=25.0)
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual(int(row["placement_hits"]), 5)
        self.assertIn("placement25.0A", resp["Content-Disposition"])

    # -- header safety -------------------------------------------------------

    def test_filename_cannot_inject_a_response_header(self):
        """gene_name is free text from whatever wrote the run, and it lands in
        Content-Disposition. A newline there is response splitting."""
        self.protein.gene_name = 'ev"il\r\nX-Injected: 1'
        self.protein.save()
        resp, _ = self._csv(f"/api/runs/{self.run.id}/binders.csv")
        disposition = resp["Content-Disposition"]
        self.assertNotIn("\n", disposition)
        self.assertNotIn("\r", disposition)
        self.assertNotIn('ev"il', disposition)
        self.assertIsNone(resp.get("X-Injected"))


# ---------------------------------------------------------------------------
# binderbase.structure -- reading facts back out of a target CIF
# ---------------------------------------------------------------------------

_CIF_HEADER = """data_model
_entry.id model

loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_alt_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_entity_id
_atom_site.label_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
_atom_site.B_iso_or_equiv
_atom_site.pdbx_formal_charge
_atom_site.auth_seq_id
_atom_site.auth_asym_id
_atom_site.pdbx_PDB_model_num
"""


def _write_cif(path, b_by_residue, atoms=("N", "CA", "C"), seq=None,
               comp_by_residue=None):
    """A minimal but structurally real atom_site loop.

    Columns are emitted in BoltzGen's order because the parser reads by
    position within the declared loop, not from a fixed layout.

    `comp_by_residue` names the residues, for the tests that locate a crop
    inside its protein by identity; everything else is alanine and does not
    care.
    """
    lines = []
    if seq is not None:
        lines.append("_entity_poly.pdbx_seq_one_letter_code_can\n;" + seq + "\n;\n")
    lines.append(_CIF_HEADER)
    serial = 1
    for resi in sorted(b_by_residue):
        comp = (comp_by_residue or {}).get(resi, "ALA")
        for atom in atoms:
            lines.append(
                f"ATOM {serial} C {atom} . {comp} A 1 {resi} ? "
                f"0.0 0.0 0.0 1 {b_by_residue[resi]} ? {resi} A 1"
            )
            serial += 1
    lines.append("#")
    with open(path, "w") as handle:
        handle.write("\n".join(lines) + "\n")


_ONE_TO_THREE = {v: k for k, v in structure.THREE_TO_ONE.items()}


def _crop_cif(path, numbering, residues):
    """Write a crop of `residues` (one-letter) numbered by `numbering`.

    The two are zipped, so a discontiguous numbering writes a discontiguous
    crop -- which is the case that matters, since such a crop's sequence is
    not a substring of its protein.
    """
    numbering = list(numbering)
    comp = {resi: _ONE_TO_THREE[aa] for resi, aa in zip(numbering, residues)}
    _write_cif(path, {resi: 0 for resi in numbering}, comp_by_residue=comp)
    return path


class StructureTestCase(TestCase):
    """The B-factor encoding and the range grammar.

    These have no database and no command around them on purpose: everything
    below is a pure function, and it is the one place that decides what a
    B-factor of 80 means.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _cif(self, b_by_residue, **kwargs):
        path = os.path.join(self.tmp, "t.cif")
        _write_cif(path, b_by_residue, **kwargs)
        return path

    # -- classification ------------------------------------------------------

    def test_classify_b_bands(self):
        self.assertEqual(structure.classify_b(0), structure.UNCONSTRAINED)
        self.assertEqual(structure.classify_b(-1), structure.UNCONSTRAINED)
        self.assertEqual(structure.classify_b(80), structure.HOTSPOT)
        self.assertEqual(structure.classify_b(100), structure.HOTSPOT)
        self.assertEqual(structure.classify_b(119.9), structure.HOTSPOT)
        self.assertEqual(structure.classify_b(120), structure.MASKED)
        self.assertEqual(structure.classify_b(160), structure.MASKED)

    def test_a_structure_prep_target_never_reaches_the_masked_band(self):
        """Structure Prep writes hotspot_score * 100, so it tops out at 100.
        Classifying against 120 cannot reclassify anything it produced."""
        self.assertEqual(structure.classify_b(100), structure.HOTSPOT)

    def test_nan_is_unconstrained_not_an_exception(self):
        self.assertEqual(structure.classify_b(float("nan")), structure.UNCONSTRAINED)

    # -- the range grammar ---------------------------------------------------

    def test_to_ranges_matches_select_patch_syntax(self):
        self.assertEqual(structure.to_ranges([675, 676, 677, 678]), "675..678")
        self.assertEqual(structure.to_ranges([141, 243, 244]), "141,243..244")
        self.assertEqual(structure.to_ranges([7]), "7")
        self.assertEqual(structure.to_ranges([]), "")
        self.assertEqual(structure.to_ranges([3, 1, 2, 2]), "1..3")

    def test_parse_ranges_reads_both_syntaxes(self):
        """'..' is current; a bare hyphen is what pre-select_patch runs wrote,
        and both are still in the database."""
        self.assertEqual(structure.parse_ranges("1..3,7"), [1, 2, 3, 7])
        self.assertEqual(structure.parse_ranges("656-741"), list(range(656, 742)))
        self.assertEqual(structure.parse_ranges("5"), [5])
        self.assertEqual(structure.parse_ranges(""), [])
        self.assertEqual(structure.parse_ranges(None), [])

    def test_parse_ranges_skips_a_bad_segment_without_losing_the_rest(self):
        """Metadata is free-form from whatever importer wrote the run; one bad
        segment must not cost the whole epitope."""
        self.assertEqual(structure.parse_ranges("1..3,junk,10"), [1, 2, 3, 10])

    def test_the_two_are_inverses(self):
        for text in ("675..678,700..709,728..733", "141,243..244", "5"):
            self.assertEqual(
                structure.to_ranges(structure.parse_ranges(text)), text)

    # -- reading a file ------------------------------------------------------

    def test_recovers_the_epitope_meta_json_already_records(self):
        """Regression against ground truth.

        Q02763-TEK_HPA073265-20261029 has both values in its meta.json, and
        the parser reproduces them character for character against the real
        file. If this drifts, every recovered epitope names the wrong
        residues -- silently, because nothing else cross-checks it.
        """
        b = {}
        for lo, hi in [(577, 579), (589, 591), (598, 600), (614, 616), (625, 627)]:
            for r in range(lo, hi + 1):
                b[r] = 160
        for lo, hi in [(675, 678), (700, 709), (728, 733)]:
            for r in range(lo, hi + 1):
                b[r] = 80
        for r in list(range(580, 589)) + list(range(628, 675)):
            b[r] = 0
        found = structure.constraints_from_cif(self._cif(b))
        self.assertEqual(structure.to_ranges(found[structure.HOTSPOT]),
                         "675..678,700..709,728..733")
        self.assertEqual(structure.to_ranges(found[structure.MASKED]),
                         "577..579,589..591,598..600,614..616,625..627")
        self.assertEqual(len(found[structure.HOTSPOT]), 20)

    def test_a_residue_without_a_ca_still_counts(self):
        """Falling back to the largest B in the residue, rather than dropping
        it, keeps the epitope from silently shrinking."""
        path = os.path.join(self.tmp, "noca.cif")
        _write_cif(path, {1: 80, 2: 80}, atoms=("N", "C"))
        found = structure.constraints_from_cif(path)
        self.assertEqual(found["total"], 2)
        self.assertEqual(found[structure.HOTSPOT], [1, 2])

    def test_sequence_from_cif_reads_the_semicolon_block(self):
        """Moved out of import_run, where it had no test at all."""
        path = self._cif({1: 0}, seq="MKVLA")
        self.assertEqual(structure.sequence_from_cif(path), "MKVLA")

    def test_sequence_from_cif_returns_none_for_a_missing_file(self):
        self.assertIsNone(
            structure.sequence_from_cif(os.path.join(self.tmp, "nope.cif")))


# ---------------------------------------------------------------------------
# RunUpdateCommand subclasses
# ---------------------------------------------------------------------------

class _RunCommandMixin:
    """A run with a target structure under a throwaway MEDIA_ROOT."""

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        os.makedirs(os.path.join(self.media, "runs", "r1"))
        self.protein = Protein.objects.create(
            uniprot_id="Q02763", gene_name="TEK", sequence="A" * 1124, length=1124)

    def _make_run(self, b_by_residue, metadata=None,
                  algorithm="F1model_v6_trimmed", target_sequence=None,
                  folder="r1"):
        os.makedirs(os.path.join(self.media, "runs", folder), exist_ok=True)
        rel = f"runs/{folder}/target.cif"
        _write_cif(os.path.join(self.media, rel), b_by_residue)
        return BinderRun.objects.create(
            protein=self.protein,
            algorithm=algorithm,
            run_dir=f"runs/{folder}",
            cif_path=rel,
            target_sequence=target_sequence,
            metadata=metadata if metadata is not None else {},
        )

    def _call(self, command, **kwargs):
        out = io.StringIO()
        with override_settings(MEDIA_ROOT=self.media):
            call_command(command, stdout=out, stderr=out, **kwargs)
        return out.getvalue()

    @staticmethod
    def _patch(lo, hi, span=60):
        return {r: (80 if lo <= r <= hi else 0) for r in range(1, span)}


class BackfillRunMetadataTestCase(_RunCommandMixin, TestCase):
    """backfill_run_metadata --source constraints | patch-size."""

    def test_constraints_recover_a_missing_epitope(self):
        run = self._make_run(self._patch(10, 17))
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Hotspot residues"], "10..17")
        self.assertEqual(run.metadata["Binding patch residues"], 8)

    def test_a_recovered_epitope_says_it_was_reconstructed(self):
        """It must not be indistinguishable from one the run declared."""
        run = self._make_run(self._patch(10, 17))
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertIn("Recovered from the target structure",
                      run.metadata["Hotspot source"])

    def test_the_recovered_epitope_reaches_the_runs_index(self):
        """The point of the whole exercise: a blank Epitope cell fills in."""
        self._make_run(self._patch(10, 17))
        self.assertIsNone(Client().get("/api/runs").json()["items"][0]["epitope"])
        self._call("backfill_run_metadata", source="constraints")
        row = Client().get("/api/runs").json()["items"][0]
        self.assertEqual(row["epitope"], "10..17")
        self.assertEqual(row["epitope_residues"], 8)

    def test_masked_crop_faces_are_recorded_separately(self):
        b = self._patch(10, 17)
        for r in range(40, 43):
            b[r] = 160
        run = self._make_run(b)
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Hotspot residues"], "10..17")
        self.assertEqual(run.metadata["Masked cut faces"], "40..42")

    def test_an_existing_epitope_is_kept(self):
        """Safe to run across every run, including the 102 with real
        provenance, without --force."""
        run = self._make_run(self._patch(10, 17),
                             metadata={"Hotspot residues": "1..5",
                                       "Binding patch residues": 5})
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Hotspot residues"], "1..5")

    def test_force_overwrites_an_existing_epitope(self):
        run = self._make_run(self._patch(10, 17),
                             metadata={"Hotspot residues": "1..5",
                                       "Binding patch residues": 5})
        self._call("backfill_run_metadata", source="constraints", force=True)
        run.refresh_from_db()
        self.assertEqual(run.metadata["Hotspot residues"], "10..17")

    def test_constraints_still_fill_a_missing_size_for_a_recorded_epitope(self):
        """Whole-PrEST runs record the epitope but not its size, which is why
        half the runs index shows a blank residue count."""
        run = self._make_run(self._patch(10, 17),
                             metadata={"Hotspot residues": "10-95"})
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Hotspot residues"], "10-95")
        self.assertEqual(run.metadata["Binding patch residues"], 86)

    def test_patch_size_needs_no_structure(self):
        """It derives the count from the epitope string, so it works on a run
        whose target file is long gone."""
        run = self._make_run(self._patch(10, 17),
                             metadata={"Hotspot residues": "656-741"})
        os.remove(os.path.join(self.media, "runs/r1/target.cif"))
        self._call("backfill_run_metadata", source="patch-size")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Binding patch residues"], 86)

    def test_a_target_with_no_constraints_is_left_alone(self):
        run = self._make_run({r: 0 for r in range(1, 60)})
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertNotIn("Hotspot residues", run.metadata)

    def test_a_fully_constrained_target_yields_no_epitope(self):
        """Every residue binding means there is nothing to recover; inventing
        '1..59' from it would manufacture an epitope."""
        run = self._make_run({r: 80 for r in range(1, 60)})
        self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertNotIn("Hotspot residues", run.metadata)

    def test_dry_run_writes_nothing(self):
        run = self._make_run(self._patch(10, 17))
        output = self._call("backfill_run_metadata", source="constraints",
                            dry_run=True)
        run.refresh_from_db()
        self.assertEqual(run.metadata, {})
        self.assertIn("10..17", output)
        self.assertIn("dry run", output)

    def test_a_missing_structure_file_changes_nothing(self):
        run = self._make_run(self._patch(10, 17))
        os.remove(os.path.join(self.media, "runs/r1/target.cif"))
        output = self._call("backfill_run_metadata", source="constraints")
        run.refresh_from_db()
        self.assertEqual(run.metadata, {})
        self.assertIn("missing", output)
        self.assertIn("failed: 1", output)


class RunSelectionTestCase(_RunCommandMixin, TestCase):
    """The selection flags on RunUpdateCommand, shared by every subclass."""

    def test_algorithm_selects_only_matching_runs(self):
        target = self._make_run(self._patch(10, 17))
        other = self._make_run(self._patch(10, 17), algorithm="BlitzGen 1.0.0",
                               folder="r2")
        self._call("backfill_run_metadata", source="constraints",
                   algorithm="F1model_v6_trimmed")
        target.refresh_from_db()
        other.refresh_from_db()
        self.assertIn("Hotspot residues", target.metadata)
        self.assertEqual(other.metadata, {})

    def test_run_selects_by_directory_basename(self):
        first = self._make_run(self._patch(10, 17))
        second = self._make_run(self._patch(20, 27), folder="r2")
        self._call("backfill_run_metadata", source="constraints", run="r2")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.metadata, {})
        self.assertEqual(second.metadata["Hotspot residues"], "20..27")

    def test_protein_selects_by_uniprot(self):
        run = self._make_run(self._patch(10, 17))
        self._call("backfill_run_metadata", source="constraints",
                   protein="q02763")
        run.refresh_from_db()
        self.assertIn("Hotspot residues", run.metadata)

    def test_an_empty_selection_is_an_error_not_a_silent_success(self):
        """Reporting success for a mistyped filter is how a backfill quietly
        does nothing."""
        self._make_run(self._patch(10, 17))
        with self.assertRaises(CommandError):
            self._call("backfill_run_metadata", source="constraints",
                       algorithm="does-not-exist")


class RelabelRunsTestCase(_RunCommandMixin, TestCase):

    def test_relabel_preserves_the_old_value(self):
        """F1model_v6_trimmed is a checkpoint, not a method, and it is the only
        record of which weights produced those designs."""
        run = self._make_run(self._patch(10, 17))
        self._call("relabel_runs", algorithm="F1model_v6_trimmed",
                   set=["algorithm", "BoltzGen v1.0"],
                   keep_as="Model checkpoint")
        run.refresh_from_db()
        self.assertEqual(run.algorithm, "BoltzGen v1.0")
        self.assertEqual(run.metadata["Model checkpoint"], "F1model_v6_trimmed")

    def test_an_existing_keep_as_key_is_not_overwritten(self):
        run = self._make_run(self._patch(10, 17),
                             metadata={"Model checkpoint": "something_real"})
        self._call("relabel_runs", set=["algorithm", "BoltzGen v1.0"],
                   keep_as="Model checkpoint")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Model checkpoint"], "something_real")

    def test_relabel_without_keep_as_just_sets_the_field(self):
        run = self._make_run(self._patch(10, 17))
        self._call("relabel_runs", set=["algorithm", "BoltzGen v1.0"])
        run.refresh_from_db()
        self.assertEqual(run.algorithm, "BoltzGen v1.0")
        self.assertEqual(run.metadata, {})

    def test_a_field_outside_the_allow_list_is_refused(self):
        """run_dir is unique and anchors the importer; protein moves the run to
        another page. Neither is a label."""
        run = self._make_run(self._patch(10, 17))
        output = self._call("relabel_runs", set=["run_dir", "anything"])
        run.refresh_from_db()
        self.assertEqual(run.run_dir, "runs/r1")
        self.assertIn("not an editable field", output)

    def test_dry_run_writes_nothing(self):
        run = self._make_run(self._patch(10, 17))
        self._call("relabel_runs", set=["algorithm", "BoltzGen v1.0"],
                   dry_run=True)
        run.refresh_from_db()
        self.assertEqual(run.algorithm, "F1model_v6_trimmed")


class CheckRunsTestCase(_RunCommandMixin, TestCase):
    """Data-quality reporting. Nothing here deletes or hides a run."""

    def test_a_collapsed_crop_is_reported(self):
        """Production runs 205, 206 and 211: RPLQ, PPKCP, RKPPPPPLLSPP cropped
        out of proteins of 136, 110 and 127 residues."""
        self._make_run({1: 80, 2: 80, 3: 80, 4: 80}, target_sequence="RPLQ")
        output = self._call("check_runs", check=["crop"])
        self.assertIn("4 residues", output)
        self.assertIn("RPLQ", output)
        self.assertIn("1124-residue protein", output)
        self.assertIn("runs with problems: 1", output)

    def test_reporting_does_not_write(self):
        run = self._make_run({1: 80, 2: 80, 3: 80, 4: 80})
        self._call("check_runs")
        run.refresh_from_db()
        self.assertNotIn("Data quality", run.metadata)

    def test_record_writes_the_finding(self):
        run = self._make_run({1: 80, 2: 80, 3: 80, 4: 80}, target_sequence="RPLQ")
        self._call("check_runs", check=["crop"], record=True)
        run.refresh_from_db()
        self.assertIn("crop collapsed", run.metadata["Data quality"])

    def test_a_fully_constrained_target_is_reported(self):
        self._make_run({r: 80 for r in range(1, 60)})
        output = self._call("check_runs", check=["no-epitope"])
        self.assertIn("marked binding", output)

    def test_an_epitope_past_the_end_of_the_protein_is_reported(self):
        """Cropped targets keep the full protein's numbering, so this means the
        run is on the wrong protein or was reindexed."""
        self._make_run(self._patch(10, 17),
                       metadata={"Hotspot residues": "2000..2010"})
        output = self._call("check_runs", check=["epitope-range"])
        self.assertIn("outside the 1124-residue", output)

    def test_an_epitope_inside_the_protein_is_not_reported(self):
        self._make_run(self._patch(10, 17),
                       metadata={"Hotspot residues": "10..17"})
        output = self._call("check_runs", check=["epitope-range"])
        self.assertIn("runs with problems: 0", output)

    def test_a_run_with_no_binders_is_reported(self):
        self._make_run(self._patch(10, 17))
        output = self._call("check_runs", check=["empty"])
        self.assertIn("no binders", output)

    def test_a_sequence_disagreeing_with_the_structure_is_reported(self):
        """Hover-linking between the sequence panel and the 3D view indexes
        both by residue number, so a mismatch misaligns them."""
        self._make_run(self._patch(10, 17), target_sequence="SHORT")
        output = self._call("check_runs", check=["sequence"])
        self.assertIn("target_sequence is 5 residues", output)

    def test_a_clean_run_reports_nothing(self):
        run = self._make_run(self._patch(10, 17),
                             target_sequence="A" * 59,
                             metadata={"Hotspot residues": "10..17"})
        # With a binder, because a run without one is itself a finding.
        Binder.objects.create(run=run, binder_sequence="MKV")
        output = self._call("check_runs")
        self.assertIn("runs with problems: 0", output)


class ImportRunConstraintsTestCase(TestCase):
    """import_run derives the epitope while it already has the file open.

    This is why the 66 pre-meta.json runs needed a backfill at all: the
    structure was read for its sequence and nothing looked at the B-factors.
    """

    def test_a_run_whose_meta_json_omits_the_epitope_still_gets_one(self):
        from binderbase.management.commands.import_run import (
            _fill_constraints_from_structure,
        )
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "t.cif")
        _write_cif(path, {r: (80 if 10 <= r <= 17 else 0) for r in range(1, 60)})
        metadata = {}
        _fill_constraints_from_structure(metadata, path)
        self.assertEqual(metadata["Hotspot residues"], "10..17")
        self.assertEqual(metadata["Binding patch residues"], 8)
        self.assertIn("during import", metadata["Hotspot source"])

    def test_a_recorded_epitope_is_authoritative(self):
        from binderbase.management.commands.import_run import (
            _fill_constraints_from_structure,
        )
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "t.cif")
        _write_cif(path, {r: (80 if 10 <= r <= 17 else 0) for r in range(1, 60)})
        metadata = {"Hotspot residues": "1..5"}
        _fill_constraints_from_structure(metadata, path)
        self.assertEqual(metadata["Hotspot residues"], "1..5")


# ---------------------------------------------------------------------------
# Run accessions
# ---------------------------------------------------------------------------

class AccessionTestCase(TestCase):
    """<UniProt>-R<ordinal>, assigned once and never reused."""

    def test_format_and_parse_are_inverses(self):
        self.assertEqual(accessions.format_run_code("Q02763", 1), "Q02763-R001")
        self.assertEqual(accessions.format_run_code("Q02763", 42), "Q02763-R042")
        self.assertEqual(accessions.parse_run_code("Q02763-R001"), ("Q02763", 1))

    def test_the_format_widens_rather_than_wrapping(self):
        """Past 999 it stops being text-sortable, which is a smaller problem
        than two runs sharing a code."""
        self.assertEqual(accessions.format_run_code("Q02763", 1000), "Q02763-R1000")
        self.assertEqual(accessions.parse_run_code("Q02763-R1000"), ("Q02763", 1000))

    def test_no_uniprot_id_means_no_code(self):
        """A made-up accession would be worse than none."""
        self.assertIsNone(accessions.format_run_code(None, 1))
        self.assertIsNone(accessions.format_run_code("", 1))

    def test_parse_rejects_things_that_are_not_codes(self):
        for text in ("Q02763", "R001", "", None, "Q02763-R", "Q02763-Rxx"):
            self.assertIsNone(accessions.parse_run_code(text))

    def test_next_ordinal_takes_the_maximum_not_the_count(self):
        """Deleting a run must not make the next import reuse its code. A gap
        is correct and means a run was recorded and later removed."""
        self.assertEqual(accessions.next_ordinal([]), 1)
        self.assertEqual(accessions.next_ordinal(["Q1-R001", "Q1-R002"]), 3)
        self.assertEqual(accessions.next_ordinal(["Q1-R001", "Q1-R007"]), 8)
        self.assertEqual(accessions.next_ordinal(["junk", None, "Q1-R003"]), 4)


class RunCodeAssignmentTestCase(_RunCommandMixin, TestCase):

    def test_the_backfill_numbers_chronologically(self):
        """For the existing corpus only. After this pass codes come from
        import_run and ordering never enters into it again."""
        from django.utils import timezone as tz
        import datetime
        later = self._make_run(self._patch(10, 17), folder="r2")
        later.run_datetime = tz.make_aware(datetime.datetime(2026, 10, 29))
        later.save()
        earlier = self._make_run(self._patch(10, 17), folder="r1")
        earlier.run_datetime = tz.make_aware(datetime.datetime(2026, 10, 23))
        earlier.save()

        self._call("backfill_run_metadata", source="run-code")
        earlier.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual(earlier.run_code, "Q02763-R001")
        self.assertEqual(later.run_code, "Q02763-R002")

    def test_an_assigned_code_is_never_changed(self):
        run = self._make_run(self._patch(10, 17))
        run.run_code = "Q02763-R007"
        run.save()
        self._call("backfill_run_metadata", source="run-code")
        run.refresh_from_db()
        self.assertEqual(run.run_code, "Q02763-R007")

    def test_a_new_code_does_not_reuse_a_gap(self):
        """R001 deleted must not be handed to the next run, or a published
        accession comes to name a different run."""
        existing = self._make_run(self._patch(10, 17))
        existing.run_code = "Q02763-R003"
        existing.save()
        fresh = self._make_run(self._patch(10, 17), folder="r2")
        self._call("backfill_run_metadata", source="run-code")
        fresh.refresh_from_db()
        self.assertEqual(fresh.run_code, "Q02763-R004")

    def test_a_protein_without_a_uniprot_id_gets_no_code(self):
        bare = Protein.objects.create(gene_name="MYSTERY", sequence="AAA")
        run = BinderRun.objects.create(protein=bare, run_dir="runs/x")
        output = self._call("backfill_run_metadata", source="run-code")
        run.refresh_from_db()
        self.assertIsNone(run.run_code)
        self.assertIn("no UniProt ID", output)

    def test_the_accession_reaches_the_runs_index_and_the_csv(self):
        run = self._make_run(self._patch(10, 17))
        self._call("backfill_run_metadata", source="run-code")
        run.refresh_from_db()
        row = Client().get("/api/runs").json()["items"][0]
        self.assertEqual(row["run_code"], "Q02763-R001")
        text = Client().get("/api/runs.csv").getvalue().decode()
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(dict(zip(rows[0], rows[1]))["run_code"], "Q02763-R001")

    def test_two_runs_imported_in_one_pass_do_not_collide(self):
        """next_run_code reads stored codes, so the second sees the first."""
        first = self._make_run(self._patch(10, 17))
        first.run_code = accessions.next_run_code(BinderRun, "Q02763")
        first.save()
        second = self._make_run(self._patch(10, 17), folder="r2")
        second.run_code = accessions.next_run_code(BinderRun, "Q02763")
        second.save()
        self.assertEqual(first.run_code, "Q02763-R001")
        self.assertEqual(second.run_code, "Q02763-R002")


# ---------------------------------------------------------------------------
# Target rollups on /api/proteins
# ---------------------------------------------------------------------------

class ProteinRollupTestCase(TestCase):
    """Per-protein aggregates across every run against it.

    The protein -> run -> binder join fans out to one row per binder, which is
    the trap these exist to pin: without distinct=True the run count comes back
    multiplied by the design count.
    """

    def setUp(self):
        self.protein = Protein.objects.create(
            uniprot_id="P15692", gene_name="VEGFA", sequence="A" * 232, length=232)
        self.run_a = BinderRun.objects.create(
            protein=self.protein, run_dir="runs/a", run_code="P15692-R001")
        self.run_b = BinderRun.objects.create(
            protein=self.protein, run_dir="runs/b", run_code="P15692-R002")
        # run_a: 3 designs, 2 placed under 2 A. run_b: 2 designs, 0 placed.
        for rmsd, iptm in ((0.5, 0.80), (1.2, 0.70), (9.0, 0.30)):
            Binder.objects.create(
                run=self.run_a, binder_sequence="AAA",
                bb_target_aligned_rmsd_design=rmsd, design_to_target_iptm=iptm)
        for rmsd, iptm in ((5.0, 0.44), (7.5, 0.55)):
            Binder.objects.create(
                run=self.run_b, binder_sequence="CCC",
                bb_target_aligned_rmsd_design=rmsd, design_to_target_iptm=iptm)

    def _row(self, **params):
        rows = Client().get("/api/proteins", params).json()
        return next(r for r in rows if r["uniprot_id"] == "P15692")

    def test_run_count_is_not_multiplied_by_the_design_count(self):
        """Two runs and five designs. Without distinct=True this reads 5."""
        self.assertEqual(self._row()["run_count"], 2)

    def test_designs_counts_every_binder_across_every_run(self):
        self.assertEqual(self._row()["designs"], 5)

    def test_placement_hits_and_rate_pool_across_runs(self):
        """Pooled, not a mean of per-run rates: a run of 3 and a run of 2 must
        not weigh the same."""
        row = self._row()
        self.assertEqual(row["placement_hits"], 2)
        self.assertAlmostEqual(row["placement_rate"], 0.4)

    def test_best_values_are_the_best_across_every_run(self):
        row = self._row()
        self.assertAlmostEqual(row["best_placement"], 0.5)
        self.assertAlmostEqual(row["best_iptm"], 0.80)

    def test_the_threshold_is_tunable_and_changes_the_rate(self):
        # 0.5, 1.2 and 5.0 are under 6.0; 7.5 and 9.0 are not.
        row = self._row(placement_threshold=6.0)
        self.assertEqual(row["placement_hits"], 3)
        self.assertAlmostEqual(row["placement_rate"], 0.6)

    def test_a_protein_with_no_runs_reports_zeros_not_nulls(self):
        """The column has to render; a null would print as a blank cell that
        reads like missing data rather than 'nothing was tried'."""
        Protein.objects.create(uniprot_id="Q00000", sequence="AAA")
        rows = Client().get("/api/proteins").json()
        bare = next(r for r in rows if r["uniprot_id"] == "Q00000")
        self.assertEqual(bare["run_count"], 0)
        self.assertEqual(bare["designs"], 0)
        self.assertEqual(bare["placement_hits"], 0)
        self.assertEqual(bare["placement_rate"], 0.0)
        self.assertIsNone(bare["best_placement"])

    def test_a_run_with_no_binders_still_counts_as_a_run(self):
        BinderRun.objects.create(
            protein=self.protein, run_dir="runs/c", run_code="P15692-R003")
        row = self._row()
        self.assertEqual(row["run_count"], 3)
        self.assertEqual(row["designs"], 5)

    def test_the_rollup_agrees_with_the_runs_index_for_the_same_protein(self):
        """Two endpoints, two aggregates, one truth. They must not drift."""
        row = self._row()
        runs = [r for r in Client().get("/api/runs").json()["items"]
                if r["uniprot_id"] == "P15692"]
        self.assertEqual(row["run_count"], len(runs))
        self.assertEqual(row["designs"], sum(r["designs"] for r in runs))
        self.assertEqual(row["placement_hits"],
                         sum(r["placement_hits"] for r in runs))
        self.assertAlmostEqual(row["best_placement"],
                               min(r["best_placement"] for r in runs))

    def test_payload_shape_is_the_frontend_contract(self):
        """Protein in binder_frontend/src/types/index.ts is written against
        these keys; a rename arrives on the client as undefined."""
        self.assertEqual(
            set(self._row()),
            {"id", "uniprot_id", "gene_name", "protein_name", "organism",
             "length", "biological_function", "cif_path", "pae_json_path",
             "run_count", "designs", "placement_hits", "placement_rate",
             "best_iptm", "best_placement"})


class ResidueMappingTestCase(TestCase):
    """Locating a target crop inside its parent protein.

    Pure functions, no database: this is the one place that decides whether a
    run's structure and its protein's PAE share a coordinate system.
    """

    # TAL1's bHLH domain, as the real run 243 carries it: residues 181..250 of
    # P17542, renumbered 6..75 by the crop.
    TAL1 = ("RRIFTNSRERWRQQNVNGAFAELRKLIPTHPPDKKLSKNEILRLAMKYINFLAKLLNDQEEEGTQRAK")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _cif(self, numbering, residues, name="t.cif"):
        return _crop_cif(os.path.join(self.tmp, name), numbering, residues)

    def test_a_crop_that_kept_the_parents_numbering_has_no_offset(self):
        protein = "MKVLAAGIVGTWQNDEYFRS"
        path = self._cif(range(6, 13), protein[5:12])
        self.assertEqual(structure.find_offset(
            structure.residue_identities(path), protein), 0)

    def test_a_renumbered_crop_reports_where_it_came_from(self):
        """The reported bug. TAL1's crop is numbered from 6, so the epitope
        band was drawn over the protein's N-terminus instead of the bHLH
        domain 175 residues later."""
        protein = "M" * 180 + self.TAL1 + "G" * 83   # P17542 is 331 aa
        path = self._cif(range(6, 6 + len(self.TAL1)), self.TAL1)
        self.assertEqual(structure.find_offset(
            structure.residue_identities(path), protein), 175)

    def test_a_discontiguous_crop_is_located_by_identity_not_substring(self):
        """TEK's target drops two internal loops, so its sequence appears
        nowhere in TEK. A substring search finds nothing; matching residue by
        residue against the numbering finds it exactly."""
        protein = "MKVLAAGIVGTWQNDEYFRSPHCTM"
        numbering = [3, 4, 5, 9, 10, 11, 20, 21]
        kept = "".join(protein[r - 1] for r in numbering)
        self.assertNotIn(kept, protein)
        path = self._cif(numbering, kept)
        mapping = structure.residue_mapping(path, protein)
        self.assertEqual(mapping["offset"], 0)
        self.assertEqual(mapping["residues"], numbering)

    def test_the_map_is_the_structures_own_numbering_in_order(self):
        """What the viewers index with: the nth residue of target_sequence is
        the nth number here, gaps included. Kept in auth_seq_id rather than
        converted, because that is the frame the epitope is written in."""
        protein = "MKVLAAGIVGTWQNDEYFRSPHCTM"
        numbering = [1, 2, 3, 7, 8]
        kept = "".join(protein[r - 1] for r in numbering)
        path = self._cif([r + 100 for r in numbering], kept)
        mapping = structure.residue_mapping(path, protein)
        self.assertEqual(mapping["offset"], -100)
        self.assertEqual(mapping["residues"], [101, 102, 103, 107, 108])
        self.assertEqual(len(mapping["residues"]),
                         len(structure.residue_identities(path)))

    def test_an_ambiguous_crop_is_refused_rather_than_guessed(self):
        """Run 206's target is PPKCP, five residues of a proline-rich protein.
        It fits in several places, and a map that picks one draws a confident
        band on residues the design never saw."""
        protein = "AAGPPKCPAAGPPKCPAAG"
        path = self._cif(range(1, 6), "PPKCP")
        self.assertIsNone(structure.find_offset(
            structure.residue_identities(path), protein))
        # The numbering still comes back -- only the placement is refused.
        self.assertEqual(structure.residue_mapping(path, protein),
                         {"residues": [1, 2, 3, 4, 5], "offset": None})

    def test_a_crop_from_a_different_protein_does_not_align(self):
        path = self._cif(range(1, 6), "WWWWW")
        self.assertIsNone(
            structure.residue_mapping(path, "MKVLAAGIVGT")["offset"])

    def test_a_crop_running_past_the_end_of_the_protein_does_not_align(self):
        path = self._cif(range(1, 6), "MKVLA")
        self.assertIsNone(structure.residue_mapping(path, "MKV")["offset"])

    def test_the_numbering_is_recorded_without_a_protein_to_place_it_in(self):
        """The two halves fail separately: a run that cannot be located in its
        protein still links its structure to its sequence."""
        path = self._cif([5, 6, 9], "MKV")
        self.assertEqual(structure.residue_mapping(path, ""),
                         {"residues": [5, 6, 9], "offset": None})

    def test_a_structure_with_no_residues_has_no_mapping_at_all(self):
        path = os.path.join(self.tmp, "empty.cif")
        _write_cif(path, {})
        self.assertIsNone(structure.residue_mapping(path, "MKV"))

    def test_an_unknown_residue_fails_closed(self):
        """Modified residues read as X, which matches nothing -- better than
        treating them as a wildcard that aligns anywhere."""
        path = os.path.join(self.tmp, "x.cif")
        _write_cif(path, {1: 0, 2: 0, 3: 0},
                   comp_by_residue={1: "MET", 2: "SEP", 3: "VAL"})
        self.assertEqual(structure.residue_identities(path),
                         [(1, "M"), (2, "X"), (3, "V")])
        self.assertIsNone(structure.residue_mapping(path, "MKV")["offset"])

    def test_an_empty_structure_is_not_a_match_at_offset_zero(self):
        self.assertIsNone(structure.find_offset([], "MKV"))
        self.assertIsNone(structure.find_offset([(1, "M")], ""))


class ResidueMapBackfillTestCase(_RunCommandMixin, TestCase):
    """backfill_run_metadata --source residue-map."""

    PROTEIN = "MKVLAAGIVGTWQNDEYFRSPHCTMKLDEWAFGH"

    def setUp(self):
        super().setUp()
        self.protein.sequence = self.PROTEIN
        self.protein.length = len(self.PROTEIN)
        self.protein.save()

    def _run_with_crop(self, numbering, folder="r1"):
        os.makedirs(os.path.join(self.media, "runs", folder), exist_ok=True)
        rel = f"runs/{folder}/target.cif"
        kept = "".join(self.PROTEIN[r - 1] for r in numbering)
        _crop_cif(os.path.join(self.media, rel), numbering, kept)
        return BinderRun.objects.create(
            protein=self.protein, algorithm="BoltzGen v1.0",
            run_dir=f"runs/{folder}", cif_path=rel, metadata={})

    def test_it_records_the_structures_numbering_and_its_offset(self):
        run = self._run_with_crop([11, 12, 13, 14, 15])
        self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "11..15")
        self.assertEqual(run.metadata["Residue offset"], 0)

    def test_a_renumbered_crop_records_its_offset(self):
        """The offset is what converts the auth-numbered epitope ranges, so a
        run that reports one is a run whose PAE band moves."""
        run = self._run_with_crop([11, 12, 13, 14, 15])
        # Rewrite the same five residues numbered from 1, as a crop that
        # reindexed would be.
        _crop_cif(os.path.join(self.media, "runs", "r1", "target.cif"),
                  range(1, 6), self.PROTEIN[10:15])
        self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        # The structure says 1..5; the offset is what puts it at 11..15.
        self.assertEqual(run.metadata["Target residues"], "1..5")
        self.assertEqual(run.metadata["Residue offset"], 10)

    def test_a_discontiguous_crop_keeps_its_gaps(self):
        run = self._run_with_crop([3, 4, 5, 20, 21])
        self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "3..5,20..21")

    def test_an_unalignable_crop_keeps_its_numbering_and_loses_only_the_offset(self):
        """The halves fail separately. Recording the numbering is what keeps
        the structure and the sequence linked; omitting the offset is what
        leaves the PAE unmarked instead of marked wrongly."""
        run = self._run_with_crop([11, 12, 13, 14, 15])
        _crop_cif(os.path.join(self.media, "runs", "r1", "target.cif"),
                  range(1, 6), "WWWWW")
        out = self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "1..5")
        self.assertNotIn("Residue offset", run.metadata)
        self.assertIn("does not align", out)

    def test_an_unalignable_crop_already_recorded_is_skipped_with_its_reason(self):
        run = self._run_with_crop([11, 12, 13, 14, 15])
        _crop_cif(os.path.join(self.media, "runs", "r1", "target.cif"),
                  range(1, 6), "WWWWW")
        self._call("backfill_run_metadata", source="residue-map")
        out = self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "1..5")
        self.assertIn("does not align", out)

    def test_a_protein_without_a_sequence_still_gets_its_numbering(self):
        self.protein.sequence = ""
        self.protein.save()
        run = self._run_with_crop([11, 12, 13])
        self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "11..13")
        self.assertNotIn("Residue offset", run.metadata)

    def test_an_existing_map_is_kept(self):
        run = self._run_with_crop([11, 12, 13, 14, 15])
        run.metadata = {"Target residues": "1..5", "Residue offset": 7}
        run.save()
        self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "1..5")
        self.assertEqual(run.metadata["Residue offset"], 7)

    def test_force_replaces_it(self):
        run = self._run_with_crop([11, 12, 13, 14, 15])
        run.metadata = {"Target residues": "1..5", "Residue offset": 7}
        run.save()
        self._call("backfill_run_metadata", source="residue-map", force=True)
        run.refresh_from_db()
        self.assertEqual(run.metadata["Target residues"], "11..15")
        self.assertEqual(run.metadata["Residue offset"], 0)

    def test_a_half_recorded_map_is_completed_without_force(self):
        """A run backfilled while its protein had no sequence must pick up its
        offset on the next pass, not be skipped as already done."""
        run = self._run_with_crop([11, 12, 13, 14, 15])
        run.metadata = {"Target residues": "11..15"}
        run.save()
        self._call("backfill_run_metadata", source="residue-map")
        run.refresh_from_db()
        self.assertEqual(run.metadata["Residue offset"], 0)

    def test_dry_run_writes_nothing(self):
        run = self._run_with_crop([11, 12, 13, 14, 15])
        self._call("backfill_run_metadata", source="residue-map", dry_run=True)
        run.refresh_from_db()
        self.assertNotIn("Target residues", run.metadata)

    def test_the_summary_endpoint_exposes_the_map(self):
        """The viewers cannot index the PAE without it, so the contract is
        part of the fix rather than incidental to it."""
        run = self._run_with_crop([11, 12, 13, 14, 15])
        self._call("backfill_run_metadata", source="residue-map")
        target = Client().get(f"/api/runs/{run.id}/summary").json()["target"]
        self.assertEqual(target["residues"], "11..15")
        self.assertEqual(target["residue_offset"], 0)

    def test_the_summary_reports_absence_rather_than_omitting_the_keys(self):
        run = self._run_with_crop([11, 12, 13])
        target = Client().get(f"/api/runs/{run.id}/summary").json()["target"]
        self.assertIsNone(target["residues"])
        self.assertIsNone(target["residue_offset"])


# ---------------------------------------------------------------------------
# BinaryCIF conversion
# ---------------------------------------------------------------------------

import numpy as np                                             # noqa: E402
import biotite.structure.io.pdbx as pdbx                       # noqa: E402

from binderbase import bcif as bcif_module                      # noqa: E402

# Two atoms, and the only part that matters is the value position: label_alt_id
# is '.', pdbx_PDB_ins_code and pdbx_formal_charge are '?'. Those are mmCIF's
# null tokens, not one-character strings.
_MINIMAL_CIF = """data_model
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_alt_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_entity_id
_atom_site.label_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
_atom_site.B_iso_or_equiv
_atom_site.pdbx_formal_charge
_atom_site.auth_seq_id
_atom_site.auth_asym_id
_atom_site.pdbx_PDB_model_num
ATOM 1 N N . GLU A 1 1 ? 1.000 2.000 3.000 1.00 60.33 ? 1 A 1
ATOM 2 C CA . GLU A 1 1 ? 4.500 5.250 6.125 1.00 61.05 ? 1 A 1
#
"""


class BcifConversionTestCase(TestCase):
    """mmCIF's '.' and '?' are nulls, and BinaryCIF carries them in a mask.

    Writing them through as string data makes each one a PRESENT value whose
    content happens to be a dot. That shipped in v1.9.0 and broke pLDDT
    colouring on every converted design: Mol* builds its residue index from
    atom_site, so an ins code of "?" rather than an absent value made
    quality-assessment's residue lookup miss every row, and the pLDDT theme
    fell back to B_iso_or_equiv -- which BoltzGen writes on a 0-1 scale, so
    everything landed in the "very low" band.

    Coordinates were untouched throughout, which is exactly why a round-trip
    check on coordinates alone did not catch it.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="binderbase-bcif-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.src = os.path.join(self.dir, "rank1_design.cif")
        with open(self.src, "w") as fh:
            fh.write(_MINIMAL_CIF)
        self.dest = os.path.join(self.dir, "rank1_design.bcif")

    def _masks(self, path):
        block = pdbx.BinaryCIFFile.read(path).block
        return {
            name: (None if col.mask is None else col.mask.array.tolist())
            for name, col in block["atom_site"].items()
        }

    def test_null_tokens_become_a_mask(self):
        bcif_module.convert(self.src, self.dest)
        masks = self._masks(self.dest)
        # 1 == INAPPLICABLE ('.'), 2 == MISSING ('?')
        self.assertEqual(masks["label_alt_id"], [1, 1])
        self.assertEqual(masks["pdbx_PDB_ins_code"], [2, 2])
        self.assertEqual(masks["pdbx_formal_charge"], [2, 2])

    def test_present_columns_carry_no_mask(self):
        bcif_module.convert(self.src, self.dest)
        masks = self._masks(self.dest)
        for column in ("Cartn_x", "label_comp_id", "label_asym_id"):
            self.assertIsNone(masks[column], f"{column} gained a spurious mask")

    def test_null_tokens_are_not_left_in_the_data(self):
        """The mask is the answer; the placeholder must never be a '.' or '?'
        that a reader could mistake for a value."""
        bcif_module.convert(self.src, self.dest)
        block = pdbx.BinaryCIFFile.read(self.dest).block
        for name, column in block["atom_site"].items():
            if column.mask is None:
                continue
            array = column.data.array
            if array.dtype.kind in "US":
                self.assertNotIn(".", array.tolist(), f"{name} kept a literal dot")
                self.assertNotIn("?", array.tolist(), f"{name} kept a literal ?")

    def test_coordinates_round_trip(self):
        delta = bcif_module.convert(self.src, self.dest)
        self.assertLess(delta, bcif_module.DEFAULT_TOLERANCE)

    def test_repair_rebuilds_masks_a_broken_file_lost(self):
        """The v1.9.0 recovery path, for a run whose text CIFs are gone."""
        cif = pdbx.CIFFile.read(self.src)
        broken = pdbx.BinaryCIFFile()
        for block_name, block in cif.items():
            out = pdbx.BinaryCIFBlock()
            for cat_name, category in block.items():
                out[cat_name] = pdbx.BinaryCIFCategory(
                    {k: pdbx.BinaryCIFData(c.as_array())
                     for k, c in category.items()})
            broken[block_name] = out
        pdbx.compress(broken).write(self.dest)

        self.assertIsNone(self._masks(self.dest)["pdbx_PDB_ins_code"])
        self.assertGreater(bcif_module.repair(self.dest), 0)
        self.assertEqual(self._masks(self.dest)["pdbx_PDB_ins_code"], [2, 2])
        # Idempotent: a correct file is left alone.
        self.assertEqual(bcif_module.repair(self.dest), 0)

    def test_design_cifs_skips_the_run_root_and_bcif(self):
        run = os.path.join(self.dir, "P1-X-20260101")
        designs = os.path.join(run, "final_ranked_designs")
        os.makedirs(designs)
        for path in (os.path.join(run, "target.cif"),
                     os.path.join(designs, "rank1_d.cif"),
                     os.path.join(designs, "rank2_d.bcif")):
            open(path, "w").write("x")
        found = sorted(os.path.basename(p) for p in bcif_module.design_cifs(run))
        self.assertEqual(found, ["rank1_d.cif"])
        self.assertEqual(
            [os.path.basename(p) for p in bcif_module.design_bcifs(run)],
            ["rank2_d.bcif"])


class BackfillBcifVerifyTestCase(TestCase):
    """--verify has to tell 'the repair never ran' apart from 'the browser is
    showing a cached copy'. It reports and changes nothing."""

    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="binderbase-verify-")
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.run_rel = "runs/P1-X_HPA1-20260101"
        self.designs = os.path.join(self.media, self.run_rel, "final_ranked_designs")
        os.makedirs(self.designs)

        protein = Protein.objects.create(uniprot_id="P1")
        self.run = BinderRun.objects.create(protein=protein, run_dir=self.run_rel)

        self.src = os.path.join(self.media, "src.cif")
        with open(self.src, "w") as fh:
            fh.write(_MINIMAL_CIF)

    def _write(self, name, broken):
        dest = os.path.join(self.designs, name)
        if broken:
            cif = pdbx.CIFFile.read(self.src)
            out = pdbx.BinaryCIFFile()
            for bn, block in cif.items():
                ob = pdbx.BinaryCIFBlock()
                for cn, cat in block.items():
                    ob[cn] = pdbx.BinaryCIFCategory(
                        {k: pdbx.BinaryCIFData(c.as_array()) for k, c in cat.items()})
                out[bn] = ob
            pdbx.compress(out).write(dest)
        else:
            bcif_module.convert(self.src, dest)
        return dest

    def _verify(self):
        out = StringIO()
        with override_settings(MEDIA_ROOT=self.media):
            call_command("backfill_bcif", "--verify", stdout=out)
        return out.getvalue()

    def test_reports_broken_files(self):
        self._write("rank1_a.bcif", broken=True)
        self._write("rank2_b.bcif", broken=False)
        report = self._verify()
        self.assertIn("2 converted structure(s); 1 still broken", report)
        self.assertNotIn("Files on disk are correct", report)

    def test_clean_run_points_at_the_cache(self):
        self._write("rank1_a.bcif", broken=False)
        report = self._verify()
        self.assertIn("1 converted structure(s); 0 still broken", report)
        self.assertIn("CACHED", report)

    def test_counts_surviving_text_cifs(self):
        self._write("rank1_a.bcif", broken=False)
        shutil.copy(self.src, os.path.join(self.designs, "rank1_a.cif"))
        self.assertIn("1 still have their text CIF", self._verify())

    def test_changes_nothing(self):
        path = self._write("rank1_a.bcif", broken=True)
        before = (os.path.getmtime(path), os.path.getsize(path))
        self._verify()
        self.assertEqual(before, (os.path.getmtime(path), os.path.getsize(path)))


class BackfillProteinAssetsTestCase(TestCase):
    """The gaps left behind when an asset download fails during an import.

    get_or_create_protein swallows a failed download on purpose, so the only
    record of one is a null column. These cover the three states that produces
    and the one a human would never look for: a column pointing at a file that
    is no longer on disk.
    """

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.protein = Protein.objects.create(
            uniprot_id="O00115", gene_name="DNASE2", sequence="MKV",
            pae_json_path="proteins/O00115/pae.json",
        )

    def _asset(self, name, body="stub"):
        path = os.path.join(self.media, "proteins", "O00115", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(body)
        return path

    def _run(self, **kwargs):
        def fake_download(url, dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w") as fh:
                fh.write("downloaded")

        out = io.StringIO()
        patches = [
            mock.patch("binderbase.management.commands.backfill_protein_assets._fetch_alphafold",
                       return_value=dict(FAKE_ALPHAFOLD)),
            mock.patch("binderbase.management.commands.backfill_protein_assets._fetch_biological_function",
                       return_value="Degrades DNA."),
            mock.patch("binderbase.management.commands.backfill_protein_assets._download_file",
                       side_effect=fake_download),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with override_settings(MEDIA_ROOT=self.media):
            call_command("backfill_protein_assets", stdout=out, delay=0, **kwargs)
        self.protein.refresh_from_db()
        return out.getvalue()

    def test_fetches_only_what_is_missing(self):
        self._asset("pae.json")
        self._run()
        self.assertEqual(self.protein.cif_path.name, "proteins/O00115/model.cif")
        self.assertEqual(self.protein.biological_function, "Degrades DNA.")
        # The PAE was already recorded and present, so it is left alone.
        with open(os.path.join(self.media, "proteins", "O00115", "pae.json")) as fh:
            self.assertEqual(fh.read(), "stub")

    def test_dry_run_writes_nothing(self):
        self._asset("pae.json")
        output = self._run(dry_run=True)
        self.assertIn("would fetch", output)
        self.assertFalse(self.protein.cif_path)
        self.assertIsNone(self.protein.biological_function)
        self.assertFalse(os.path.exists(os.path.join(self.media, "proteins", "O00115", "model.cif")))

    def test_a_column_pointing_at_a_missing_file_is_a_gap(self):
        # pae_json_path is set but nothing is on disk: the page would render a
        # viewer that 404s, which is worse than an absent panel.
        output = self._run(what="pae")
        self.assertIn("pae", output)
        with open(os.path.join(self.media, "proteins", "O00115", "pae.json")) as fh:
            self.assertEqual(fh.read(), "downloaded")

    def test_a_file_already_on_disk_is_repointed_without_fetching(self):
        self._asset("model.cif")
        self._asset("pae.json")
        with mock.patch(
            "binderbase.management.commands.backfill_protein_assets._fetch_alphafold",
            side_effect=AssertionError("must not hit the network"),
        ):
            with override_settings(MEDIA_ROOT=self.media):
                call_command("backfill_protein_assets", what="cif", delay=0, stdout=io.StringIO())
        self.protein.refresh_from_db()
        self.assertEqual(self.protein.cif_path.name, "proteins/O00115/model.cif")


class AlphaFoldRetryTests(TestCase):
    """The EBI lookup retries transient failures and gives up on real ones.

    These exercise _fetch_alphafold directly rather than through the command,
    because the command-level tests patch it out wholesale.
    """

    def setUp(self):
        # Never actually sleep: the backoff is 1+3+9s and this runs in CI.
        p = mock.patch("binderbase.management.commands.import_run.time.sleep")
        self.sleep = p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _ok_response():
        payload = json.dumps([{
            "sequence": "MKV",
            "gene": "FOO",
            "uniprotDescription": "Foo protein",
            "organismScientificName": "Homo sapiens",
            "cifUrl": "https://example.invalid/model.cif",
            "paeDocUrl": "https://example.invalid/pae.json",
        }]).encode()
        resp = mock.MagicMock()
        resp.read.return_value = payload
        resp.__enter__ = lambda self: self
        resp.__exit__ = lambda self, *a: False
        return resp

    def test_transient_dns_failure_is_retried_then_succeeds(self):
        """The exact failure seen in production: Errno -2, then recovery."""
        dns = urllib.error.URLError(OSError(-2, "Name or service not known"))
        with mock.patch(
            "binderbase.management.commands.import_run.urllib.request.urlopen",
            side_effect=[dns, dns, self._ok_response()],
        ) as urlopen:
            data = import_run_module._fetch_alphafold("Q53RT3")

        self.assertEqual(data["gene_name"], "FOO")
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 3])

    def test_exhausted_retries_raise_the_narrow_type(self):
        dns = urllib.error.URLError(OSError(-2, "Name or service not known"))
        with mock.patch(
            "binderbase.management.commands.import_run.urllib.request.urlopen",
            side_effect=dns,
        ) as urlopen:
            with self.assertRaises(import_run_module.AlphaFoldUnavailable) as ctx:
                import_run_module._fetch_alphafold("Q53RT3")

        self.assertEqual(urlopen.call_count, import_run_module.ALPHAFOLD_ATTEMPTS)
        self.assertIn("after 4 attempts", str(ctx.exception))

    def test_alphafold_unavailable_is_still_a_command_error(self):
        """Callers that do not opt in keep the old abort behaviour."""
        self.assertTrue(
            issubclass(import_run_module.AlphaFoldUnavailable, CommandError)
        )

    def test_404_is_not_retried(self):
        """A missing accession is a fact, not a network blip."""
        missing = urllib.error.HTTPError(
            "https://example.invalid", 404, "Not Found", {}, None
        )
        with mock.patch(
            "binderbase.management.commands.import_run.urllib.request.urlopen",
            side_effect=missing,
        ) as urlopen:
            with self.assertRaises(CommandError) as ctx:
                import_run_module._fetch_alphafold("Q00000")

        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(self.sleep.call_count, 0)
        self.assertNotIsInstance(
            ctx.exception, import_run_module.AlphaFoldUnavailable
        )

    def test_503_is_retried(self):
        """A server-side blip is transient."""
        down = urllib.error.HTTPError(
            "https://example.invalid", 503, "Service Unavailable", {}, None
        )
        with mock.patch(
            "binderbase.management.commands.import_run.urllib.request.urlopen",
            side_effect=[down, self._ok_response()],
        ) as urlopen:
            data = import_run_module._fetch_alphafold("Q53RT3")

        self.assertEqual(data["length"], 3)
        self.assertEqual(urlopen.call_count, 2)


class AlphaFoldOutageDoesNotAbortBatchTests(TestCase):
    """One unreachable accession must not discard the rest of the import.

    The production failure: importing 1,800 runs, accession Q53RT3 hit
    "[Errno -2] Name or service not known", CommandError propagated out of
    handle(), and every run after it in the scan was never attempted.
    """

    OTHER_UNIPROT = "Q53RT3"
    OTHER_RUN = f"{OTHER_UNIPROT}-NEURL1_HPA044204-20261021"

    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="binderbase-outage-")
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)

        def fake_download(url, dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w") as fh:
                fh.write("stub")

        p = mock.patch(
            "binderbase.management.commands.import_run._download_file",
            side_effect=fake_download,
        )
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch(
            "binderbase.management.commands.import_run._fetch_biological_function",
            return_value=None,
        )
        p2.start()
        self.addCleanup(p2.stop)

        # Two runs: the good one and the one whose accession is unreachable.
        _write_run(self.media)
        other = _write_run(self.media, name=self.OTHER_RUN)
        with open(os.path.join(other, "meta.json"), "w") as fh:
            fh.write(
                '{"UniProt ID": "%s", "Run date": "2026-10-21",'
                ' "Algorithm": "BlitzGen 1.0.0", "Hardware": "A100",'
                ' "Hotspot residues": "144-205"}' % self.OTHER_UNIPROT
            )

    def _run_import(self):
        def by_accession(uniprot_id):
            if uniprot_id == self.OTHER_UNIPROT:
                raise import_run_module.AlphaFoldUnavailable(
                    f"AlphaFold lookup failed for {uniprot_id} after 4 attempts: "
                    f"<urlopen error [Errno -2] Name or service not known>"
                )
            return dict(FAKE_ALPHAFOLD)

        out = io.StringIO()
        with mock.patch(
            "binderbase.management.commands.import_run._fetch_alphafold",
            side_effect=by_accession,
        ):
            with override_settings(MEDIA_ROOT=self.media):
                call_command("import_run", stdout=out)
        return out.getvalue()

    def test_good_run_still_imports(self):
        """This is the whole point: the batch does not die."""
        output = self._run_import()
        self.assertEqual(BinderRun.objects.count(), 1)
        self.assertEqual(BinderRun.objects.get().protein.uniprot_id, UNIPROT)
        self.assertIn("Imported: 1", output)

    def test_unreachable_run_is_named_as_deferred(self):
        output = self._run_import()
        self.assertIn("deferred", output)
        self.assertIn(self.OTHER_RUN, output)

    def test_deferred_run_writes_nothing(self):
        """Nothing half-written, so the next pass sees a clean absence."""
        self._run_import()
        self.assertFalse(
            Protein.objects.filter(uniprot_id=self.OTHER_UNIPROT).exists()
        )
        self.assertFalse(
            BinderRun.objects.filter(run_dir__contains=self.OTHER_RUN).exists()
        )

    def test_rerun_picks_up_the_deferred_run(self):
        """Re-running once the network is back imports it, as the hint says."""
        self._run_import()
        self.assertEqual(BinderRun.objects.count(), 1)

        out = io.StringIO()
        with mock.patch(
            "binderbase.management.commands.import_run._fetch_alphafold",
            return_value=dict(FAKE_ALPHAFOLD),
        ):
            with override_settings(MEDIA_ROOT=self.media):
                call_command("import_run", stdout=out)

        self.assertEqual(BinderRun.objects.count(), 2)
        self.assertIn("Imported: 1", out.getvalue())
