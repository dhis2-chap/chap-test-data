import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from chap_test_data.cli import app
from chap_test_data import client
from chap_test_data.client import Answer, JobOutcome, Target, matches, stored_dataset
from chap_test_data.export import export
from chap_test_data.files import Expected
from chap_test_data.generate import DatasetSpec, build

runner = CliRunner()


def dataset(tmp_path: Path) -> Path:
    directory = tmp_path / "small"
    build(
        DatasetSpec(name="small", location_count=3, periods=4, period="monthly", columns=3, seed=1, missing=0.2),
        directory,
    )
    return directory


def test_json_columns_holds_every_value_of_the_parquet_file(tmp_path):
    directory = dataset(tmp_path)
    body = json.loads(export(directory, "json-columns")[0].read_text())
    table = pq.read_table(directory / "observations.parquet")
    columns = body["providedDataColumns"]
    assert columns["orgUnit"] == table.column("location").to_pylist()
    assert columns["period"] == table.column("time_period").to_pylist()
    assert columns["values"]["disease_cases"] == table.column("disease_cases").to_pylist()  # nulls stay null
    assert body["name"] == "small" and body["targetColumn"] == "disease_cases"
    assert body["dataSources"] == [
        {"covariate": "disease_cases", "dataElementId": "DeCases0001"},
        {"covariate": "population", "dataElementId": "DePopulat01"},
    ]
    assert len(body["geojson"]["features"]) == 3


def test_json_rows_has_one_object_per_value(tmp_path):
    directory = dataset(tmp_path)
    body = json.loads(export(directory, "json-rows")[0].read_text())
    assert len(body["providedData"]) == 3 * 4 * 3
    assert set(body["providedData"][0]) == {"orgUnit", "period", "featureName", "value"}


def test_csv_puts_time_period_first_and_writes_geojson(tmp_path):
    directory = dataset(tmp_path)
    files = export(directory, "csv", tmp_path / "csv")
    assert [f.name for f in files] == ["observations.csv", "locations.geojson"]
    header = files[0].read_text().splitlines()[0]
    assert header == '"time_period","location","disease_cases","population","rainfall"'


def test_generate_command_writes_the_folder_and_the_formats(tmp_path):
    result = runner.invoke(
        app,
        ["generate", "cli", "--locations", "2", "--periods", "3", "--seed", "42", "--out", str(tmp_path)]
        + ["--format", "csv", "--format", "json-columns"],
    )
    assert result.exit_code == 0, result.output
    assert "(seed 42)" in result.output
    names = {p.name for p in (tmp_path / "cli").iterdir()}
    assert {"observations.parquet", "locations.parquet", "expected.json", "observations.csv"} <= names
    assert "make-dataset.columns.json" in names


def test_generate_command_needs_a_name():
    assert runner.invoke(app, ["generate"]).exit_code != 0


def test_time_checks_command_reports_each_check(tmp_path):
    result = runner.invoke(app, ["time-checks", str(dataset(tmp_path))])
    assert result.exit_code == 0, result.output
    assert "duplicate (location, time_period)" in result.output and "all checks" in result.output


def test_an_answer_matches_its_expected_json():
    imported = Expected(http=200, imported_count=17, rejected=3)
    assert matches(imported, Answer(http=200, seconds=0, bytes=0, body={"importedCount": 17, "rejected": [1, 2, 3]}))
    assert not matches(imported, Answer(http=200, seconds=0, bytes=0, body={"importedCount": 20, "rejected": []}))
    refused = Expected(http=422, detail="not a Parquet file")
    assert matches(refused, Answer(http=422, seconds=0, bytes=0, body={"detail": "observations is not a Parquet file"}))
    assert not matches(refused, Answer(http=413, seconds=0, bytes=0, body={"detail": "too large"}))


def test_throttled_sends_no_faster_than_the_bandwidth():
    import time

    from chap_test_data.client import throttled

    data = b"x" * 250_000  # 2 Mbit
    started = time.perf_counter()
    assert b"".join(throttled(data, mbit=20)) == data
    assert time.perf_counter() - started >= 0.09  # 2 Mbit at 20 Mbit/s takes 0.1 s


def test_multipart_holds_both_files_with_their_names(tmp_path):
    from chap_test_data.client import multipart

    (tmp_path / "observations.parquet").write_bytes(b"PAR1data")
    (tmp_path / "locations.geojson").write_text("{}")
    body, content_type = multipart(
        [
            ("observations", tmp_path / "observations.parquet", "application/vnd.apache.parquet"),
            ("locations", tmp_path / "locations.geojson", "application/geo+json"),
        ]
    )
    boundary = content_type.split("boundary=")[1]
    assert body.endswith(f"--{boundary}--\r\n".encode())
    assert b'name="observations"; filename="observations.parquet"' in body and b"PAR1data" in body
    assert b'name="locations"; filename="locations.geojson"' in body


def test_geojson_is_written_next_to_the_parquet_locations(tmp_path):
    directory = dataset(tmp_path)
    assert export(directory, "geojson") == [directory / "locations.geojson"]
    collection = json.loads((directory / "locations.geojson").read_text())
    assert [f["id"] for f in collection["features"]] == pq.read_table(directory / "locations.parquet").column(
        "location"
    ).to_pylist()


def _answer(body: object, http: int = 200) -> Answer:
    return Answer(http=http, seconds=0.1, bytes=1, body=body)


def test_a_dataset_stored_in_the_request_needs_no_job(monkeypatch):
    monkeypatch.setattr(client, "wait_for_job", lambda *_: pytest.fail("there is no job to wait for"))

    outcome = stored_dataset(Target(), _answer({"id": None, "datasetId": 42, "importedCount": 3, "rejected": []}))

    assert outcome == JobOutcome(status="SUCCESS", dataset_id="42")


@pytest.mark.parametrize("extra", [{}, {"datasetId": None}])
def test_a_dataset_stored_by_a_job_is_waited_for(monkeypatch, extra):
    monkeypatch.setattr(client, "wait_for_job", lambda _, job: JobOutcome(status="SUCCESS", dataset_id=f"from {job}"))

    outcome = stored_dataset(Target(), _answer({"id": "job-1", "importedCount": 3, "rejected": []} | extra))

    assert outcome is not None
    assert outcome.dataset_id == "from job-1"


@pytest.mark.parametrize(
    "answer",
    [_answer({"id": None, "datasetId": None}), _answer({"detail": "no"}, http=422), _answer("Bad gateway", http=502)],
)
def test_nothing_is_stored_after_a_dry_run_or_an_error(answer):
    assert stored_dataset(Target(), answer) is None
