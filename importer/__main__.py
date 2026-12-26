"""Command line interface for the ENEM importer.

python -m importer discover --year 2024
python -m importer import --year 2024
python -m importer import --year 2024 --booklet ENEM-2024-REGULAR-D1-CD1-AZUL
python -m importer import --all
python -m importer validate-database
python -m importer stats
python -m importer audit
python -m importer verify-sources --limit 25
python -m importer rekey-booklets [--apply]
python -m importer prune-stale-booklets [--apply]
python -m importer refresh-text [--year 2013] [--apply]
python -m importer merge-duplicates [--year 2013] [--apply]
python -m importer prune-assets [--apply]
python -m importer taxonomy manifest.json --reviewed-by "Curator Name"
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.core.storage import build_storage
from app.database.session import SessionLocal, init_db
from app.models.entities import ExamBooklet
from importer.catalog import catalogued_years_with_files, load_year
from importer.http_client import OfficialHttpClient
from importer.pipeline import ImportPipeline

logger = logging.getLogger("importer")


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def _build_pipeline(session):
    settings = get_settings()
    client = OfficialHttpClient(
        cache_dir=Path("data/cache"),
        max_retries=settings.importer_max_retries,
        delay_between_requests=settings.importer_delay_seconds,
    )
    return ImportPipeline(session, storage=build_storage(settings), http_client=client)


def cmd_import(args: argparse.Namespace) -> int:
    init_db()
    if args.all:
        years = catalogued_years_with_files()
    elif args.year:
        years = [args.year]
    else:
        logger.error("specify --year YYYY or --all")
        return 2

    overall: list[dict] = []
    failures = 0
    done: set[str] = set()
    if args.skip_imported:
        with SessionLocal() as session:
            done = set(session.scalars(select(ExamBooklet.stable_key).join(ExamBooklet.occurrences).distinct()))

    for year in years:
        try:
            targets = load_year(year)
        except (FileNotFoundError, ValueError) as exc:
            logger.error("year %s: %s", year, exc)
            failures += 1
            continue

        if args.booklet:
            targets = [t for t in targets if t.stable_key == args.booklet]
            if not targets:
                logger.error("booklet %s not found in catalogue for %s", args.booklet, year)
                return 2
        targets = [t for t in targets if t.stable_key not in done]
        if args.limit:
            targets = targets[: args.limit]

        logger.info("year %s: %s booklet(s) to import", year, len(targets))
        for target in targets:
            session = SessionLocal()
            try:
                pipeline = _build_pipeline(session)
                stats = pipeline.import_booklet(target)
                overall.append(stats.as_dict())
                logger.info(
                    "%s -> extracted=%s created=%s updated=%s published=%s review=%s assets=%s",
                    target.stable_key,
                    stats.questions_extracted,
                    stats.questions_created,
                    stats.questions_updated,
                    stats.published,
                    stats.needs_review,
                    stats.assets_stored,
                )
            except Exception as exc:  # noqa: BLE001 - one booklet must not stop the run
                failures += 1
                logger.error("failed %s: %s", target.stable_key, exc)
                overall.append({"booklet": target.stable_key, "error": str(exc)})
            finally:
                session.close()

    print(json.dumps({"results": overall, "failures": failures}, ensure_ascii=False, indent=2))
    return 1 if failures else 0


def cmd_discover(args: argparse.Namespace) -> int:
    """Delegates to the existing discovery script, which reads the INEP pages."""
    from scripts import discover_sources

    argv = ["discover_sources.py"]
    if args.all:
        argv.append("--all")
    elif args.year:
        argv += ["--year", str(args.year)]
    sys.argv = argv
    return int(discover_sources.main() or 0)


def cmd_validate_database(args: argparse.Namespace) -> int:
    from importer.integrity import run_integrity_checks

    init_db()
    session = SessionLocal()
    try:
        report = run_integrity_checks(session)
    finally:
        session.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_stats(args: argparse.Namespace) -> int:
    from importer.integrity import dataset_stats

    init_db()
    session = SessionLocal()
    try:
        print(json.dumps(dataset_stats(session), ensure_ascii=False, indent=2))
    finally:
        session.close()
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    from importer.integrity import audit_report

    init_db()
    session = SessionLocal()
    try:
        print(json.dumps(audit_report(session), ensure_ascii=False, indent=2))
    finally:
        session.close()
    return 0


def cmd_coverage(args: argparse.Namespace) -> int:
    from importer.coverage import render

    init_db()
    session = SessionLocal()
    try:
        print(render(session))
    finally:
        session.close()
    return 0


def cmd_taxonomy(args: argparse.Namespace) -> int:
    from importer.taxonomy import import_taxonomy_manifest

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    init_db()
    with SessionLocal.begin() as session:
        result = import_taxonomy_manifest(
            session,
            manifest,
            reviewed_by=args.reviewed_by,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_verify_sources(args: argparse.Namespace) -> int:
    from importer.source_validation import verify_local_source_documents

    init_db()
    session = SessionLocal()
    try:
        report = verify_local_source_documents(
            session,
            project_root=Path.cwd(),
            limit=args.limit,
        )
    finally:
        session.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_verify_questions(args: argparse.Namespace) -> int:
    from importer.question_health import verify_published_questions

    settings = get_settings()
    init_db()
    with SessionLocal() as session:
        report = verify_published_questions(
            session,
            assets_dir=Path(settings.assets_dir),
            assets_base_url=settings.assets_base_url,
            local_assets=settings.storage_backend.lower() == "local",
            batch_size=args.batch_size,
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_quarantine_published(args: argparse.Namespace) -> int:
    from importer.question_health import quarantine_invalid_published

    init_db()
    with SessionLocal.begin() as session:
        report = quarantine_invalid_published(session, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_prune_stale_booklets(args: argparse.Namespace) -> int:
    from importer.maintenance import prune_stale_booklets

    init_db()
    with SessionLocal.begin() as session:
        report = prune_stale_booklets(session, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_rekey_booklets(args: argparse.Namespace) -> int:
    from importer.maintenance import rekey_renamed_booklets

    init_db()
    with SessionLocal.begin() as session:
        report = rekey_renamed_booklets(session, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not report["problems"] else 1


def _for_each_edition(args: argparse.Namespace, work, progress) -> int:
    """Run ``work`` on the editions asked for and print what it reports about each."""
    from sqlalchemy import select

    from app.models.entities import Exam

    init_db()
    query = select(Exam.id).order_by(Exam.year, Exam.application)
    if args.year:
        query = query.where(Exam.year == args.year)
    with SessionLocal() as session:
        exam_ids = session.scalars(query).all()

    editions = []
    for exam_id in exam_ids:
        # One transaction per edition: questions are never shared between them.
        with SessionLocal.begin() as session:
            report = work(session, session.get(Exam, exam_id), apply=args.apply)
        logger.info("%s: %s", report["edition"], progress(report))
        editions.append(report)
    print(json.dumps({"applied": args.apply, "editions": editions}, ensure_ascii=False, indent=2))
    return 1 if any(report["left_alone"] for report in editions) else 0


def cmd_refresh_text(args: argparse.Namespace) -> int:
    from importer.text_refresh import refresh_edition

    return _for_each_edition(
        args, refresh_edition, lambda report: f"{report['updated']} of {report['questions']} question(s) to correct"
    )


def cmd_merge_duplicates(args: argparse.Namespace) -> int:
    from importer.deduplication.merger import merge_edition

    return _for_each_edition(
        args, merge_edition, lambda report: f"{report['copies_joined']} copies of {report['repeated_questions']}"
    )


def cmd_prune_assets(args: argparse.Namespace) -> int:
    from importer.maintenance import prune_unused_assets

    settings = get_settings()
    if settings.storage_backend.lower() != "local":
        raise ValueError("prune-assets only looks at files kept on disk (STORAGE_BACKEND=local)")
    init_db()
    with SessionLocal() as session:
        report = prune_unused_assets(session, Path(settings.assets_dir), apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_issue_key(args: argparse.Namespace) -> int:
    from app.security.api_keys import issue_api_key

    name = args.name.strip()
    if not name or len(name) > 120:  # what the review log keeps of it
        raise ValueError("key name must contain 1-120 characters")
    scopes = [scope.strip() for scope in args.scopes.split(",") if scope.strip()]
    allowed_scopes = {"read", "write", "admin"}
    if not scopes or len(set(scopes)) != len(scopes) or not set(scopes) <= allowed_scopes:
        raise ValueError("scopes must be unique values from: read, write, admin")
    settings = get_settings()
    if len(settings.api_key_pepper) < 32 or settings.api_key_pepper == "dev-only-pepper-change-me":
        raise ValueError("set an API_KEY_PEPPER of at least 32 characters before issuing API keys")

    init_db()
    with SessionLocal.begin() as session:
        issued = issue_api_key(
            session,
            name=name,
            pepper=settings.api_key_pepper,
            scopes=",".join(scopes),
        )
        secret = issued.plaintext
        prefix = issued.prefix

    print(
        json.dumps(
            {"name": name, "prefix": prefix, "scopes": scopes, "api_key": secret},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m importer", description="ENEM data importer")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    discover = sub.add_parser("discover", help="discover official documents from INEP pages")
    discover.add_argument("--year", type=int)
    discover.add_argument("--all", action="store_true")
    discover.set_defaults(func=cmd_discover)

    cov = sub.add_parser("coverage", help="per-year coverage of every ENEM edition")
    cov.set_defaults(func=cmd_coverage)

    imp = sub.add_parser("import", help="import booklets into the database")
    imp.add_argument("--year", type=int)
    imp.add_argument("--all", action="store_true")
    imp.add_argument("--booklet", help="stable key of a single booklet")
    imp.add_argument("--limit", type=int, help="import at most N booklets per year")
    imp.add_argument("--skip-imported", action="store_true", help="resume: leave out booklets that have questions")
    imp.set_defaults(func=cmd_import)

    validate = sub.add_parser("validate-database", help="run integrity checks over the dataset")
    validate.set_defaults(func=cmd_validate_database)

    stats = sub.add_parser("stats", help="print dataset statistics computed from the database")
    stats.set_defaults(func=cmd_stats)

    audit = sub.add_parser("audit", help="print the post-import audit report")
    audit.set_defaults(func=cmd_audit)

    taxonomy = sub.add_parser(
        "taxonomy",
        help="import source-backed, human-reviewed taxonomy definitions and question links",
    )
    taxonomy.add_argument("manifest", type=Path)
    taxonomy.add_argument("--reviewed-by", required=True)
    taxonomy.set_defaults(func=cmd_taxonomy)

    source_check = sub.add_parser(
        "verify-sources",
        help="stream cached PDFs and compare them with recorded SHA-256 and byte size",
    )
    source_check.add_argument("--limit", type=_positive_int)
    source_check.set_defaults(func=cmd_verify_sources)

    question_check = sub.add_parser(
        "verify-questions",
        help="check every published question through API serialization and local assets",
    )
    question_check.add_argument("--batch-size", type=_positive_int, default=100)
    question_check.set_defaults(func=cmd_verify_questions)

    quarantine = sub.add_parser(
        "quarantine-published",
        help="move cancelled, area-less or unreadable published questions to review (dry run by default)",
    )
    quarantine.add_argument("--apply", action="store_true", help="write audited status changes")
    quarantine.set_defaults(func=cmd_quarantine_published)

    prune = sub.add_parser(
        "prune-stale-booklets",
        help="remove booklets the catalogue no longer lists (dry run by default)",
    )
    prune.add_argument("--apply", action="store_true", help="delete them and write audit entries")
    prune.set_defaults(func=cmd_prune_stale_booklets)

    rekey = sub.add_parser(
        "rekey-booklets",
        help="move booklets whose exam PDF the catalogue now lists under another key (dry run by default)",
    )
    rekey.add_argument("--apply", action="store_true", help="move them, keeping question ids, and write audit entries")
    rekey.set_defaults(func=cmd_rekey_booklets)

    refresh = sub.add_parser(
        "refresh-text",
        help="correct stored questions to what the extractor reads today, keeping their ids (dry run by default)",
    )
    refresh.add_argument("--year", type=int)
    refresh.add_argument("--apply", action="store_true", help="write the corrections and one audit entry for each")
    refresh.set_defaults(func=cmd_refresh_text)

    merge = sub.add_parser(
        "merge-duplicates",
        help="join the copies of a question into one, whose id the others then lead to (dry run by default)",
    )
    merge.add_argument("--year", type=int)
    merge.add_argument("--apply", action="store_true", help="join them and write one audit entry for each copy")
    merge.set_defaults(func=cmd_merge_duplicates)

    prune_assets = sub.add_parser(
        "prune-assets",
        help="delete the image files no question uses any more (dry run by default)",
    )
    prune_assets.add_argument("--apply", action="store_true", help="delete the files")
    prune_assets.set_defaults(func=cmd_prune_assets)

    issue_key = sub.add_parser(
        "issue-key",
        help="create an API key; plaintext is printed once, so protect terminal output",
    )
    issue_key.add_argument("--name", required=True)
    issue_key.add_argument("--scopes", required=True, help="comma-separated: read,write,admin")
    issue_key.set_defaults(func=cmd_issue_key)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
