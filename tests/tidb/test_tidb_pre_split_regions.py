from django.db import connection, migrations, models
from django.db.migrations.state import ProjectState
from django.db.utils import DatabaseError
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import isolate_apps

from django_tidb.checks import check_pre_split_regions
from django_tidb.fields import BigAutoRandomField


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
            (None, {"tidb_pre_split_regions": 4, "tidb_shard_row_id_bits": 4}),
            (None, {"tidb_pre_split_regions": 3, "managed": False}),
        ):
            with self.subTest(pk=pk, options=options):
                self.assertEqual(self.check(pk, **options), [])

    def test_no_effect(self):
        for options in ({}, {"tidb_clustered_index": False}):
            with self.subTest(options=options):
                (error,) = self.check(tidb_pre_split_regions=3, **options)
                self.assertEqual(error.id, "django_tidb.E010")
                self.assertIn("has no effect", error.msg)

    def test_larger_than_shard_bits(self):
        for pk, options, bits in (
            (auto_random(), {}, 5),
            (None, {"tidb_shard_row_id_bits": 4}, 4),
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
            tidb_shard_row_id_bits=4,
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
            tidb_shard_row_id_bits=4,
            tidb_pre_split_regions=2,
        )
        self.assertEqual(self.get_sharding(), "SHARD_BITS=4")

    def test_auto_random(self):
        self.create_table(auto_random(), tidb_pre_split_regions=2)
        self.assertIn("PK_AUTO_RANDOM_BITS=5", self.get_sharding())

    def test_clustered_index(self):
        with self.assertRaisesMessage(DatabaseError, "shard_row_id_bits"):
            self.create_table(tidb_clustered_index=True, tidb_shard_row_id_bits=4)
        self.assertNotIn(self.table, connection.introspection.table_names())

    def test_invalid_values(self):
        for option in ("tidb_shard_row_id_bits", "tidb_pre_split_regions"):
            for value in (-1, 16, "4", True, 1.5):
                with self.subTest(option=option, value=value):
                    with self.assertRaisesMessage(
                        ValueError,
                        "Meta.%s must be an integer between 0 and 15" % option,
                    ):
                        self.create_table(tidb_clustered_index=False, **{option: value})
