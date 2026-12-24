from datetime import timedelta
from unittest import mock

from django.apps import apps
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.state import ProjectState
from django.db.utils import DatabaseError, NotSupportedError
from django.test import (
    SimpleTestCase,
    TransactionTestCase,
    skipUnlessDBFeature,
)
from django.test.utils import isolate_apps

from django_tidb.constraints import TTL, CachedTable, check_cached_tables

CACHE = CachedTable(name="country_cache")


class CachedTableTests(SimpleTestCase):
    def test_deconstruct(self):
        path, args, kwargs = CACHE.deconstruct()
        self.assertEqual(path, "django_tidb.constraints.CachedTable")
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {"name": "country_cache"})

    def test_eq(self):
        self.assertEqual(CACHE, CachedTable(name="country_cache"))
        self.assertNotEqual(CACHE, CachedTable(name="other"))
        self.assertNotEqual(CACHE, "country_cache")

    def test_repr(self):
        self.assertEqual(repr(CACHE), "<CachedTable: name='country_cache'>")


class CachedTableMigrateCheckTests(SimpleTestCase):
    def check(self, *migration_operations, before=(), backwards=False):
        state = ProjectState()
        pk = ("id", models.BigAutoField(primary_key=True))
        migrations.CreateModel(
            "Country", [pk], {"constraints": list(before)}
        ).state_forwards("tidb", state)
        plan = []
        for i, operations in enumerate(migration_operations, 1):
            migration = migrations.Migration("000%d" % i, "tidb")
            migration.operations = operations
            plan.append((migration, backwards))
        check_cached_tables(
            sender=apps.get_app_config("tidb"),
            using="default",
            plan=plan,
            apps=state.apps,
        )

    add = migrations.AddConstraint("country", CACHE)
    remove = migrations.RemoveConstraint("country", "country_cache")
    change = migrations.AddField("country", "code", models.IntegerField(null=True))

    def test_separate_migrations(self):
        self.check([self.remove], [self.change], [self.add], before=[CACHE])
        self.check([self.add], [self.remove])

    def test_no_cached_table(self):
        self.check([migrations.RemoveConstraint("country", "other"), self.change])

    def test_mixed(self):
        create = migrations.CreateModel("City", [], {"constraints": [CACHE]})
        separate = migrations.SeparateDatabaseAndState(
            database_operations=[self.add, self.change]
        )
        run_sql = migrations.RunSQL("SELECT 1")
        for operations, before in (
            ([self.add, self.change], []),
            ([self.change, self.add], []),
            ([self.add, run_sql], []),
            ([self.remove, self.change], [CACHE]),
            ([self.remove, self.change, self.add], [CACHE]),
            ([self.remove, self.add], [CACHE]),
            ([create], []),
            ([separate], []),
        ):
            with self.subTest(operations=operations):
                with self.assertRaisesMessage(
                    CommandError, "Split these migrations: tidb.0002."
                ):
                    self.check([], operations, before=before)

    def test_removed_after_added_in_plan(self):
        with self.assertRaisesMessage(CommandError, "migrations: tidb.0002, tidb.0003"):
            self.check([self.add], [self.remove, self.change], [self.add, self.change])

    def test_allowed(self):
        mixed = [self.add, self.change]
        self.check(mixed, backwards=True)
        state_only = migrations.SeparateDatabaseAndState(state_operations=mixed)
        self.check([state_only])
        with mock.patch.object(connection, "display_name", "MySQL"):
            self.check(mixed)


class CachedTableSchemaTests(TransactionTestCase):
    available_apps = ["tidb"]
    table = "tidb_country"

    def tearDown(self):
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
            for table in (
                "tidb_country_regions",
                "tidb_city",
                self.table,
                "tidb_region",
                "tidb_area",
            ):
                if table in tables:
                    cursor.execute("ALTER TABLE %s NOCACHE" % table)
                    cursor.execute("DROP TABLE %s" % table)
        super().tearDown()

    def migrate(self, state, *operations, backwards=False):
        migration = migrations.Migration("country", "tidb")
        migration.operations = operations
        with connection.schema_editor() as editor:
            if backwards:
                return migration.unapply(state, editor)
            return migration.apply(state, editor)

    def create_country(self, *constraints):
        return self.migrate(
            ProjectState(),
            migrations.CreateModel(
                "Country",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("name", models.CharField(max_length=100, db_index=True)),
                    ("created", models.DateTimeField(null=True)),
                ],
                {"constraints": list(constraints)},
            ),
        )

    def is_cached(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT create_options FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                [self.table],
            )
            return "cached=on" in cursor.fetchone()[0]

    def get_columns(self):
        with connection.cursor() as cursor:
            description = connection.introspection.get_table_description(
                cursor, self.table
            )
            return [column.name for column in description]

    def test_create_model(self):
        """The index and the TTL are created before the table is cached."""
        ttl = TTL(field="created", expire_after=timedelta(days=1), name="ttl")
        self.create_country(CACHE, ttl)
        self.assertIs(self.is_cached(), True)

    def test_add_and_remove(self):
        state = self.create_country()
        self.assertIs(self.is_cached(), False)
        state = self.migrate(state, migrations.AddConstraint("country", CACHE))
        self.assertIs(self.is_cached(), True)
        self.migrate(state, migrations.RemoveConstraint("country", "country_cache"))
        self.assertIs(self.is_cached(), False)

    def test_add_and_remove_in_one_migration(self):
        self.migrate(
            self.create_country(),
            migrations.AddConstraint("country", CACHE),
            migrations.RemoveConstraint("country", "country_cache"),
        )
        self.assertIs(self.is_cached(), False)

    def test_change_cached_table(self):
        """The schema editor doesn't change the table to a normal table."""
        state = self.create_country(CACHE)
        add_field = migrations.AddField(
            "country", "code", models.CharField(default="", max_length=2)
        )
        with self.assertRaisesMessage(DatabaseError, "unsupported on cache tables"):
            self.migrate(state.clone(), add_field)
        self.assertNotIn("code", self.get_columns())
        self.assertIs(self.is_cached(), True)

        operations = (
            migrations.RemoveConstraint("country", "country_cache"),
            add_field,
            migrations.AddConstraint("country", CACHE),
        )
        self.migrate(state.clone(), *operations)
        self.assertIn("code", self.get_columns())
        self.assertIs(self.is_cached(), True)

        self.migrate(state.clone(), *operations, backwards=True)
        self.assertNotIn("code", self.get_columns())
        self.assertIs(self.is_cached(), True)

    def test_add_foreign_key(self):
        """The foreign key is created before the table is cached again."""
        state = self.migrate(
            self.create_country(CACHE),
            migrations.CreateModel(
                "Region", [("id", models.BigAutoField(primary_key=True))]
            ),
        )
        self.migrate(
            state,
            migrations.RemoveConstraint("country", "country_cache"),
            migrations.AddField(
                "country",
                "region",
                models.ForeignKey("tidb.Region", models.CASCADE, null=True),
            ),
            migrations.AddConstraint("country", CACHE),
        )
        self.assertIn("region_id", self.get_columns())
        self.assertIs(self.is_cached(), True)

    def get_foreign_keys(self, table):
        with connection.cursor() as cursor:
            return connection.introspection.get_relations(cursor, table)

    @skipUnlessDBFeature("supports_foreign_keys")
    def test_change_referenced_primary_key(self):
        """The foreign keys aren't dropped if a cached table can't be changed."""

        def model(name, constraints, *fields):
            pk = ("id", models.IntegerField(primary_key=True))
            return migrations.CreateModel(
                name, [pk, *fields], {"constraints": constraints}
            )

        def region():
            return ("region", models.ForeignKey("tidb.Region", models.CASCADE))

        region_cache = CachedTable(name="region_cache")
        state = self.migrate(
            ProjectState(),
            model("Region", [region_cache]),
            model("City", [], region()),
            model("Country", [CACHE], region()),
        )
        alter_field = migrations.AlterField(
            "region", "id", models.BigIntegerField(primary_key=True)
        )
        uncache_region = migrations.RemoveConstraint("region", "region_cache")
        uncache_country = migrations.RemoveConstraint("country", "country_cache")
        with self.assertRaisesMessage(
            NotSupportedError, "cached tables: tidb_country, tidb_region."
        ):
            self.migrate(state.clone(), alter_field)
        self.assertEqual(len(self.get_foreign_keys("tidb_city")), 1)
        self.assertEqual(len(self.get_foreign_keys(self.table)), 1)

        self.migrate(
            state.clone(),
            uncache_region,
            uncache_country,
            alter_field,
            migrations.AddConstraint("region", region_cache),
            migrations.AddConstraint("country", CACHE),
        )
        self.assertEqual(len(self.get_foreign_keys("tidb_city")), 1)
        self.assertEqual(len(self.get_foreign_keys(self.table)), 1)
        self.assertIs(self.is_cached(), True)

    @skipUnlessDBFeature("supports_foreign_keys")
    def test_rename_referenced_model(self):
        """The table isn't renamed if a table that refers to it is cached."""
        pk = ("id", models.BigAutoField(primary_key=True))
        region = models.ForeignKey("tidb.Region", models.CASCADE)
        state = self.migrate(
            ProjectState(),
            migrations.CreateModel("Region", [pk]),
            migrations.CreateModel(
                "Country", [pk, ("region", region)], {"constraints": [CACHE]}
            ),
        )
        rename = migrations.RenameModel("Region", "Area")
        with self.assertRaisesMessage(
            NotSupportedError, "Can't rename tidb.Region because"
        ):
            self.migrate(state.clone(), rename)
        self.assertIn("tidb_region", connection.introspection.table_names())
        self.migrate(
            state.clone(),
            migrations.RemoveConstraint("country", "country_cache"),
            rename,
            migrations.AddConstraint("country", CACHE),
        )
        self.assertIn("tidb_area", connection.introspection.table_names())
        self.assertIs(self.is_cached(), True)

    def test_delete_model_with_many_to_many_field(self):
        """The table of the ManyToManyField isn't dropped."""
        pk = ("id", models.BigAutoField(primary_key=True))
        state = self.migrate(
            ProjectState(),
            migrations.CreateModel("Region", [pk]),
            migrations.CreateModel(
                "Country",
                [pk, ("regions", models.ManyToManyField("tidb.Region"))],
                {"constraints": [CACHE]},
            ),
        )
        delete = migrations.DeleteModel("Country")
        with self.assertRaisesMessage(
            NotSupportedError, "Can't delete tidb.Country because"
        ):
            self.migrate(state.clone(), delete)
        self.assertIn("tidb_country_regions", connection.introspection.table_names())
        self.migrate(
            state.clone(),
            migrations.RemoveConstraint("country", "country_cache"),
            delete,
        )
        tables = connection.introspection.table_names()
        self.assertNotIn(self.table, tables)
        self.assertNotIn("tidb_country_regions", tables)

    def test_change_after_caching_in_one_migration(self):
        """CACHE runs where it's written, so DDL after it fails."""
        add_field = migrations.AddField(
            "country", "code", models.IntegerField(null=True)
        )
        with self.assertRaisesMessage(DatabaseError, "unsupported on cache tables"):
            self.migrate(
                self.create_country(),
                migrations.AddConstraint("country", CACHE),
                add_field,
            )
        self.assertNotIn("code", self.get_columns())
        self.assertIs(self.is_cached(), True)

    def test_create_model_and_change_in_one_migration(self):
        pk = ("id", models.BigAutoField(primary_key=True))
        with self.assertRaisesMessage(DatabaseError, "unsupported on cache tables"):
            self.migrate(
                ProjectState(),
                migrations.CreateModel("Country", [pk], {"constraints": [CACHE]}),
                migrations.AddField("country", "code", models.IntegerField(null=True)),
            )
        self.assertNotIn("code", self.get_columns())

    @skipUnlessDBFeature("supports_foreign_keys")
    def test_refer_to_cached_table_in_one_migration(self):
        """Creating a foreign key that refers to a cached table is allowed."""
        pk = ("id", models.BigAutoField(primary_key=True))
        country = models.ForeignKey("tidb.Country", models.CASCADE)
        parent = models.ForeignKey("self", models.CASCADE, null=True)
        self.migrate(
            ProjectState(),
            migrations.CreateModel(
                "Country", [pk, ("parent", parent)], {"constraints": [CACHE]}
            ),
            migrations.CreateModel("City", [pk, ("country", country)]),
        )
        self.assertIs(self.is_cached(), True)
        self.assertEqual(len(self.get_foreign_keys(self.table)), 1)
        self.assertEqual(len(self.get_foreign_keys("tidb_city")), 1)

    def test_alter_field_without_model(self):
        """The new field doesn't need a model unless foreign keys refer to it."""
        state = self.create_country()
        country = state.apps.get_model("tidb", "Country")
        old_field = models.DateTimeField(null=True)
        old_field.set_attributes_from_name("created")
        new_field = models.DateField(null=True)
        new_field.set_attributes_from_name("created")
        with connection.schema_editor() as editor:
            editor.alter_field(country, old_field, new_field, strict=True)
        self.assertIn("created", self.get_columns())

    def test_delete_model(self):
        state = self.create_country(CACHE)
        with self.assertRaisesMessage(DatabaseError, "unsupported on cache tables"):
            self.migrate(state.clone(), migrations.DeleteModel("Country"))
        self.migrate(
            state.clone(),
            migrations.RemoveConstraint("country", "country_cache"),
            migrations.DeleteModel("Country"),
        )
        self.assertNotIn(self.table, connection.introspection.table_names())

    def test_check(self):
        for names, ids in (
            (["a"], []),
            (["a", "b"], ["django_tidb.E011"]),
        ):
            with self.subTest(names=names), isolate_apps("tidb"):

                class Country(models.Model):
                    class Meta:
                        app_label = "tidb"
                        constraints = [CachedTable(name=name) for name in names]

                errors = Country.check(databases=["default"])
                self.assertEqual([error.id for error in errors], ids)
