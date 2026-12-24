"""Command line: ``akoflow-upload [run|validate|verify] ...``

Progress goes to stderr; a one-line JSON result goes to stdout so an orchestrator can
parse it. Exit codes: 0 complete · 1 some object failed/conflicted (or verify found
differences) · 2 invalid configuration · 3 nothing selected.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

from . import TOOL_NAME, __version__
from .config import load_file, parse_destination_uri, resolve, set_path
from .errors import PreparationError, UploadError, UsageError
from .pipeline import EXIT_FAILED, EXIT_OK, EXIT_USAGE, default_log, run

COMMANDS = ("run", "validate", "verify")


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="YAML/JSON configuration file (env: AKOFLOW_UPLOAD_CONFIG_FILE)")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="override one option, e.g. --set transfer.if_exists=skip (repeatable)")
    p.add_argument("--driver", choices=["local", "s3", "gcs", "dataverse"])
    p.add_argument("--destination", metavar="URI", help="s3://bucket/prefix, gs://bucket/prefix or a local path")
    p.add_argument("--prefix", help="destination prefix (template variables allowed)")
    p.add_argument("--source-dir", help="directory to publish from (default: current directory)")
    p.add_argument("--include", action="append", default=[], metavar="GLOB")
    p.add_argument("--exclude", action="append", default=[], metavar="GLOB")
    p.add_argument("--file", dest="files", action="append", default=[], metavar="PATH",
                   help="explicit file or directory to publish (must exist)")
    p.add_argument("--runtime-selection", metavar="FILE", help="selection written by the activity at run time")
    p.add_argument("--if-exists", choices=["fail", "skip", "overwrite"])
    p.add_argument("--layout", choices=["path", "content-addressed"])
    p.add_argument("--workers", type=int)
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="prepare everything and write a plan; send nothing")
    p.add_argument("--keep-staging", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="akoflow-upload", description="Publish scientific data from an AkôFlow "
                                     "activity workspace with integrity verification and provenance.")
    parser.add_argument("--version", action="version", version=f"{TOOL_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command")
    _add_common(sub.add_parser("run", help="upload (default command)"))
    _add_common(sub.add_parser("validate", help="validate the configuration and exit"))
    verify = sub.add_parser("verify", help="re-check a previous upload against its manifest")
    verify.add_argument("--manifest", required=True)
    verify.add_argument("--source-dir", help="also re-hash local files found here")
    return parser


def collect_overrides(args) -> dict:
    overrides: dict = {}
    if args.destination:
        overrides["destination"] = parse_destination_uri(args.destination)
    if args.driver:
        overrides.setdefault("destination", {})["driver"] = args.driver
    if args.prefix is not None:
        overrides.setdefault("destination", {})["prefix"] = args.prefix
    if args.source_dir:
        overrides["source_dir"] = args.source_dir
    selection = {}
    for key in ("include", "exclude", "files"):
        if getattr(args, key):
            selection[key] = list(getattr(args, key))
    if args.runtime_selection:
        selection["runtime_file"] = args.runtime_selection
    if args.allow_empty:
        selection["allow_empty"] = True
    if selection:
        overrides["selection"] = selection
    transfer = {}
    if args.if_exists:
        transfer["if_exists"] = args.if_exists
    if args.layout:
        transfer["layout"] = args.layout
    if args.workers is not None:
        transfer["workers"] = args.workers
    if transfer:
        overrides["transfer"] = transfer
    if args.dry_run:
        overrides["dry_run"] = True
    if args.keep_staging:
        overrides["keep_staging"] = True
    for item in args.set:
        key, sep, value = item.partition("=")
        if not sep:
            raise UsageError(f"--set expects KEY=VALUE, got {item!r}")
        set_path(overrides, key.strip(), value)
    return overrides


def load_configuration(args, env: dict) -> tuple:
    sources = [{"kind": "defaults"}]
    file_config = None
    config_file = args.config or env.get("AKOFLOW_UPLOAD_CONFIG_FILE")
    if config_file:
        file_config, digest = load_file(config_file)
        sources.append({"kind": "file", "path": config_file, "sha256": digest})
    env_text = env.get("AKOFLOW_UPLOAD_CONFIG")
    if env_text:
        import hashlib

        sources.append({"kind": "env", "name": "AKOFLOW_UPLOAD_CONFIG",
                        "sha256": hashlib.sha256(env_text.encode("utf-8")).hexdigest()})
    overrides = collect_overrides(args)
    if env.get("AKOFLOW_UPLOAD_DRY_RUN", "").lower() in ("1", "true", "yes"):
        overrides["dry_run"] = True
        sources.append({"kind": "env", "name": "AKOFLOW_UPLOAD_DRY_RUN"})
    if overrides:
        sources.append({"kind": "cli", "overrides": overrides})
    return resolve(file_config, env_text, overrides), sources


def main(argv: Optional[list] = None, env: Optional[dict] = None, clients: Optional[dict] = None) -> int:
    env = dict(os.environ) if env is None else env
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in COMMANDS + ("-h", "--help", "--version"):
        argv = ["run"] + argv
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if exc.code in (0, None) else EXIT_USAGE
    try:
        if args.command == "verify":
            from .verify import verify_manifest

            return verify_manifest(args.manifest, env, source_dir=args.source_dir, clients=clients)
        config, sources = load_configuration(args, env)
        from .hub import check_identity

        check_identity(config, env)
        if args.command == "validate":
            print(json.dumps({"valid": True, "driver": config["destination"]["driver"]}))
            default_log("Configuration is valid.")
            return EXIT_OK
        result = run(config, env, config_sources=sources, clients=clients)
        print(json.dumps({"complete": result.manifest.get("complete", False), "mode": result.manifest.get("mode"),
                          "manifest": result.manifest_path, "summary": result.manifest.get("summary")}))
        return result.exit_code
    except UsageError as error:
        default_log(f"ERROR (configuration): {error}")
        return EXIT_USAGE
    except PreparationError as error:
        default_log(f"ERROR (preparation, nothing was uploaded): {error}")
        return EXIT_FAILED
    except UploadError as error:
        default_log(f"ERROR: {type(error).__name__}: {error}")
        return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
