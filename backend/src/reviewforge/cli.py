"""CLI entry point."""

from __future__ import annotations

import argparse
import sys


def main() -> None:
    parser = argparse.ArgumentParser(prog="reviewforge", description="ReviewForge CLI")
    parser.add_argument("--config", default=None, help="Path to reviewforge.yaml")
    sub = parser.add_subparsers(dest="command")

    # serve
    serve_parser = sub.add_parser("serve", help="Start the API server")
    serve_parser.add_argument("--host", default=None, help="Override host")
    serve_parser.add_argument("--port", type=int, default=None, help="Override port")
    serve_parser.add_argument("--dev", action="store_true", help="Dev mode with hot reload")
    serve_parser.add_argument("--mock", action="store_true", help="Mock mode (no real LLM/GitHub)")

    # spec-check
    sub.add_parser("spec-check", help="Validate spec and config integrity")

    recovery = sub.add_parser("supply-finding-evidence", help="Queue supplemental evidence for one review finding")
    recovery.add_argument("--state-dir", required=True, help="Review delivery state directory used by the frozen run")
    recovery.add_argument("--run-id", required=True)
    recovery.add_argument("--finding-id", required=True)
    recovery.add_argument("--finding-revision", type=int, required=True)
    recovery.add_argument("--gap-verdict-id", required=True, help="Current needs_evidence or revise verdict ID")
    recovery.add_argument("--disputed-premise", help="Premise of the existing comment that the document supports")
    recovery.add_argument("--document", required=True, help="Local UTF-8 capture of the external document")
    recovery.add_argument("--source-url", required=True)
    recovery.add_argument("--source-revision", required=True)
    recovery.add_argument("--sha256", required=True, help="Expected SHA-256 digest of the exact document bytes")

    args = parser.parse_args()

    if args.command == "serve":
        import uvicorn

        from reviewforge.app import create_app

        if args.mock:
            import os

            os.environ["REVIEWFORGE_MOCK"] = "1"

        app = create_app(config_path=args.config)

        host = args.host or "127.0.0.1"
        port = args.port or 8000

        if args.dev:
            uvicorn.run(
                "reviewforge.app:create_app",
                host=host,
                port=port,
                reload=True,
                factory=True,
            )
        else:
            uvicorn.run(app, host=host, port=port)

    elif args.command == "supply-finding-evidence":
        import json

        from reviewforge.review_delivery.recovery import FindingRevisionConflictError, supply_recovery_evidence

        try:
            receipt = supply_recovery_evidence(
                args.state_dir,
                args.run_id,
                args.finding_id,
                finding_revision=args.finding_revision,
                gap_verdict_id=args.gap_verdict_id,
                document_path=args.document,
                source_url=args.source_url,
                source_revision=args.source_revision,
                sha256=args.sha256,
                disputed_premise=args.disputed_premise,
            )
        except FindingRevisionConflictError as exc:
            conflict = {"status": "conflict", "error_code": "stale_finding_revision", **exc.current_finding}
            print(json.dumps(conflict, ensure_ascii=False), file=sys.stderr)
            raise SystemExit(2) from exc
        except (OSError, ValueError) as exc:
            recovery.error(str(exc))
        print(json.dumps(receipt, ensure_ascii=False))

    elif args.command == "spec-check":
        from reviewforge.core.config import ReviewForgeConfig
        from reviewforge.core.specs import build_registry

        cfg = ReviewForgeConfig.load(args.config)
        registry = build_registry()

        errors = registry.validate()

        # Check config
        if not cfg.github.token:
            errors.append("GITHUB_TOKEN not set")
        if not cfg.llm.api_key:
            errors.append("LLM_API_KEY not set")

        # Check skills dir
        from pathlib import Path

        skills_path = Path(cfg.skills_dir)
        if skills_path.exists():
            skill_count = len(list(skills_path.glob("*/SKILL.md")))
            print(f"Skills found: {skill_count}")
        else:
            print(f"Skills dir not found: {cfg.skills_dir}")

        if errors:
            print("Spec validation FAILED:")
            for e in errors:
                print(f"  - {e}")
            sys.exit(1)
        else:
            print(
                f"Spec validation OK: {len(registry.agents)} agents, {len(registry.tools)} tools, {len(registry.skills)} skills"  # noqa: E501
            )
            print(f"Config: model={cfg.llm.model}, reviewers={len(cfg.reviewers)}")

    else:
        parser.print_help()
