"""Unit tests of the shared layer: selection, scalars, conversion, packaging, integrity, config."""
import base64
import decimal
import hashlib
import json
import math
import os
import tarfile
import zipfile

import pytest

from akoflow_upload import config as cfg
from akoflow_upload import convert, packaging, scalars
from akoflow_upload.errors import PreparationError, SelectionError, UsageError
from akoflow_upload.integrity import Crc32c, hash_file, normalize, s3_composite_sha256, verify_remote
from akoflow_upload.manifest import bagit_tag_files, detect_format
from akoflow_upload.selection import Pattern, read_runtime_selection, select_files


# =========================================================================== selection
class TestPatterns:
    @pytest.mark.parametrize("pattern,path,expected", [
        ("*.csv", "a.csv", True), ("*.csv", "deep/dir/a.csv", True), ("*.csv", "a.csv.bak", False),
        (".git", "x/.git/config", True), ("*.zarr", "run/out.zarr/0.0", True),
        ("output/graphs/**", "output/graphs/a.png", True), ("output/graphs/**", "output/graphs/s/b.png", True),
        ("output/graphs/**", "output/graphsX/a.png", False), ("output/graphs", "output/graphs/a.png", True),
        ("output/*.csv", "output/a.csv", True), ("output/*.csv", "output/sub/a.csv", False),
        ("**/*.csv", "a.csv", True), ("**/*.csv", "x/y/a.csv", True), ("out?/a", "out1/a", True),
        ("data/[ab].txt", "data/a.txt", True), ("data/[!ab].txt", "data/a.txt", False),
    ])
    def test_matching(self, pattern, path, expected):
        assert Pattern(pattern).matches(path) is expected

    @pytest.mark.parametrize("bad", ["../x", "/abs/x", "a/../../b", ""])
    def test_rejects_escaping_patterns(self, bad):
        with pytest.raises(SelectionError):
            Pattern(bad)


class TestSelection:
    def test_include_exclude_and_default_exclusions(self, workspace):
        (workspace / ".git").mkdir()
        (workspace / ".git" / "HEAD").write_text("x")
        (workspace / ".akoflow-owner").write_text("me")
        sel = select_files(".", include=["output/**"], exclude=["output/temporary/**"])
        assert [f.relpath for f in sel.files] == ["output/graphs/a.png", "output/parameters.json",
                                                  "output/simulation.csv"]

    def test_everything_when_no_include(self, workspace):
        sel = select_files(".")
        assert "output/temporary/scratch.bin" in [f.relpath for f in sel.files]

    def test_explicit_missing_file_is_an_error(self, workspace):
        with pytest.raises(SelectionError, match="does not exist"):
            select_files(".", files=["output/missing.csv"])

    def test_explicit_file_conflicting_with_exclude(self, workspace):
        with pytest.raises(SelectionError, match="excluded by pattern"):
            select_files(".", files=["output/simulation.csv"], exclude=["*.csv"])

    def test_explicit_directory_selects_everything_beneath(self, workspace):
        sel = select_files(".", files=["output/graphs"])
        assert [f.relpath for f in sel.files] == ["output/graphs/a.png"]

    def test_glob_entries_in_files_act_as_includes(self, workspace):
        sel = select_files(".", files=["output/*.json"])
        assert [f.relpath for f in sel.files] == ["output/parameters.json"]

    def test_unmatched_patterns_are_reported(self, workspace):
        sel = select_files(".", include=["*.nc"])
        assert sel.files == [] and sel.unmatched_patterns == ["*.nc"]

    def test_symlinks_are_skipped_and_reported(self, workspace, tmp_path):
        outside = tmp_path / "secret.txt"
        outside.write_text("do not upload")
        os.symlink(outside, workspace / "output" / "link.txt")
        os.symlink(tmp_path, workspace / "output" / "dirlink")
        sel = select_files(".")
        paths = [f.relpath for f in sel.files]
        assert "output/link.txt" not in paths and not any(p.startswith("output/dirlink") for p in paths)
        reasons = {s["path"]: s["reason"] for s in sel.skipped}
        assert "symbolic link" in reasons["output/link.txt"] and "symbolic link" in reasons["output/dirlink"]

    def test_explicit_symlink_is_refused(self, workspace, tmp_path):
        os.symlink(workspace / "output" / "parameters.json", workspace / "p.json")
        with pytest.raises(SelectionError, match="symbolic link"):
            select_files(".", files=["p.json"])

    def test_empty_directories_and_empty_files(self, workspace):
        (workspace / "output" / "empty_dir").mkdir()
        (workspace / "output" / "empty.dat").write_bytes(b"")
        sel = select_files(".")
        assert "output/empty_dir" in sel.empty_directories
        assert any(f.relpath == "output/empty.dat" and f.size == 0 for f in sel.files)

    def test_unicode_and_duplicate_basenames(self, workspace):
        (workspace / "a").mkdir()
        (workspace / "b").mkdir()
        (workspace / "a" / "résultat.csv").write_text("x\n1\n")
        (workspace / "b" / "résultat.csv").write_text("x\n2\n")
        sel = select_files(".", include=["*.csv"])
        assert {"a/résultat.csv", "b/résultat.csv"} <= {f.relpath for f in sel.files}

    def test_unicode_normalisation_collision(self, workspace):
        nfc, nfd = "caf\u00e9.txt", "cafe\u0301.txt"
        (workspace / nfc).write_text("1")
        try:
            (workspace / nfd).write_text("2")
        except OSError:
            pytest.skip("filesystem normalises names")
        if len(os.listdir(workspace)) < 3:
            pytest.skip("filesystem normalises names")
        with pytest.raises(SelectionError, match="Unicode normalisation"):
            select_files(".", include=["*.txt"])

    @pytest.mark.parametrize("mode,expected", [
        ("restrict", ["output/simulation.csv"]),
        ("extend", ["output/graphs/a.png", "output/simulation.csv", "output/temporary/scratch.bin"]),
        ("replace", ["output/simulation.csv", "output/temporary/scratch.bin"]),
    ])
    def test_runtime_selection_modes(self, workspace, mode, expected):
        (workspace / "keep.txt").write_text("output/simulation.csv\n# comment\noutput/temporary/scratch.bin\n")
        sel = select_files(".", include=["output/graphs/**", "output/*.csv"], runtime_file="keep.txt",
                           runtime_mode=mode)
        assert [f.relpath for f in sel.files] == expected
        assert sel.runtime["sha256"] == hashlib.sha256((workspace / "keep.txt").read_bytes()).hexdigest()
        assert sel.runtime["entries"] == ["output/simulation.csv", "output/temporary/scratch.bin"]

    def test_runtime_selection_json_and_missing_entries(self, workspace):
        (workspace / "sel.json").write_text(json.dumps({"files": ["output/parameters.json"]}))
        assert read_runtime_selection(workspace / "sel.json") == ["output/parameters.json"]
        (workspace / "bad.json").write_text(json.dumps(["output/nope.csv"]))
        with pytest.raises(SelectionError, match="not available"):
            select_files(".", runtime_file="bad.json")

    def test_runtime_selection_rejects_traversal(self, workspace):
        (workspace / "sel.txt").write_text("../etc/passwd\n")
        with pytest.raises(SelectionError, match="escapes"):
            select_files(".", runtime_file="sel.txt")

    def test_runtime_selection_file_missing(self, workspace):
        with pytest.raises(SelectionError, match="not found"):
            select_files(".", runtime_file="nope.txt")
        sel = select_files(".", runtime_file="nope.txt", runtime_optional=True)
        assert sel.runtime["present"] is False


# =========================================================================== scalars
class TestScalars:
    def test_int64_beyond_double_precision_is_exact(self):
        big = 2**63 - 1
        node = scalars.encode(big)
        assert node == {"type": "int64", "value": "9223372036854775807"}
        text = scalars.dumps({"v": node})
        assert scalars.decode(json.loads(text)["v"]) == big
        # what a double-only consumer would see if it had been a JSON number:
        assert int(float(big)) != big

    def test_safe_integers_stay_numbers(self):
        assert scalars.encode(2**53 - 1) == {"type": "int64", "value": 2**53 - 1}
        assert scalars.encode(2**53) == {"type": "int64", "value": str(2**53)}
        assert scalars.encode(-(2**63)) == {"type": "int64", "value": str(-(2**63))}

    def test_uint64_and_arbitrary_integers(self):
        assert scalars.encode(2**64 - 1)["type"] == "uint64"
        assert scalars.encode(2**70)["type"] == "integer"
        assert scalars.decode(scalars.encode(2**70)) == 2**70

    def test_declared_types_are_range_checked(self):
        assert scalars.encode({"type": "int32", "value": 7}) == {"type": "int32", "value": 7}
        with pytest.raises(scalars.ScalarError):
            scalars.encode({"type": "int32", "value": 2**31})
        with pytest.raises(scalars.ScalarError):
            scalars.encode({"type": "uint64", "value": -1})

    def test_floats_round_trip_and_non_finite(self):
        for value in (0.1, 1e-300, 1.7976931348623157e308, -0.0, 0.00012):
            node = scalars.encode(value)
            assert node["type"] == "float64"
            assert scalars.decode(json.loads(json.dumps(node))) == value
        assert scalars.encode(math.inf)["value"] == "Infinity"
        assert math.isnan(scalars.decode(scalars.encode(math.nan)))
        scalars.dumps({"x": scalars.encode(math.nan)})  # must stay valid JSON

    def test_exact_floats_hex(self):
        node = scalars.encode(0.1, exact_floats=True)
        assert node["hex"] == (0.1).hex() and scalars.decode(node) == 0.1

    def test_float32_declaration(self):
        node = scalars.encode({"type": "float32", "value": 0.1})
        assert node["value"] != 0.1 and abs(node["value"] - 0.1) < 1e-8

    def test_decimal_literals_never_lose_precision(self):
        data = scalars.load_json_exact('{"a": 0.5, "b": 0.1000000000000000055511151231257827, "c": 1e400, '
                                       '"d": 12345678901234567890123}')
        doc = scalars.build_document(data, sources=[])
        assert doc["values"]["a"] == {"type": "float64", "value": 0.5}
        assert doc["values"]["b"] == {"type": "decimal", "value": "0.1000000000000000055511151231257827"}
        assert doc["values"]["c"]["type"] == "decimal"
        assert doc["values"]["d"] == {"type": "integer", "value": "12345678901234567890123"}

    def test_bool_is_not_int_and_structures(self):
        assert scalars.encode(True) == {"type": "bool", "value": True}
        node = scalars.encode({"a": [1, None, "s"], "b": b"\x00\x01"})
        assert scalars.decode(node) == {"a": [1, None, "s"], "b": b"\x00\x01"}

    def test_numpy_values(self):
        np = pytest.importorskip("numpy")
        assert scalars.encode(np.int64(2**62)) == {"type": "int64", "value": str(2**62)}
        assert scalars.encode(np.float32(0.5))["value"] == 0.5
        assert scalars.encode(np.bool_(True))["type"] == "bool"

    def test_unserializable(self):
        with pytest.raises(scalars.ScalarError):
            scalars.encode(object())
        with pytest.raises(scalars.ScalarError):
            scalars.encode({1: "non-string key"})

    def test_decimal_type_decodes(self):
        assert scalars.decode({"type": "decimal", "value": "1.10"}) == decimal.Decimal("1.10")


# =========================================================================== conversion
class TestConversion:
    def test_schema_inference_units_missing(self, tmp_path):
        path = tmp_path / "m.csv"
        path.write_text("id,temp,ok,day,label,big\n1,20.5,true,2024-01-02,a,99999999999999999999\n"
                        "2,NA,false,2024-01-03,b,1\n3,1e3,true,2024-01-04,c,2\n", encoding="utf-8")
        res = convert.table_resource(str(path), "m.csv", "abc", path.stat().st_size, units={"temp": "degC"},
                                     missing_values=["NA"])
        types = {f["name"]: f["type"] for f in res["schema"]["fields"]}
        assert types == {"id": "integer", "temp": "number", "ok": "boolean", "day": "date", "label": "string",
                         "big": "integer"}
        temp = next(f for f in res["schema"]["fields"] if f["name"] == "temp")
        assert temp["unit"] == "degC" and temp["akoflow:missingCount"] == 1
        assert res["profile"] == "tabular-data-resource" and res["hash"] == "sha256:abc"
        assert res["akoflow:rows"] == 3

    def test_unknown_unit_column(self, tmp_path):
        path = tmp_path / "m.csv"
        path.write_text("a\n1\n")
        with pytest.raises(UsageError, match="unknown columns"):
            convert.table_resource(str(path), "m.csv", "x", 4, units={"zzz": "m"}, missing_values=[])

    def test_malformed_csv(self, tmp_path):
        path = tmp_path / "bad.csv"
        path.write_text("a,b\n1,2,3\n")
        with pytest.raises(PreparationError, match="3 fields"):
            convert.profile_table(str(path), [])
        (tmp_path / "empty.csv").write_text("")
        with pytest.raises(PreparationError, match="empty"):
            convert.profile_table(str(tmp_path / "empty.csv"), [])

    def test_tsv_and_column_selection(self, tmp_path):
        src = tmp_path / "t.tsv"
        src.write_text("a\tb\tc\n1\t2\t3\n4\t5\t6\n")
        detail = convert.select_columns(str(src), str(tmp_path / "out.tsv"), ["c", "a"])
        assert (tmp_path / "out.tsv").read_text() == "c\ta\n3\t1\n6\t4\n"
        assert detail["rows"] == 2
        with pytest.raises(PreparationError, match="not found"):
            convert.select_columns(str(src), str(tmp_path / "x.tsv"), ["nope"])

    def test_parquet_requires_pyarrow(self, tmp_path):
        src = tmp_path / "t.csv"
        src.write_text("a,b\n1,x\n")
        if convert.parquet_available():
            detail = convert.csv_to_parquet(str(src), str(tmp_path / "t.parquet"), ["NA"])
            import pyarrow.parquet as pq
            table = pq.read_table(tmp_path / "t.parquet")
            assert table.column("a").to_pylist() == [1] and detail["rows"] == 1
        else:
            with pytest.raises(UsageError, match="pyarrow"):
                convert.csv_to_parquet(str(src), str(tmp_path / "t.parquet"), [])


# =========================================================================== packaging
class TestPackaging:
    def _files(self, tmp_path):
        (tmp_path / "src").mkdir()
        text = tmp_path / "src" / "a.txt"
        text.write_text("hello scientific world\n" * 500)
        png = tmp_path / "src" / "b.png"
        png.write_bytes(os.urandom(4096))
        noise = tmp_path / "src" / "noise.bin"
        noise.write_bytes(os.urandom(4096))
        return [("a.txt", str(text)), ("b.png", str(png)), ("sub/noise.bin", str(noise))]

    def test_auto_compression_decisions(self, tmp_path):
        files = self._files(tmp_path)
        assert packaging.worth_compressing(files[0][1])[0] is True
        assert packaging.worth_compressing(files[1][1]) == (False, "already-compressed format (.png)")
        assert packaging.worth_compressing(files[2][1])[0] is False
        empty = tmp_path / "e"
        empty.write_bytes(b"")
        assert packaging.worth_compressing(str(empty)) == (False, "empty file")

    def test_zip_auto_is_per_entry_and_deterministic(self, tmp_path):
        files = self._files(tmp_path)
        records = packaging.build_zip(files, str(tmp_path / "one.zip"), "auto")
        packaging.build_zip(list(reversed(files)), str(tmp_path / "two.zip"), "auto")
        assert (tmp_path / "one.zip").read_bytes() == (tmp_path / "two.zip").read_bytes()
        decided = {r["member"]: r["compressed"] for r in records}
        assert decided == {"a.txt": True, "b.png": False, "sub/noise.bin": False}
        with zipfile.ZipFile(tmp_path / "one.zip") as z:
            assert z.getinfo("b.png").compress_type == zipfile.ZIP_STORED
            assert z.read("a.txt") == open(files[0][1], "rb").read()

    def test_tar_gzip_deterministic_and_roundtrip(self, tmp_path):
        files = self._files(tmp_path)
        packaging.build_tar(files, str(tmp_path / "x.tar.gz"), "gzip")
        packaging.build_tar(files, str(tmp_path / "y.tar.gz"), "gzip")
        assert (tmp_path / "x.tar.gz").read_bytes() == (tmp_path / "y.tar.gz").read_bytes()
        out = tmp_path / "out"
        packaging.safe_extract(str(tmp_path / "x.tar.gz"), str(out))
        assert (out / "sub" / "noise.bin").read_bytes() == open(files[2][1], "rb").read()

    def test_zstd(self, tmp_path):
        if not packaging.zstd_available():
            with pytest.raises(UsageError, match="zstandard"):
                packaging.validate("tar", "zstd")
            return
        files = self._files(tmp_path)
        packaging.build_tar(files, str(tmp_path / "x.tar.zst"), "zstd")
        assert sorted(packaging.list_members(str(tmp_path / "x.tar.zst"))) == ["a.txt", "b.png", "sub/noise.bin"]

    def test_invalid_combinations(self):
        with pytest.raises(UsageError):
            packaging.validate("zip", "gzip")
        with pytest.raises(UsageError):
            packaging.validate("tar", "deflate")
        with pytest.raises(UsageError):
            packaging.validate("rar", "none")

    def test_single_file_gzip_is_deterministic(self, tmp_path):
        files = self._files(tmp_path)
        packaging.compress_single(files[0][1], str(tmp_path / "1.gz"), "gzip")
        packaging.compress_single(files[0][1], str(tmp_path / "2.gz"), "gzip")
        assert (tmp_path / "1.gz").read_bytes() == (tmp_path / "2.gz").read_bytes()

    def test_unsafe_member_names_never_written(self, tmp_path):
        with pytest.raises(PreparationError):
            packaging.build_zip([("../evil", __file__)], str(tmp_path / "e.zip"), "none")

    @pytest.mark.parametrize("name", ["../escape.txt", "/abs.txt", "a/../../escape.txt"])
    def test_safe_extract_rejects_traversal_zip(self, tmp_path, name):
        evil = tmp_path / "evil.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr(name, "pwned")
        with pytest.raises(PreparationError):
            packaging.safe_extract(str(evil), str(tmp_path / "dest"))
        assert not (tmp_path / "escape.txt").exists()

    def test_safe_extract_rejects_symlinks_in_tar(self, tmp_path):
        evil = tmp_path / "evil.tar"
        with tarfile.open(evil, "w") as t:
            info = tarfile.TarInfo("link")
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            t.addfile(info)
        with pytest.raises(PreparationError, match="not a regular file"):
            packaging.safe_extract(str(evil), str(tmp_path / "dest"))


# =========================================================================== integrity
class TestIntegrity:
    def test_crc32c_known_vector(self):
        crc = Crc32c()
        crc.update(b"123456789")
        assert crc.digest().hex() == "e3069283"

    def test_hash_file(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(b"abc")
        digests = hash_file(str(path), ("md5", "crc32c", "sha1"))
        assert digests.sha256 == hashlib.sha256(b"abc").hexdigest()
        assert digests.extra["md5"] == hashlib.md5(b"abc").hexdigest()
        assert digests.get("sha512") == hashlib.sha512(b"abc").hexdigest()

    def test_composite_matches_definition(self, tmp_path):
        data = os.urandom(5 * 1024 + 17)
        path = tmp_path / "f"
        path.write_bytes(data)
        value, parts = s3_composite_sha256(str(path), 1024)
        assert len(parts) == 6 and value.endswith("-6")
        digests = b"".join(hashlib.sha256(data[i:i + 1024]).digest() for i in range(0, len(data), 1024))
        assert value == base64.b64encode(hashlib.sha256(digests).digest()).decode() + "-6"

    def test_normalize_accepts_hex_and_base64(self):
        h = hashlib.md5(b"x").hexdigest()
        assert normalize("md5", h.upper()) == h
        assert normalize("md5", base64.b64encode(bytes.fromhex(h)).decode()) == h
        assert normalize("md5", "garbage") is None

    def test_verify_remote_outcomes(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(b"data")
        local = hash_file(str(path), ())
        assert verify_remote(local, 4, {"sha256": local.sha256}).status == "verified"
        assert verify_remote(local, 5, {"sha256": local.sha256}).status == "mismatch"
        assert verify_remote(local, 4, {"md5": "0" * 32}).status == "mismatch"
        assert verify_remote(local, 4, {}).status == "size-only"
        assert verify_remote(local, 4, {}, allow_size_only=False).status == "unverified"
        assert verify_remote(local, None, {}).status == "unverified"
        # an ETag-like value is never consulted
        assert verify_remote(local, 4, {"etag": "abc"}).status == "size-only"

    def test_composite_with_other_part_size_is_not_a_mismatch(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(os.urandom(3000))
        local = hash_file(str(path), ())
        foreign, _ = s3_composite_sha256(str(path), 1000)  # 3 parts
        result = verify_remote(local, 3000, {"sha256-composite": foreign}, composite_part_size=2048)
        assert result.status == "size-only"
        assert verify_remote(local, 3000, {"sha256-composite": foreign}, composite_part_size=1000).status == "verified"


# =========================================================================== config
def _base(**extra):
    data = {"destination": {"driver": "local", "path": "/tmp/x"}}
    data.update(extra)
    return data


class TestConfig:
    def test_defaults_and_wrapper(self):
        text = "upload:\n  destination:\n    driver: local\n    path: /tmp/x\n"
        merged = cfg.resolve(cfg.parse_text(text, "t"), None, {})
        assert merged["transfer"]["if_exists"] == "fail" and merged["packaging"]["archive"] == "none"
        assert merged["serialization"]["preserve_original_files"] is True

    def test_precedence_file_env_cli(self):
        merged = cfg.resolve(_base(transfer={"workers": 2}), '{"transfer": {"workers": 3, "retries": 9}}',
                             {"transfer": {"workers": 7}})
        assert merged["transfer"]["workers"] == 7 and merged["transfer"]["retries"] == 9

    def test_unknown_key_with_suggestion(self):
        with pytest.raises(UsageError, match="did you mean 'include'"):
            cfg.resolve(_base(selection={"inclde": ["*"]}), None, {})
        with pytest.raises(UsageError, match="not needed"):
            cfg.resolve(_base(selection={"mode": "include"}), None, {})

    @pytest.mark.parametrize("secret", [{"destination": {"driver": "s3", "bucket": "b", "secret_access_key": "x"}},
                                        {"destination": {"driver": "dataverse", "api_token": "x"}},
                                        {"provenance": {"password": "x"}}])
    def test_secrets_are_refused(self, secret):
        data = _base()
        data.update(secret)
        with pytest.raises(UsageError, match="looks like a secret"):
            cfg.resolve(data, None, {})

    def test_kms_key_id_is_not_a_secret(self):
        merged = cfg.resolve({"destination": {"driver": "s3", "bucket": "b"},
                              "encryption": {"server_side": "kms", "kms_key_id": "arn:aws:kms:x"}}, None, {})
        assert merged["encryption"]["kms_key_id"] == "arn:aws:kms:x"

    @pytest.mark.parametrize("override,message", [
        ({"transfer": {"if_exists": "replace"}}, "must be one of"),
        ({"transfer": {"workers": 0}}, ">= 1"),
        ({"transfer": {"workers": "4"}}, "must be int"),
        ({"transfer": {"part_size_mb": 2}}, "5 MiB"),
        ({"packaging": {"archive": "zip", "compression": "gzip"}}, "zip archives"),
        ({"encryption": {"server_side": "kms"}}, "kms_key_id"),
        ({"encryption": {"client_side": "aes"}}, "must be one of"),
        ({"destination": {"driver": "ftp"}}, "must be one of"),
        ({"destination": {"driver": "local", "bucket": "b"}}, "unknown option 'destination.bucket'"),
        ({"destination": {"driver": "local", "path": "x", "prefix": "{nope}"}}, "unknown template variable"),
        ({"provenance": {"manifest": "../m.json"}}, "file name"),
        ({"transfer": {"layout": "content-addressed"}, "provenance": {"bagit": True}}, "bagit"),
    ])
    def test_validation_errors(self, override, message):
        with pytest.raises(UsageError, match=message):
            cfg.resolve(_base(), None, override)

    def test_dataverse_specific_rules(self):
        with pytest.raises(UsageError, match="content-addressed"):
            cfg.resolve({"destination": {"driver": "dataverse"}, "transfer": {"layout": "content-addressed"}}, None, {})
        with pytest.raises(UsageError, match="not available for Dataverse"):
            cfg.resolve({"destination": {"driver": "dataverse"},
                         "encryption": {"server_side": "aes256"}}, None, {})

    def test_parquet_requested_without_pyarrow(self):
        if convert.parquet_available():
            pytest.skip("pyarrow installed")
        with pytest.raises(UsageError, match="pyarrow"):
            cfg.resolve(_base(serialization={"tables": "parquet"}), None, {})

    def test_templates(self):
        assert cfg.render_template("r/{run_id|upload_id}", {"run_id": None, "upload_id": "u1"}, "x") == "r/u1"
        with pytest.raises(UsageError, match="not available"):
            cfg.render_template("{run_id}", {"run_id": None}, "x")

    def test_destination_uris(self):
        assert cfg.parse_destination_uri("s3://b/p/q") == {"driver": "s3", "bucket": "b", "prefix": "p/q"}
        assert cfg.parse_destination_uri("gs://b") == {"driver": "gcs", "bucket": "b", "prefix": ""}
        assert cfg.parse_destination_uri("/data/x")["driver"] == "local"
        with pytest.raises(UsageError):
            cfg.parse_destination_uri("ftp://x")

    def test_set_path_parses_scalars(self):
        data = {}
        cfg.set_path(data, "transfer.workers", "8")
        cfg.set_path(data, "integrity.verify_after_upload", "false")
        assert data == {"transfer": {"workers": 8}, "integrity": {"verify_after_upload": False}}


# =========================================================================== manifest helpers
def test_detect_format():
    assert detect_format("x/run.zarr/0.0.1") == "zarr"
    assert detect_format("a.tar.gz") == "tar+gzip"
    assert detect_format("a.nc") == "netcdf"
    assert detect_format("a.unknownext") == "unknownext"


def test_bagit_tag_files_escape_and_checksums():
    files = bagit_tag_files([("a%b.txt", "0" * 64)], {"AkoFlow-Run": "r1", "Skip": None})
    assert "data/a%25b.txt" in files["manifest-sha256.txt"]
    assert files["bag-info.txt"] == "AkoFlow-Run: r1\n"
    for line in files["tagmanifest-sha256.txt"].splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256(files[name].encode()).hexdigest() == digest
