from django.db.models import CharField, TextField
from django.db.models.lookups import IContains


@CharField.register_lookup
@TextField.register_lookup
class SubstringMatch(IContains):
    """``icontains``, but ``ILIKE`` on PostgreSQL: Django's ``UPPER(col) LIKE``
    cannot use the raw-column trigram indexes."""

    lookup_name = "substring"

    def get_rhs_op(self, connection, rhs):
        return connection.operators["icontains"] % rhs

    def as_postgresql(self, compiler, connection):
        lhs, lhs_params = compiler.compile(self.lhs)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        return f"{lhs} ILIKE {rhs}", (*lhs_params, *rhs_params)
