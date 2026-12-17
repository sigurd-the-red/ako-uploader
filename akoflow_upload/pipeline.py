"""The upload pipeline: selection -> values -> conversion -> packaging -> hashing ->
(dry run | transfer -> verification) -> provenance manifest.

Every local preparation step completes before the first byte is sent, so a malformed
input or an invalid option never produces a half-published dataset.
"""
from __future__ import annotations

import concurrent.futures
import os
import shutil
import sys
import threading
from typing import Callable, Optional

from . import convert, manifest as mf, packaging, scalars
from .backends import build_backend
from .config import render_template
from .errors import PreparationError, UsageError
from .integrity import hash_file
from .provenance import build_context, iso, software, utc_now
from .selection import FileIdentity, Pattern, compile_patterns, select_files
from .transfer import FAILURES, PLANNED, SUCCESS, Item, Policy, transfer_item

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_EMPTY = 0, 1, 2, 3
STAGING_ROOT = ".akoflow-upload-staging"

_PRINT_LOCK = threading.Lock()


def default_log(message: str) -> None:
    with _PRINT_LOCK:
        print(message, file=sys.stderr, flush=True)


class Result:
    def __init__(self, exit_code: int, manifest: dict, manifest_path: Optional[str]):
        self.exit_code, self.manifest, self.manifest_path = exit_code, manifest, manifest_path


def _hash_item(path: str, relpath: str, role: str, *, derived_from=None, members=None) -> Item:
    identity = FileIdentity.of(path)
    digests = hash_file(path, ())
    if FileIdentity.of(path) != identity:
        raise PreparationError(f"{relpath} changed while it was being hashed")
    return Item(relpath=relpath, path=path, role=role, digests=digests, identity=identity,
                format=mf.detect_format(relpath), content_type=mf.content_type(relpath),
                derived_from=derived_from, members=members)


def _write_staged(staging: str, relpath: str, text: str) -> str:
    path = os.path.join(staging, "generated", *relpath.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def _match_map(mapping: dict, relpath: str):
    """First value of a {glob: value} mapping whose pattern matches relpath."""
    for pattern, value in mapping.items():
        if Pattern(pattern).matches(relpath):
            return value
    return None


def run(config: dict, env: dict, *, config_sources: list, log: Callable[[str], None] = default_log,
        clients: Optional[dict] = None, cwd: Optional[str] = None) -> Result:
    cwd = os.path.abspath(cwd or os.getcwd())

    def here(path: str) -> str:
        return path if os.path.isabs(path) else os.path.join(cwd, path)

    dry_run = bool(config["dry_run"])
    prov = config["provenance"]
    ctx = build_context(prov, env)
    variables = ctx.template_vars()
    prefix = render_template(config["destination"].get("prefix") or "", variables, "destination.prefix").strip("/")
    if ".." in prefix.split("/"):
        raise UsageError("destination.prefix must not contain '..'")
    transfer_cfg = config["transfer"]
    state_dir = here(transfer_cfg["state_dir"])
    staging = here(os.path.join(STAGING_ROOT, ctx.upload_id))
    manifest_name = prov["manifest"]
    plan_name = manifest_name[:-5] + ".plan.json"
    manifest_path = here(plan_name if dry_run else manifest_name)
    warnings: list = []

    backend = build_backend(config, env, context_vars=variables, log=log, clients=clients)
    sensitive = list(getattr(backend, "sensitive_paths", []) or [])

    # ------------------------------------------------------------------ 1. selection
    sel_cfg = config["selection"]
    selection = select_files(
        here(config["source_dir"]), include=sel_cfg["include"], exclude=sel_cfg["exclude"], files=sel_cfg["files"],
        runtime_file=sel_cfg["runtime_file"], runtime_mode=sel_cfg["runtime_mode"],
        runtime_optional=sel_cfg["runtime_optional"],
        extra_excluded_paths=[here(manifest_name), here(plan_name)] + sensitive)
    for skipped in selection.skipped:
        log(f"  skipped {skipped['path']}: {skipped['reason']}")
    for pattern in selection.unmatched_patterns:
        warnings.append(f"selection pattern matched nothing: {pattern}")
    if selection.empty_directories:
        warnings.append(f"{len(selection.empty_directories)} empty director{'y' if len(selection.empty_directories) == 1 else 'ies'} "
                        "cannot be represented as objects; listed in selection.empty_directories")

    values_cfg = config["values"]
    has_values = bool(values_cfg["static"] or values_cfg["from_files"])
    if not selection.files and not has_values and not sel_cfg["allow_empty"]:
        log(f"ERROR: nothing selected in {config['source_dir']} (set selection.allow_empty to accept this)")
        return Result(EXIT_EMPTY, {}, None)

    os.makedirs(staging, exist_ok=True)
    items: list = []
    files_record: list = []
    try:
        # -------------------------------------------------------------- 2. values (scalars)
        values_record = None
        if has_values:
            collected = dict(values_cfg["static"])
            sources = [{"kind": "config"}] if values_cfg["static"] else []
            for name in values_cfg["from_files"]:
                path = os.path.join(here(config["source_dir"]), name)
                try:
                    with open(path, encoding="utf-8") as handle:
                        text = handle.read()
                except OSError as exc:
                    raise PreparationError(f"values.from_files: cannot read {name}: {exc}") from exc
                try:
                    data = scalars.load_json_exact(text)
                except ValueError as exc:
                    raise PreparationError(f"values.from_files: {name} is not valid JSON: {exc}") from exc
                if not isinstance(data, dict):
                    raise PreparationError(f"values.from_files: {name} must contain a JSON object")
                overlap = set(data) & set(collected)
                if overlap:
                    raise PreparationError(f"values.from_files: {name} redefines {sorted(overlap)}")
                collected.update(data)
                import hashlib

                sources.append({"kind": "file", "path": name,
                                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()})
            try:
                document = scalars.build_document(collected, sources=sources, exact_floats=values_cfg["exact_floats"])
                text = scalars.dumps(document)
            except scalars.ScalarError as exc:
                raise PreparationError(f"values: {exc}") from exc
            out_rel = values_cfg["output"]
            item = _hash_item(_write_staged(staging, out_rel, text), out_rel, "values")
            items.append(item)
            values_record = {"path": out_rel, "schema": scalars.SCHEMA, "count": len(collected), "sources": sources}

        # -------------------------------------------------------------- 3. originals + conversions
        ser = config["serialization"]
        table_patterns = compile_patterns(ser["table_patterns"])
        originals = {}
        for selected in selection.files:
            item = _hash_item(selected.abspath, selected.relpath, "original")
            if item.identity != selected.identity:
                raise PreparationError(f"{selected.relpath} changed between selection and hashing")
            originals[selected.relpath] = item
            files_record.append({"path": selected.relpath, "size": item.digests.size, "sha256": item.digests.sha256,
                                 "format": item.format, "selected_by": selected.origin, "stored_as": [],
                                 "transformations": []})
        records = {r["path"]: r for r in files_record}
        derived_items: list = []
        replaced = set()
        for rel, original in originals.items():
            if not any(p.matches(rel) for p in table_patterns) or not convert.is_table(rel):
                continue
            columns = _match_map(ser["columns"], rel)
            units = _match_map(ser["units"], rel) or {}
            table_item = original
            if columns:
                out_rel = rel  # same name: the derived table replaces the original in the published tree
                dst = os.path.join(staging, "derived", *rel.split("/"))
                detail = convert.select_columns(original.path, dst, list(columns))
                table_item = _hash_item(dst, out_rel, "derived",
                                        derived_from={"path": rel, "sha256": original.digests.sha256, **detail})
                records[rel]["transformations"].append(detail)
                replaced.add(rel)
                derived_items.append(table_item)
            if ser["tables"] == "parquet":
                out_rel = os.path.splitext(rel)[0] + ".parquet"
                if out_rel in originals:
                    raise PreparationError(f"cannot write {out_rel}: a selected file already has that name")
                dst = os.path.join(staging, "derived", *out_rel.split("/"))
                detail = convert.csv_to_parquet(table_item.path, dst, ser["missing_values"], ser["parquet_compression"])
                parquet_item = _hash_item(dst, out_rel, "derived",
                                          derived_from={"path": rel, "sha256": original.digests.sha256, **detail})
                records[rel]["transformations"].append({"operation": "csv-to-parquet", "output": out_rel})
                derived_items.append(parquet_item)
                if not ser["preserve_original_files"]:
                    replaced.add(rel)
                    if table_item is not original:
                        derived_items.remove(table_item)
            if ser["tables"] == "csv-schema" or units:
                resource = convert.table_resource(table_item.path, table_item.relpath, table_item.digests.sha256,
                                                  table_item.digests.size, units=units,
                                                  missing_values=ser["missing_values"])
                side_rel = table_item.relpath + ".resource.json"
                if side_rel in originals:
                    raise PreparationError(f"cannot write {side_rel}: a selected file already has that name")
                side = _hash_item(_write_staged(staging, side_rel, convert.dump_resource(resource)), side_rel, "sidecar",
                                  derived_from={"path": table_item.relpath, "operation": "frictionless-table-schema"})
                records[rel]["transformations"].append({"operation": "frictionless-table-schema", "output": side_rel})
                derived_items.append(side)
        payload = [it for rel, it in originals.items() if rel not in replaced] + derived_items
        for rel in replaced:
            records[rel]["original_uploaded"] = False

        # -------------------------------------------------------------- 4. packaging / compression
        pkg = config["packaging"]
        packaging_record = {"archive": pkg["archive"], "compression": pkg["compression"]}
        if pkg["archive"] != "none":
            keep_loose = compile_patterns(pkg["keep_loose"])
            to_archive, loose = packaging.group_members(payload, keep_loose)
            if to_archive:
                name = pkg["name"] + packaging.archive_extension(pkg["archive"], pkg["compression"])
                if name in originals:
                    raise PreparationError(f"archive name {name} clashes with a selected file")
                archive_path = os.path.join(staging, "archives", name)
                members = [(it.relpath, it.path) for it in to_archive]
                if pkg["archive"] == "zip":
                    member_info = packaging.build_zip(members, archive_path, pkg["compression"], pkg["level"] or 6)
                else:
                    member_info = packaging.build_tar(members, archive_path, pkg["compression"], pkg["level"])
                by_member = {m["member"]: m for m in member_info}
                member_records = [{"path": it.relpath, "size": it.digests.size, "sha256": it.digests.sha256,
                                   "role": it.role, "compressed": by_member[it.relpath]["compressed"],
                                   "compression_reason": by_member[it.relpath]["reason"]}
                                  for it in sorted(to_archive, key=lambda i: i.relpath)]
                for it in to_archive:
                    if FileIdentity.of(it.path) != it.identity:
                        raise PreparationError(f"{it.relpath} changed while the archive was being built")
                archive_item = _hash_item(archive_path, name, "archive", members=member_records)
                payload = loose + [archive_item]
                packaging_record.update({"archive_name": name, "members": len(member_records),
                                         "kept_loose": [it.relpath for it in loose]})
        elif pkg["compression"] in ("gzip", "zstd"):
            ext = ".gz" if pkg["compression"] == "gzip" else ".zst"
            new_payload, report = [], []
            for it in payload:
                worth, reason = packaging.worth_compressing(it.path)
                if not worth:
                    new_payload.append(it)
                    report.append({"path": it.relpath, "compressed": False, "reason": reason})
                    continue
                out_rel = it.relpath + ext
                dst = os.path.join(staging, "compressed", *out_rel.split("/"))
                packaging.compress_single(it.path, dst, pkg["compression"], pkg["level"])
                new_payload.append(_hash_item(dst, out_rel, "compressed",
                                              derived_from={"path": it.relpath, "sha256": it.digests.sha256,
                                                            "operation": pkg["compression"]}))
                report.append({"path": it.relpath, "compressed": True, "output": out_rel, "reason": reason})
            payload = new_payload
            packaging_record["files"] = report
        items.extend(payload)

        # -------------------------------------------------------------- 5. keys / layout
        layout = transfer_cfg["layout"]
        bag = bool(prov["bagit"])
        cas_prefix = render_template(transfer_cfg["cas_prefix"], variables, "transfer.cas_prefix").strip("/")
        seen_keys = {}
        for it in items:
            if layout == "content-addressed":
                h = it.digests.sha256
                it.key = backend.key_for(cas_prefix, f"sha256/{h[:2]}/{h[2:]}")
                it.content_addressed = True
            else:
                it.key = backend.key_for(prefix, ("data/" if bag else "") + it.relpath)
            if it.key in seen_keys and seen_keys[it.key].digests.sha256 != it.digests.sha256:
                raise PreparationError(f"two different files map to the same object key {it.key}: "
                                       f"{seen_keys[it.key].relpath} and {it.relpath}")
            seen_keys[it.key] = it
            it.uri = backend.uri(it.key)
        # identical content in CAS layout: transfer once, reference twice
        unique_items = list({it.key: it for it in items}.values()) if layout == "content-addressed" else items

        # stored_as cross references for every original file
        for it in items:
            sources = [it.relpath] if it.role == "original" else []
            if it.derived_from and it.derived_from.get("path") in records:
                sources.append(it.derived_from["path"])
            for src in sources:
                records[src]["stored_as"].append({"object": it.relpath, "key": it.key})
            for member in it.members or []:
                target = member["path"]
                if target in records:
                    records[target]["stored_as"].append({"object": it.relpath, "key": it.key, "archive_member": target})
                elif any(d.relpath == target and d.derived_from for d in derived_items):
                    src = next(d.derived_from["path"] for d in derived_items if d.relpath == target and d.derived_from)
                    if src in records:
                        records[src]["stored_as"].append({"object": it.relpath, "key": it.key,
                                                          "archive_member": target})

        # -------------------------------------------------------------- 6. standard metadata files
        meta_items = []
        if bag:
            tags = mf.bagit_tag_files(
                [(it.relpath, it.digests.sha256) for it in items],
                {"Source-Organization": None, "External-Description": prov.get("description"),
                 "Bagging-Date": ctx.started_at.strftime("%Y-%m-%d"),
                 "Payload-Oxum": f"{sum(it.digests.size for it in items)}.{len(items)}",
                 "External-Identifier": ctx.run_id, "AkoFlow-Workflow": ctx.workflow_id,
                 "AkoFlow-Workflow-Version": ctx.workflow_version, "AkoFlow-Run": ctx.run_id,
                 "AkoFlow-Activity": ctx.activity_id, "AkoFlow-Upload": ctx.upload_id,
                 "AkoFlow-Manifest": manifest_name})
            for name, text in tags.items():
                tag = _hash_item(_write_staged(staging, "_bag/" + name, text), name, "bag-tag")
                tag.relpath = name
                meta_items.append(tag)
        if prov["ro_crate"]:
            if layout == "content-addressed":
                raise UsageError("provenance.ro_crate needs transfer.layout: path")
            crate = mf.ro_crate(
                [{"relpath": ("data/" if bag else "") + it.relpath, "size": it.digests.size,
                  "content_type": it.content_type} for it in items],
                title=prov.get("title") or f"AkôFlow upload {ctx.upload_id}",
                description=prov.get("description") or "Data published by an AkôFlow upload activity",
                context={"workflow": ctx.workflow_id, "version": ctx.workflow_version, "run": ctx.run_id,
                         "activity": ctx.activity_id}, started=iso(ctx.started_at), ended=iso(utc_now()),
                software=software(), license_id=prov.get("license"), authors=prov.get("authors") or [],
                manifest_name=manifest_name)
            import json as _json

            text = _json.dumps(crate, indent=2, ensure_ascii=False) + "\n"
            meta_items.append(_hash_item(_write_staged(staging, "_crate/ro-crate-metadata.json", text),
                                         "ro-crate-metadata.json", "ro-crate"))
        for it in meta_items:
            it.key = backend.key_for(prefix, it.relpath)
            it.uri = backend.uri(it.key)
        transfer_items = unique_items + meta_items

        # -------------------------------------------------------------- 7. dry run
        base_document = {
            "schema": mf.SCHEMA,
            "mode": "dry-run" if dry_run else "upload",
            "upload_id": ctx.upload_id,
            "started_at": iso(ctx.started_at),
            "execution": ctx.as_manifest(),
            "parameters": prov.get("parameters") or {},
            "software": software(),
            "destination": dict(backend.describe(), prefix=prefix, layout=layout,
                                cas_prefix=cas_prefix if layout == "content-addressed" else None),
            "configuration": {"effective": config, "sources": config_sources},
            "selection": selection.as_manifest(),
            "values": values_record,
            "serialization": {"tables": ser["tables"], "preserve_original_files": ser["preserve_original_files"],
                              "scalars": "typed-json (akoflow.values/v1)"},
            "packaging": packaging_record,
            "integrity": {"content_hash": "sha256", "verify_after_upload": config["integrity"]["verify_after_upload"],
                          "require_checksum": config["integrity"]["require_checksum"]},
            "files": files_record,
        }
        manifest_key = backend.key_for(prefix, manifest_name) if layout == "path" else \
            backend.key_for(prefix, f"manifests/{ctx.upload_id}.json")
        base_document["destination"]["manifest_key"] = manifest_key
        base_document["destination"]["manifest_uri"] = backend.uri(manifest_key)

        if dry_run:
            document = dict(base_document)
            document.update({
                "complete": False,
                "finished_at": iso(utc_now()),
                "note": "DRY RUN: nothing was sent to the destination and nothing was verified remotely",
                "objects": [it.as_manifest() for it in transfer_items],
                "summary": _summary(transfer_items, dry_run=True),
                "warnings": warnings,
            })
            mf.write_json(manifest_path, document)
            _print_plan(log, transfer_items, document)
            _cleanup(staging, keep=config["keep_staging"])
            return Result(EXIT_OK, document, manifest_path)

        # -------------------------------------------------------------- 8. transfer
        backend.prepare()
        base_document["destination"].update(backend.describe())
        policy = Policy(if_exists=transfer_cfg["if_exists"], verify_after_upload=config["integrity"]["verify_after_upload"],
                        require_checksum=config["integrity"]["require_checksum"], retries=transfer_cfg["retries"],
                        state_dir=state_dir if transfer_cfg["resumable"] else None)
        workers = 1 if config["destination"]["driver"] == "dataverse" else transfer_cfg["workers"]
        log(f"Uploading {len(transfer_items)} object(s) to {backend.uri(prefix or '')} via {backend.name} "
            f"({workers} worker{'s' if workers > 1 else ''})")

        def work(it: Item) -> Item:
            transfer_item(it, backend, policy, log)
            detail = f" [{it.verification.method}]" if it.verification and it.verification.method else ""
            log(f"  {it.status:<17} {it.relpath}{detail}" + (f" - {it.error}" if it.error else ""))
            return it

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(work, transfer_items))
        if layout == "content-addressed":  # duplicates share the outcome of the transferred object
            by_key = {it.key: it for it in unique_items}
            for it in items:
                if it not in unique_items:
                    src = by_key[it.key]
                    it.status, it.verification, it.remote, it.error = src.status, src.verification, src.remote, src.error

        complete = not any(it.status in FAILURES for it in transfer_items)
        backend_result = {}
        try:
            backend_result = backend.finalize(complete)
        except Exception as exc:  # noqa: BLE001 - the manifest must still be written
            complete = False
            warnings.append(f"finalisation failed: {type(exc).__name__}: {exc}")
        base_document["destination"].update(backend.describe())

        document = dict(base_document)
        document.update({"complete": complete, "objects": [it.as_manifest() for it in items + meta_items],
                         "summary": _summary(items + meta_items), "backend_result": backend_result,
                         "warnings": warnings})

        # -------------------------------------------------------------- 9. manifest (last)
        if complete and prov["upload_manifest"] and layout == "path":
            # an earlier upload to the same prefix already left its manifest: keep it, add ours
            try:
                if backend.stat(manifest_key) is not None:
                    stem = manifest_name[:-5]
                    manifest_key = backend.key_for(prefix, f"{stem}.{ctx.upload_id}.json")
                    warnings.append("a manifest from an earlier upload exists at the destination; this one is "
                                    f"stored as {manifest_key}")
            except Exception as exc:  # noqa: BLE001 - the create-only write below still protects it
                warnings.append(f"could not check for an earlier manifest: {exc}")
        manifest_record = {"key": manifest_key, "uri": backend.uri(manifest_key), "uploaded": False}
        document["destination"]["manifest_key"], document["destination"]["manifest_uri"] = \
            manifest_key, backend.uri(manifest_key)
        if complete and prov["upload_manifest"]:
            document["finished_at"] = iso(utc_now())
            document["manifest_object"] = dict(manifest_record, uploaded=True)
            mf.write_json(manifest_path, document)
            manifest_item = _hash_item(manifest_path, manifest_name, "manifest")
            manifest_item.key, manifest_item.uri = manifest_key, backend.uri(manifest_key)
            transfer_item(manifest_item, backend, policy, log)
            log(f"  {manifest_item.status:<17} {manifest_name} (manifest)")
            if manifest_item.status not in SUCCESS:
                document["complete"] = False
                document["manifest_object"] = dict(manifest_record, uploaded=False, error=manifest_item.error)
                document["warnings"] = warnings + ["the manifest could not be stored at the destination"]
                mf.write_json(manifest_path, document)
        else:
            document["finished_at"] = iso(utc_now())
            reason = "upload incomplete" if not complete else "provenance.upload_manifest is false"
            document["manifest_object"] = dict(manifest_record, note=f"not stored at the destination: {reason}")
            mf.write_json(manifest_path, document)

        summary = document["summary"]
        log("Summary: " + ", ".join(f"{k}={v}" for k, v in summary.items()))
        log(f"Manifest written to {manifest_path}" + ("" if document["complete"] else " (INCOMPLETE upload)"))
        if document["complete"]:
            _cleanup(staging, keep=config["keep_staging"])
        else:
            log(f"Staging kept for inspection/resume: {staging}")
        return Result(EXIT_OK if document["complete"] else EXIT_FAILED, document, manifest_path)
    except BaseException:
        if not config.get("keep_staging"):
            _cleanup(staging, keep=False)
        raise


def _summary(items: list, dry_run: bool = False) -> dict:
    counts: dict = {}
    for it in items:
        counts[it.status] = counts.get(it.status, 0) + 1
    summary = {"objects": len(items)}
    summary.update(sorted(counts.items()))
    if dry_run:
        summary["bytes_planned"] = sum(it.digests.size for it in items)
    else:
        summary["bytes_transferred"] = sum(it.digests.size for it in items if it.status == "uploaded")
        summary["verified_by_checksum"] = sum(1 for it in items if it.verification and it.verification.status == "verified")
        summary["verified_by_size_only"] = sum(1 for it in items if it.verification and it.verification.status == "size-only")
    return summary


def _print_plan(log, items: list, document: dict) -> None:
    log("DRY RUN - nothing is uploaded and nothing is verified remotely.")
    log(f"Destination: {document['destination'].get('driver')} prefix '{document['destination'].get('prefix')}'")
    for it in items:
        extra = f" ({len(it.members)} members)" if it.members else ""
        log(f"  {PLANNED:<8} {it.relpath} -> {it.key}  {it.digests.size} B  sha256:{it.digests.sha256[:16]}…{extra}")
    log(f"Plan written ({len(items)} object(s), {sum(i.digests.size for i in items)} bytes).")


def _cleanup(staging: str, keep: bool) -> None:
    if keep:
        return
    shutil.rmtree(staging, ignore_errors=True)
    parent = os.path.dirname(staging)
    try:
        os.rmdir(parent)  # only if empty
    except OSError:
        pass
