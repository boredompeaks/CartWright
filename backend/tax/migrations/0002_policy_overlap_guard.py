from django.db import migrations, models

CONSTRAINT = "tax_policy_no_overlap"
# Checkout matches places with str.strip(), which takes more than spaces.
BLANKS = r"E' \t\n\r\f\x0b'"

OVERLAPS = f"""
SELECT a.id, a.code, a.version, b.id, b.code, b.version
FROM tax_taxpolicy a JOIN tax_taxpolicy b
  ON a.id < b.id
 AND upper(btrim(a.currency, {BLANKS})) = upper(btrim(b.currency, {BLANKS}))
 AND upper(btrim(a.place_of_supply, {BLANKS})) = upper(btrim(b.place_of_supply, {BLANKS}))
 AND daterange(a.effective_from, a.effective_to, '[]')
  && daterange(b.effective_from, b.effective_to, '[]')
ORDER BY a.id, b.id
"""


def add_guard(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(OVERLAPS)
        pairs = cursor.fetchall()
    if pairs:
        listed = "; ".join(
            f"#{a} {a_code}/{a_version} and #{b} {b_code}/{b_version}"
            for a, a_code, a_version, b, b_code, b_version in pairs
        )
        raise RuntimeError(
            "Overlapping tax policies, nothing was changed. Change the dates of "
            f"(or remove) one of each pair, then migrate again: {listed}"
        )
    schema_editor.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    schema_editor.execute(
        f"ALTER TABLE tax_taxpolicy ADD CONSTRAINT {CONSTRAINT} EXCLUDE USING gist ("
        f"upper(btrim(currency, {BLANKS})) WITH =, "
        f"upper(btrim(place_of_supply, {BLANKS})) WITH =, "
        "daterange(effective_from, effective_to, '[]') WITH &&)"
    )


def drop_guard(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        f"ALTER TABLE tax_taxpolicy DROP CONSTRAINT IF EXISTS {CONSTRAINT}"
    )


class Migration(migrations.Migration):
    dependencies = [("tax", "0001_initial")]

    operations = [
        migrations.AlterField(
            model_name="taxpolicy",
            name="effective_from",
            field=models.DateField(
                help_text=(
                    "First day charged. A day starts at 00:00 in the server's "
                    "TIME_ZONE (default UTC, which is 05:30 IST)."
                )
            ),
        ),
        migrations.AlterField(
            model_name="taxpolicy",
            name="effective_to",
            field=models.DateField(
                blank=True,
                help_text="Last day charged, on the same clock; blank = open-ended.",
                null=True,
            ),
        ),
        migrations.RunPython(add_guard, drop_guard),
    ]
