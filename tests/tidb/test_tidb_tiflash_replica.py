from unittest import mock

from django.apps import apps
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ModelState, ProjectState
from django.db.utils import DatabaseError
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import isolate_apps

from django_tidb.constraints import TiFlashReplica, check_tiflash_nodes


def replica(count=1, name="event_tiflash"):
    return TiFlashReplica(count=count, name=name)


def nodes(count):
    return mock.patch.object(TiFlashReplica, "_get_node_count", return_value=count)


class TiFlashReplicaTests(SimpleTestCase):
    def test_deconstruct(self):
        path, args, kwargs = replica(2).deconstruct()
        self.assertEqual(path, "django_tidb.constraints.TiFlashReplica")
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {"name": "event_tiflash", "count": 2})
        self.assertEqual(replica(2).clone(), replica(2))

    def test_eq(self):
        self.assertEqual(replica(), replica())
        self.assertEqual(replica(), mock.ANY)
        self.assertNotEqual(replica(), replica(2))
        self.assertNotEqual(replica(), replica(name="other"))
        self.assertNotEqual(replica(), "event_tiflash")

    def test_repr(self):
        self.assertEqual(
            repr(replica()), "<TiFlashReplica: count=1 name='event_tiflash'>"
        )

    def test_invalid_count(self):
        for count in (-1, True, "1", 1.0, None):
            with self.subTest(count=count):
                with self.assertRaisesMessage(ValueError, "TiFlashReplica.count must"):
                    replica(count)


class TiFlashReplicaCheckTests(TransactionTestCase):
    available_apps = ["tidb"]

    @isolate_apps("tidb")
    def check(self, *constraints):
        class Event(models.Model):
            class Meta:
                app_label = "tidb"

        Event._meta.constraints = list(constraints)
        return Event.check(databases={"default"})

    def test_one_replica(self):
        # The number of TiFlash nodes isn't checked here, so that commands such
        # as runserver work without TiFlash.
        with nodes(0):
            self.assertEqual(self.check(replica(2)), [])

    def test_two_replicas(self):
        errors = self.check(replica(), replica(2, name="other"))
        self.assertEqual([e.id for e in errors], ["django_tidb.E009"])


class TiFlashNodeTests(TransactionTestCase):
    available_apps = ["tidb"]

    def pre_migrate(self, *operations, backwards=False, app_label="tidb"):
        migration = migrations.Migration("tiflash", app_label)
        migration.operations = operations
        check_tiflash_nodes(
            sender=apps.get_app_config("tidb"),
            using="default",
            plan=[(migration, backwards)],
        )

    def test_too_few_nodes(self):
        create = migrations.CreateModel("Event", [], {"constraints": [replica(2)]})
        separate = migrations.SeparateDatabaseAndState(database_operations=[create])
        for operation in (create, separate):
            for available in (0, 1):
                with self.subTest(operation=operation, available=available):
                    with (
                        nodes(available),
                        self.assertRaisesMessage(
                            CommandError,
                            "The TiDB cluster has %d TiFlash node(s), too few for: "
                            "<TiFlashReplica: count=2 name='event_tiflash'>."
                            % available,
                        ),
                    ):
                        self.pre_migrate(operation)

    def test_allowed(self):
        def create(count):
            return migrations.CreateModel(
                "Event", [], {"constraints": [replica(count)]}
            )

        with nodes(2):
            self.pre_migrate(create(2))
        with nodes(None):
            self.pre_migrate(create(2))
        with nodes(0):
            self.pre_migrate(create(0))
            self.pre_migrate(migrations.CreateModel("Event", []))
            # The db_functions tests of Django have a migration like this.
            self.pre_migrate(mock.Mock())
            self.pre_migrate(create(2), backwards=True)
            self.pre_migrate(create(2), app_label="other")
            # TiDB raises an error for an existing table.
            self.pre_migrate(migrations.AddConstraint("event", replica(2)))
            with mock.patch.object(connection, "display_name", "MySQL"):
                self.pre_migrate(create(2))

    def test_node_count(self):
        # None on TiDB Cloud Starter, which doesn't allow to read it.
        count = TiFlashReplica._get_node_count(connection)
        if count is not None:
            self.assertIsInstance(count, int)
        with mock.patch.object(connection, "cursor", side_effect=DatabaseError):
            self.assertIsNone(TiFlashReplica._get_node_count(connection))

    def test_node_count_on_tidb_x(self):
        """The nodes of TiDB X don't limit the number of replicas."""
        with mock.patch.dict(connection.__dict__, {"is_tidb_x": True}):
            self.assertIsNone(TiFlashReplica._get_node_count(connection))


class TiFlashReplicaMigrationTests(TransactionTestCase):
    available_apps = ["tidb"]
    table = "tidb_event"

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS %s" % self.table)
        super().tearDown()

    def state(self, *constraints):
        state = ProjectState()
        state.add_model(
            ModelState(
                "tidb",
                "Event",
                [("id", models.BigAutoField(primary_key=True))],
                {"constraints": list(constraints), "indexes": []},
            )
        )
        return state

    def make_migration(self, before, after):
        # The autodetector modifies the states, so pass copies.
        changes = MigrationAutodetector(before.clone(), after.clone())._detect_changes()
        migration = migrations.Migration("tiflash", "tidb")
        migration.operations = [
            op for m in changes.get("tidb", []) for op in m.operations
        ]
        return migration

    def make_create_and_change_migration(self, after):
        """Create the table with two replicas, then change them to `after`."""
        migration = self.make_migration(ProjectState(), self.state(replica(2)))
        migration.operations.append(
            migrations.RemoveConstraint("event", "event_tiflash")
        )
        if after:
            migration.operations.append(migrations.AddConstraint("event", after))
        return migration

    def collect_sql(self, before, after, reverse=False):
        """Return the TiFlash statements of the migration without running them."""
        migration = self.make_migration(before, after)
        with connection.schema_editor(collect_sql=True) as editor:
            method = migration.unapply if reverse else migration.apply
            method(before.clone(), editor)
        return [sql for sql in editor.collected_sql if "TIFLASH" in sql]

    def set_replica(self, count):
        return ["ALTER TABLE `tidb_event` SET TIFLASH REPLICA %d;" % count]

    def test_sql(self):
        none, one, two = self.state(), self.state(replica()), self.state(replica(2))
        for before, after, forwards, backwards in (
            (ProjectState(), one, 1, None),
            (none, one, 1, 0),
            # Never 0: that would delete the copy.
            (one, two, 2, 1),
            (one, none, 0, 1),
            (one, self.state(replica(0)), 0, 1),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(
                    self.collect_sql(before, after), self.set_replica(forwards)
                )
                self.assertEqual(
                    self.collect_sql(before, after, reverse=True),
                    [] if backwards is None else self.set_replica(backwards),
                )

    def test_create_and_change_in_one_migration(self):
        for after, expected in ((None, []), (replica(1), self.set_replica(1))):
            with self.subTest(after=after):
                migration = self.make_create_and_change_migration(after)
                with connection.schema_editor(collect_sql=True) as editor:
                    migration.apply(ProjectState(), editor)
                self.assertEqual(
                    [sql for sql in editor.collected_sql if "TIFLASH" in sql], expected
                )

    def test_no_change(self):
        state = self.state(replica())
        self.assertEqual(self.make_migration(state, state).operations, [])

    def test_other_databases_ignore_replica(self):
        with mock.patch.object(connection, "display_name", "MySQL"):
            self.assertEqual(
                self.collect_sql(ProjectState(), self.state(replica())), []
            )
            self.assertEqual(self.collect_sql(self.state(replica()), self.state()), [])

    def test_too_few_nodes_for_existing_table(self):
        """The error of TiDB is raised as it is."""
        count = TiFlashReplica._get_node_count(connection)
        if count is None:
            self.skipTest("The number of TiFlash nodes doesn't limit the replicas.")
        count += 1
        before, after = self.state(), self.state(replica(count))
        with connection.schema_editor() as editor:
            editor.create_model(before.apps.get_model("tidb", "Event"))
        with self.assertRaisesMessage(DatabaseError, "tiflash replica count"):
            with connection.schema_editor() as editor:
                self.make_migration(before, after).apply(before.clone(), editor)

    def migrate(self, before, after, reverse=False):
        migration = self.make_migration(before, after)
        with connection.schema_editor() as editor:
            method = migration.unapply if reverse else migration.apply
            method(before.clone(), editor)

    def get_count(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT replica_count FROM information_schema.tiflash_replica "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                [self.table],
            )
            row = cursor.fetchone()
            return row[0] if row else 0

    def test_migrate(self):
        if not connection.is_tidb_x and not TiFlashReplica._get_node_count(connection):
            self.skipTest("The cluster has no TiFlash node.")

        none, one = self.state(), self.state(replica())
        self.migrate(ProjectState(), one)
        self.assertEqual(self.get_count(), 1)
        self.migrate(one, none)
        self.assertEqual(self.get_count(), 0)
        self.migrate(one, none, reverse=True)
        self.assertEqual(self.get_count(), 1)
        # A new name removes the replica and adds it again.
        self.migrate(one, self.state(replica(name="renamed")))
        self.assertEqual(self.get_count(), 1)

    def test_change_count(self):
        if (TiFlashReplica._get_node_count(connection) or 0) < 2:
            self.skipTest("The cluster has fewer than two TiFlash nodes.")
        one, two = self.state(replica()), self.state(replica(2))
        self.migrate(ProjectState(), one)
        self.assertEqual(self.get_count(), 1)
        self.migrate(one, two)
        self.assertEqual(self.get_count(), 2)
        self.migrate(one, two, reverse=True)
        self.assertEqual(self.get_count(), 1)

    def test_create_and_change_count_in_one_migration(self):
        if (TiFlashReplica._get_node_count(connection) or 0) < 2:
            self.skipTest("The cluster has fewer than two TiFlash nodes.")
        with connection.schema_editor() as editor:
            self.make_create_and_change_migration(replica(1)).apply(
                ProjectState(), editor
            )
        self.assertEqual(self.get_count(), 1)
