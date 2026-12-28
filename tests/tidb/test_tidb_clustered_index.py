from unittest import mock

from django.core.checks import Tags, run_checks
from django.db import connection, migrations, models
from django.db.migrations.state import ModelState, ProjectState
from django.db.utils import DatabaseError
from django.test import TransactionTestCase
from django.test.utils import isolate_apps

from django_tidb.checks import check_clustered_index
from django_tidb.fields import BigAutoRandomField


class TiDBClusteredIndexTests(TransactionTestCase):
    available_apps = ["tidb"]
    table = "tidb_clustered"

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS %s" % self.table)
        super().tearDown()

    def create_table(self, fields=None, **options):
        fields = fields or [("id", models.BigAutoField(primary_key=True))]
        migration = migrations.Migration("clustered", "tidb")
        migration.operations = [migrations.CreateModel("Clustered", fields, options)]
        with connection.schema_editor() as editor:
            return migration.apply(ProjectState(), editor)

    def is_clustered(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tidb_pk_type FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                [self.table],
            )
            return {"CLUSTERED": True, "NONCLUSTERED": False}[cursor.fetchone()[0]]

    def drop_table(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE %s" % self.table)

    def test_primary_keys(self):
        for primary_key in (
            [("id", models.BigAutoField(primary_key=True))],
            [("id", models.UUIDField(primary_key=True))],
            [
                ("pk", models.CompositePrimaryKey("a", "b")),
                ("a", models.IntegerField()),
                ("b", models.IntegerField()),
            ],
        ):
            for clustered in (True, False):
                with self.subTest(primary_key=primary_key, clustered=clustered):
                    self.create_table(primary_key, tidb_clustered_index=clustered)
                    self.assertIs(self.is_clustered(), clustered)
                    self.drop_table()

    def test_default(self):
        """Without the option, tidb_enable_clustered_index decides."""
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@tidb_enable_clustered_index")
            default = cursor.fetchone()[0]
            self.addCleanup(connection.close)
            for value in ("ON", "OFF"):
                with self.subTest(value=value):
                    cursor.execute(
                        "SET SESSION tidb_enable_clustered_index = %s", [value]
                    )
                    self.create_table()
                    self.assertIs(self.is_clustered(), value == "ON")
                    self.drop_table()
            cursor.execute("SET SESSION tidb_enable_clustered_index = %s", [default])

    def test_next_table_is_not_affected(self):
        state = ProjectState()
        for name, options in (
            ("First", {"tidb_clustered_index": False}),
            ("Second", {}),
        ):
            state.add_model(
                ModelState(
                    "tidb",
                    name,
                    [("id", models.BigAutoField(primary_key=True))],
                    options,
                )
            )
        with connection.schema_editor(collect_sql=True) as editor:
            for name in ("First", "Second"):
                editor.create_model(state.apps.get_model("tidb", name))
        first, second = editor.collected_sql
        self.assertIn("PRIMARY KEY NONCLUSTERED", first)
        self.assertNotIn("CLUSTERED", second)

    def test_invalid_value(self):
        for value in ("NONCLUSTERED", 0, 1):
            with self.subTest(value=value):
                with self.assertRaisesMessage(
                    ValueError, "Meta.tidb_clustered_index must be True or False"
                ):
                    self.create_table(tidb_clustered_index=value)
        self.assertNotIn(self.table, connection.introspection.table_names())

    def test_auto_random_needs_clustered_index(self):
        field = BigAutoRandomField(primary_key=True, shard_bits=5, range=64)
        with self.assertRaisesMessage(DatabaseError, "clustered primary key"):
            self.create_table([("id", field)], tidb_clustered_index=False)
        self.assertNotIn(self.table, connection.introspection.table_names())

    def test_move_primary_key(self):
        before = self.create_table(
            [
                ("old", models.IntegerField(primary_key=True)),
                ("new", models.IntegerField()),
            ],
            tidb_clustered_index=False,
        )
        migration = migrations.Migration("move", "tidb")
        migration.operations = [
            migrations.AlterField("clustered", "old", models.IntegerField()),
            migrations.AlterField(
                "clustered", "new", models.IntegerField(primary_key=True)
            ),
        ]
        with connection.schema_editor() as editor:
            migration.apply(before, editor)
        with connection.cursor() as cursor:
            self.assertEqual(
                connection.introspection.get_primary_key_columns(cursor, self.table),
                ["new"],
            )


class TiDBClusteredIndexCheckTests(TransactionTestCase):
    available_apps = ["tidb"]

    def make_model(self, **options):
        meta = type("Meta", (), {"app_label": "tidb", **options})
        attrs = {"__module__": __name__, "Meta": meta}
        return type("Clustered", (models.Model,), attrs)

    def create_table(self, **options):
        with isolate_apps("tidb"):
            model = self.make_model(**options)
        with connection.schema_editor() as editor:
            editor.create_model(model)
        self.addCleanup(self.drop_table, model)

    def drop_table(self, model):
        with connection.schema_editor() as editor:
            editor.delete_model(model)

    def check(self, **options):
        with isolate_apps("tidb") as apps:
            self.make_model(**options)
            with mock.patch("django_tidb.checks.apps", apps):
                return check_clustered_index(app_configs=None, databases=["default"])

    def test_mismatch(self):
        for clustered, pk_type in ((True, "CLUSTERED"), (False, "NONCLUSTERED")):
            with self.subTest(table=pk_type):
                self.create_table(tidb_clustered_index=clustered)
                self.assertEqual(self.check(tidb_clustered_index=clustered), [])
                (warning,) = self.check(tidb_clustered_index=not clustered)
                self.assertEqual(warning.id, "django_tidb.W001")
                self.assertEqual(
                    warning.msg,
                    "tidb_clustered_index is %s, but the primary key of the table "
                    "'tidb_clustered' in the database 'default' is %s."
                    % (not clustered, pk_type),
                )
                self.assertIn("Set the option to %s" % clustered, warning.hint)
                self.doCleanups()

    def test_no_query(self):
        self.create_table(tidb_clustered_index=True)
        with self.assertNumQueries(0):
            self.assertEqual(self.check(), [])
            self.assertEqual(self.check(tidb_clustered_index=None), [])
            self.assertEqual(self.check(tidb_clustered_index=False, managed=False), [])
            with mock.patch.object(connection, "display_name", "MySQL"):
                self.assertEqual(self.check(tidb_clustered_index=False), [])

    def test_table_does_not_exist(self):
        self.assertEqual(self.check(tidb_clustered_index=False), [])

    def test_registered(self):
        self.create_table(tidb_clustered_index=True)
        with isolate_apps("tidb") as apps:
            self.make_model(tidb_clustered_index=False)
            with mock.patch("django_tidb.checks.apps", apps):
                warnings = run_checks(tags=[Tags.database], databases=["default"])
        self.assertEqual([w.id for w in warnings], ["django_tidb.W001"])
