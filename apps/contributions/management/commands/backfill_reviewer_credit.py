"""Credit assigned reviewers for reviews verified before they were credited.

    python manage.py backfill_reviewer_credit --dry-run
    python manage.py backfill_reviewer_credit

Safe to run more than once: it only writes what is missing.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.contributions.services import backfill_reviewer_contributions


class Command(BaseCommand):
    help = (
        "Write the Validation credit assigned reviewers have earned on parts "
        "they reviewed that a Lead has since verified."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many records would be written, and write none.",
        )

    def handle(self, *args, dry_run: bool = False, **options):
        written = backfill_reviewer_contributions(dry_run=dry_run)
        if dry_run:
            self.stdout.write(f"Would write {written} reviewer credit record(s).")
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Wrote {written} reviewer credit record(s).")
            )
