import json
import sys

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from deepgis_xr.apps.web.views.sims import sync_registry


class Command(BaseCommand):
    help = (
        "Reconcile the Sims list with the declared lab desktops and the desktop ports the host "
        "publishes. Reads {\"declared\": [...], \"observed\": [...]} as JSON from a file or stdin."
    )

    def add_arguments(self, parser):
        parser.add_argument("source", nargs="?", default="-", help="JSON file, or - for stdin (default)")
        parser.add_argument("--check", action="store_true",
                            help="Report only; exit 1 if any port or desktop is unaccounted for")
        parser.add_argument("--json", action="store_true", help="Print the report as JSON")

    def handle(self, *args, **options):
        try:
            if options["source"] == "-":
                payload = json.load(sys.stdin)
            else:
                with open(options["source"], encoding="utf-8") as fh:
                    payload = json.load(fh)
        except (OSError, ValueError) as exc:
            raise CommandError(f"Cannot read the payload: {exc}") from exc
        if not isinstance(payload, dict):
            raise CommandError("The payload must be a JSON object.")
        try:
            with transaction.atomic():
                report = sync_registry(payload.get("declared"), payload.get("observed"),
                                       apply=not options["check"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if options["json"]:
            self.stdout.write(json.dumps(report))
        else:
            for line in report["changes"]:
                self.stdout.write(f"change: {line}")
            if report["changes"] or options["check"] or options["verbosity"] > 1:
                for line in report["problems"]:
                    self.stdout.write(f"problem: {line}")
        if options["check"] and report["problems"]:
            sys.exit(1)
