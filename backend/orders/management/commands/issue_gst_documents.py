from django.core.management.base import BaseCommand

from orders.documents import issue_due_documents


class Command(BaseCommand):
    help = "Create the GST invoices and credit notes that are now due."

    def handle(self, *args, **options):
        created = issue_due_documents()
        if options["verbosity"]:
            self.stdout.write(f"{created} document(s) created.")
