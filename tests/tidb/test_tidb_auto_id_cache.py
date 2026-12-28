import re
from unittest import mock

from django.core.checks import Tags, run_checks
from django.db import models, connection
from django.db.utils import DatabaseError
from django.test import TransactionTestCase
from django.test.utils import isolate_apps

from django_tidb.checks import check_auto_id_cache

AUTO_ID_CACHE_PATTERN = re.compile(r"\/\*T!\[auto_id_cache\] AUTO_ID_CACHE=(\d+) \*\/")


class TiDBAutoIDCacheTests(TransactionTestCase):
    available_apps = ["tidb"]

    def get_auto_id_cache_info(self, table):
        with connection.cursor() as cursor:
            cursor.execute(
                # It seems that SHOW CREATE TABLE is the only way to get the auto_random info.
                # Use parameterized query will add quotes to the table name, which will cause syntax error.
                f"SHOW CREATE TABLE {table}",
            )
            row = cursor.fetchone()
            if row is None:
                return None
            match = AUTO_ID_CACHE_PATTERN.search(row[1])
            if match:
                return match.groups()[0]
            return None

    @isolate_apps("tidb")
    def test_create_table_with_tidb_auto_id_cache_1(self):
        class AutoIDCacheNode1(models.Model):
            title = models.CharField(max_length=255)

            class Meta:
                app_label = "tidb"
                tidb_auto_id_cache = 1

        with connection.schema_editor() as editor:
            editor.create_model(AutoIDCacheNode1)
        self.assertEqual(
            self.get_auto_id_cache_info(AutoIDCacheNode1._meta.db_table), "1"
        )

    @isolate_apps("tidb")
    def test_create_table_with_tidb_auto_id_cache_non_1(self):
        class AutoIDCacheNode2(models.Model):
            title = models.CharField(max_length=255)

            class Meta:
                app_label = "tidb"
                tidb_auto_id_cache = 10

        with connection.schema_editor() as editor:
            editor.create_model(AutoIDCacheNode2)
        self.assertEqual(
            self.get_auto_id_cache_info(AutoIDCacheNode2._meta.db_table), "10"
        )

    @isolate_apps("tidb")
    def test_create_table_with_invalid_tidb_auto_id_cache(self):
        # The value is put into the DDL, so anything but an integer is
        # rejected before any SQL runs.
        values = ["invalid", "10", "1; DROP TABLE t", 1.5, True]
        for i, value in enumerate(values):
            with self.subTest(value=value):
                model = type(
                    "AutoIDCacheNode3_%d" % i,
                    (models.Model,),
                    {
                        "title": models.CharField(max_length=255),
                        "Meta": type(
                            "Meta",
                            (),
                            {"app_label": "tidb", "tidb_auto_id_cache": value},
                        ),
                        "__module__": __name__,
                    },
                )
                msg = "Meta.tidb_auto_id_cache must be an integer, not %r." % (value,)
                with self.assertRaisesMessage(ValueError, msg):
                    with connection.schema_editor() as editor:
                        editor.create_model(model)
                self.assertNotIn(
                    model._meta.db_table, connection.introspection.table_names()
                )

    @isolate_apps("tidb")
    def test_create_table_without_tidb_auto_id_cache(self):
        class AutoIDCacheNode4(models.Model):
            title = models.CharField(max_length=255)

            class Meta:
                app_label = "tidb"

        with connection.schema_editor() as editor:
            editor.create_model(AutoIDCacheNode4)
        self.assertIsNone(self.get_auto_id_cache_info(AutoIDCacheNode4._meta.db_table))


class TiDBAutoIDCacheCheckTests(TransactionTestCase):
    available_apps = ["tidb"]
    table = "tidb_autoidcache"

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS %s" % self.table)
        super().tearDown()

    def make_model(self, **options):
        meta = type("Meta", (), {"app_label": "tidb", **options})
        attrs = {"__module__": __name__, "Meta": meta}
        return type("AutoIDCache", (models.Model,), attrs)

    def create_table(self, **options):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS %s" % self.table)
        with isolate_apps("tidb"):
            model = self.make_model(**options)
        with connection.schema_editor() as editor:
            editor.create_model(model)

    def check(self, **options):
        with isolate_apps("tidb") as apps:
            self.make_model(**options)
            with mock.patch("django_tidb.checks.apps", apps):
                return check_auto_id_cache(app_configs=None, databases=["default"])

    def alter_table(self, value):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE %s AUTO_ID_CACHE = %d" % (self.table, value))

    def test_mismatch(self):
        for actual, expected in ((1, 100), (100, 1), (100, 200), (100, 0), (0, 1)):
            with self.subTest(actual=actual, expected=expected):
                self.create_table(tidb_auto_id_cache=actual)
                self.assertEqual(self.check(tidb_auto_id_cache=actual), [])
                (warning,) = self.check(tidb_auto_id_cache=expected)
                self.assertEqual(warning.id, "django_tidb.W002")
                self.assertEqual(
                    warning.msg,
                    "tidb_auto_id_cache is %d, but AUTO_ID_CACHE of the table "
                    "'tidb_autoidcache' in the database 'default' is %d."
                    % (expected, actual),
                )
                # Check that the hint is right.
                if 1 in (actual, expected):
                    self.assertIn("Set the option to %d," % actual, warning.hint)
                    with self.assertRaisesMessage(DatabaseError, "between 1 and non-1"):
                        self.alter_table(expected)
                else:
                    self.assertIn("Set it to %d," % actual, warning.hint)
                    with connection.cursor() as cursor:
                        cursor.execute(warning.hint.partition("RunSQL: ")[2])
                    self.assertEqual(self.check(tidb_auto_id_cache=expected), [])

    def test_created_without_the_option(self):
        self.create_table()
        self.assertEqual(self.check(tidb_auto_id_cache=0), [])
        self.assertEqual(len(self.check(tidb_auto_id_cache=1)), 1)

    def test_table_comment(self):
        comment = "/*T![auto_id_cache] AUTO_ID_CACHE=7 */"
        self.create_table(db_table_comment=comment)
        self.assertEqual(self.check(tidb_auto_id_cache=0), [])
        self.create_table(db_table_comment=comment, tidb_auto_id_cache=100)
        self.assertEqual(self.check(tidb_auto_id_cache=100), [])

    def test_no_query(self):
        self.create_table(tidb_auto_id_cache=1)
        with self.assertNumQueries(0):
            self.assertEqual(self.check(), [])
            self.assertEqual(self.check(tidb_auto_id_cache=None), [])
            self.assertEqual(self.check(tidb_auto_id_cache=100, managed=False), [])
            with mock.patch.object(connection, "display_name", "MySQL"):
                self.assertEqual(self.check(tidb_auto_id_cache=100), [])

    def test_table_does_not_exist(self):
        self.assertEqual(self.check(tidb_auto_id_cache=1), [])

    def test_registered(self):
        self.create_table(tidb_auto_id_cache=1)
        with isolate_apps("tidb") as apps:
            self.make_model(tidb_auto_id_cache=100)
            with mock.patch("django_tidb.checks.apps", apps):
                warnings = run_checks(tags=[Tags.database], databases=["default"])
        self.assertEqual([w.id for w in warnings], ["django_tidb.W002"])
