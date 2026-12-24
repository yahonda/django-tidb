from unittest import mock

from django.db import connection, migrations, models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ModelState, ProjectState
from django.db.utils import DatabaseError
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import isolate_apps

from django_tidb.checks import check_pre_split_regions
from django_tidb.constraints import ShardRowIdBits
from django_tidb.fields import BigAutoRandomField


def shard(bits=4, name="event_shard"):
    return ShardRowIdBits(bits=bits, name=name)


def auto_random():
    return BigAutoRandomField(primary_key=True, shard_bits=5, range=64)


class PreSplitRegionsCheckTests(SimpleTestCase):
    def check(self, pk=None, **options):
        with isolate_apps("tidb") as isolated:
            meta = type("Meta", (), {"app_label": "tidb", **options})
            pk = pk or models.BigAutoField(primary_key=True)
            type("Event", (models.Model,), {"id": pk, "Meta": meta, "__module__": "x"})
            return check_pre_split_regions([isolated.get_app_config("tidb")])

    def test_valid(self):
        for pk, options in (
            (None, {}),
            (None, {"tidb_pre_split_regions": 0}),
            (auto_random(), {"tidb_pre_split_regions": 5}),
            (None, {"tidb_pre_split_regions": 4, "constraints": [shard(4)]}),
            (None, {"tidb_pre_split_regions": 3, "managed": False}),
        ):
            with self.subTest(pk=pk, options=options):
                self.assertEqual(self.check(pk, **options), [])

    def test_no_effect(self):
        for options in ({}, {"constraints": [shard(0)]}):
            with self.subTest(options=options):
                (error,) = self.check(tidb_pre_split_regions=3, **options)
                self.assertEqual(error.id, "django_tidb.E010")
                self.assertIn("has no effect", error.msg)

    def test_larger_than_shard_bits(self):
        for pk, options, bits in (
            (auto_random(), {}, 5),
            (None, {"constraints": [shard(4)]}, 4),
        ):
            with self.subTest(pk=pk, options=options):
                (error,) = self.check(pk, tidb_pre_split_regions=6, **options)
                self.assertEqual(error.id, "django_tidb.E010")
                self.assertIn(
                    "(6) is larger than the shard bits (%d)" % bits, error.msg
                )

    def test_registered(self):
        from django.core.checks.registry import registry

        self.assertIn(check_pre_split_regions, registry.registered_checks)
        self.assertEqual(check_pre_split_regions(None), [])


class PreSplitRegionsTests(TransactionTestCase):
    available_apps = ["tidb"]
    table = "tidb_event"

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS %s" % self.table)
        super().tearDown()

    def create_table(self, pk=None, collect_sql=False, **options):
        pk = pk or models.BigAutoField(primary_key=True)
        migration = migrations.Migration("event", "tidb")
        migration.operations = [migrations.CreateModel("Event", [("id", pk)], options)]
        with connection.schema_editor(collect_sql=collect_sql) as editor:
            migration.apply(ProjectState(), editor)
        return editor.collected_sql if collect_sql else None

    def get_sharding(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tidb_row_id_sharding_info FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                [self.table],
            )
            return cursor.fetchone()[0]

    def test_sql(self):
        # SHOW CREATE TABLE doesn't show PRE_SPLIT_REGIONS on TiDB v6.5.
        (sql,) = self.create_table(
            collect_sql=True,
            tidb_clustered_index=False,
            constraints=[shard(4)],
            tidb_pre_split_regions=3,
            tidb_auto_id_cache=1,
        )
        self.assertTrue(
            sql.endswith(") AUTO_ID_CACHE 1 SHARD_ROW_ID_BITS 4 PRE_SPLIT_REGIONS 3;"),
            sql,
        )

    def test_shard_row_id_bits(self):
        self.create_table(
            tidb_clustered_index=False,
            constraints=[shard(4)],
            tidb_pre_split_regions=2,
        )
        self.assertEqual(self.get_sharding(), "SHARD_BITS=4")

    def test_auto_random(self):
        self.create_table(auto_random(), tidb_pre_split_regions=2)
        self.assertIn("PK_AUTO_RANDOM_BITS=5", self.get_sharding())

    def test_clustered_index(self):
        with self.assertRaisesMessage(DatabaseError, "shard_row_id_bits"):
            self.create_table(tidb_clustered_index=True, constraints=[shard(4)])
        self.assertNotIn(self.table, connection.introspection.table_names())

    def test_invalid_values(self):
        for value in (-1, 16, "4", True, 1.5):
            with self.subTest(value=value):
                with self.assertRaisesMessage(
                    ValueError,
                    "Meta.tidb_pre_split_regions must be an integer between 0 and 15",
                ):
                    self.create_table(tidb_pre_split_regions=value)


class ShardRowIdBitsTests(SimpleTestCase):
    def test_deconstruct(self):
        path, args, kwargs = shard(4).deconstruct()
        self.assertEqual(path, "django_tidb.constraints.ShardRowIdBits")
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {"name": "event_shard", "bits": 4})
        self.assertEqual(shard(4).clone(), shard(4))

    def test_eq(self):
        self.assertEqual(shard(), mock.ANY)
        self.assertNotEqual(shard(), shard(5))
        self.assertNotEqual(shard(), shard(name="other"))
        self.assertNotEqual(shard(), "event_shard")

    def test_repr(self):
        self.assertEqual(repr(shard()), "<ShardRowIdBits: bits=4 name='event_shard'>")

    def test_invalid_bits(self):
        for bits in (-1, 16, "4", True, 1.5, None):
            with self.subTest(bits=bits):
                with self.assertRaisesMessage(ValueError, "ShardRowIdBits.bits must"):
                    shard(bits)


class ShardRowIdBitsMigrationTests(TransactionTestCase):
    available_apps = ["tidb"]
    table = "tidb_event"

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS %s" % self.table)
        super().tearDown()

    def state(self, *constraints, clustered=False):
        state = ProjectState()
        state.add_model(
            ModelState(
                "tidb",
                "Event",
                [("id", models.BigAutoField(primary_key=True))],
                {
                    "constraints": list(constraints),
                    "indexes": [],
                    "tidb_clustered_index": clustered,
                },
            )
        )
        return state

    def migrate(self, before, *after, reverse=False):
        """
        Run one migration with the changes that makemigrations finds between
        the states. Return its SHARD_ROW_ID_BITS statements.
        """
        operations = []
        for old, new in zip((before, *after), after):
            # The autodetector modifies the states, so pass copies.
            changes = MigrationAutodetector(old.clone(), new.clone())._detect_changes()
            for migration in changes.get("tidb", []):
                operations += migration.operations
        migration = migrations.Migration("shard", "tidb")
        migration.operations = operations
        method = migration.unapply if reverse else migration.apply
        with connection.schema_editor(collect_sql=True) as editor:
            method(before.clone(), editor)
        with connection.schema_editor() as real_editor:
            method(before.clone(), real_editor)
        return [
            sql.partition("SHARD_ROW_ID_BITS")[2].strip(" =;")
            for sql in editor.collected_sql
            if "SHARD_ROW_ID_BITS" in sql
        ]

    def get_sharding(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tidb_row_id_sharding_info FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                [self.table],
            )
            return cursor.fetchone()[0]

    def test_migrate(self):
        none, four, six = self.state(), self.state(shard(4)), self.state(shard(6))
        self.assertEqual(self.migrate(ProjectState(), none), [])
        for before, after, reverse, bits in (
            (none, four, False, 4),
            # One statement, without setting it to 0 first.
            (four, six, False, 6),
            (four, six, True, 4),
            (four, none, False, 0),
            (four, none, True, 4),
            (four, self.state(shard(4, name="renamed")), False, 4),
            (none, four, True, 0),
        ):
            with self.subTest(before=before, after=after, reverse=reverse):
                sql = self.migrate(before, after, reverse=reverse)
                self.assertEqual(sql, [str(bits)])
                self.assertEqual(
                    self.get_sharding(),
                    "SHARD_BITS=%d" % bits if bits else "NOT_SHARDED",
                )

    def test_create_and_change_in_one_migration(self):
        none, four, six = self.state(), self.state(shard(4)), self.state(shard(6))
        for after, sql, sharding in (
            ([four], ["4"], "SHARD_BITS=4"),
            ([four, six], ["4", "6"], "SHARD_BITS=6"),
            ([four, none], ["4", "0"], "NOT_SHARDED"),
        ):
            with self.subTest(after=after):
                self.assertEqual(self.migrate(ProjectState(), *after), sql)
                self.assertEqual(self.get_sharding(), sharding)
                with connection.cursor() as cursor:
                    cursor.execute("DROP TABLE %s" % self.table)

    def test_clustered_table(self):
        """The error of TiDB is raised as it is."""
        before = self.state(clustered=True)
        self.migrate(ProjectState(), before)
        with self.assertRaisesMessage(DatabaseError, "shard_row_id_bits"):
            self.migrate(before, self.state(shard(), clustered=True))

    def test_other_databases_ignore_it(self):
        model = self.state(shard()).apps.get_model("tidb", "Event")
        with mock.patch.object(connection, "display_name", "MySQL"):
            with connection.schema_editor(collect_sql=True) as editor:
                editor.add_constraint(model, shard())
                editor.remove_constraint(model, shard())
        self.assertEqual(editor.collected_sql, [])

    @isolate_apps("tidb")
    def test_two_of_them(self):
        class Event(models.Model):
            class Meta:
                app_label = "tidb"
                constraints = [shard(), shard(name="other")]

        errors = Event.check(databases={"default"})
        self.assertEqual([e.id for e in errors], ["django_tidb.E011"])
