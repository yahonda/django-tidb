# Copyright 2026 PingCAP, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# See the License for the specific language governing permissions and
# limitations under the License.

from datetime import timedelta

from django.core import checks
from django.core.management.base import CommandError
from django.db import DatabaseError, connections
from django.db.backends.ddl_references import Columns, Statement, Table
from django.db.migrations import (
    AddConstraint,
    CreateModel,
    RemoveConstraint,
    SeparateDatabaseAndState,
)
from django.db.models import BaseConstraint
from django.db.models.signals import pre_migrate

__all__ = ["TTL", "CachedTable", "ShardRowIdBits", "TiFlashReplica"]


class TableOption(BaseConstraint):
    """
    Base class for table options of TiDB that are set with ALTER TABLE.

    They aren't constraints. They're declared in Meta.constraints because
    makemigrations detects the changes there. TiDB doesn't store the name.
    Other databases ignore them.
    """

    def constraint_sql(self, model, schema_editor):
        # A table option can't go into the column list of CREATE TABLE, so set
        # it with ALTER TABLE after the table is created.
        sql = self.create_sql(model, schema_editor)
        if sql is not None:
            schema_editor.deferred_sql.append(sql)
        return None

    @staticmethod
    def _drop_deferred_sql(model, schema_editor, template):
        """
        Drop the deferred statements that were made from the template for the
        table of the model. Return whether there were any.
        """
        table = model._meta.db_table
        kept = [
            sql
            for sql in schema_editor.deferred_sql
            if not (
                isinstance(sql, Statement)
                and sql.template == template
                and sql.references_table(table)
            )
        ]
        dropped = len(kept) < len(schema_editor.deferred_sql)
        schema_editor.deferred_sql[:] = kept
        return dropped

    def validate(self, model, instance, exclude=None, using=None):
        # A table option doesn't restrict the values of a row.
        pass

    @staticmethod
    def _is_tidb(connection):
        # The vendor is "mysql" for TiDB as well.
        return connection.display_name == "TiDB"


class TTL(TableOption):
    """
    Let TiDB delete the rows of a table some time after the value of a column.

        class Meta:
            constraints = [
                TTL(
                    field="created_at",
                    expire_after=timedelta(days=90),
                    name="event_ttl",
                ),
            ]
    """

    sql_set_ttl = (
        "ALTER TABLE %(table)s TTL = %(column)s + INTERVAL %(interval)s "
        "TTL_ENABLE = '%(enable)s'"
    )

    def __init__(self, *, field, expire_after, name, enabled=True):
        if not isinstance(field, str):
            raise ValueError("TTL.field must be the name of one field.")
        if (
            not isinstance(expire_after, timedelta)
            or expire_after < timedelta(0)
            or expire_after.microseconds
        ):
            raise ValueError(
                "TTL.expire_after must be a timedelta of zero or more whole seconds."
            )
        if not isinstance(enabled, bool):
            raise ValueError("TTL.enabled must be True or False.")
        super().__init__(name=name)
        self.field = field
        self.expire_after = expire_after
        self.enabled = enabled

    def create_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        table = model._meta.db_table
        column = model._meta.get_field(self.field).column
        seconds = self.expire_after.days * 86400 + self.expire_after.seconds
        if seconds % 86400 == 0:
            interval = "%d DAY" % (seconds // 86400)
        else:
            interval = "%d SECOND" % seconds
        return Statement(
            self.sql_set_ttl,
            table=Table(table, schema_editor.quote_name),
            column=Columns(table, [column], schema_editor.quote_name),
            interval=interval,
            enable="ON" if self.enabled else "OFF",
        )

    def remove_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        # If the table is created in the same migration, the TTL isn't set yet.
        # Drop the deferred statement, or it would set the TTL after all.
        if self._drop_deferred_sql(model, schema_editor, self.sql_set_ttl):
            return None
        return Statement(
            "ALTER TABLE %(table)s REMOVE TTL",
            table=Table(model._meta.db_table, schema_editor.quote_name),
        )

    def check(self, model, connection):
        errors = model._check_local_fields({self.field}, "constraints")
        if not self._is_tidb(connection):
            return errors
        if not errors:
            errors.extend(self._check_field_type(model, connection))
        errors.extend(self._check_single_ttl(model))
        errors.extend(self._check_not_referenced(model, connection))
        return errors

    def _check_field_type(self, model, connection):
        db_type = model._meta.get_field(self.field).db_type(connection) or ""
        if db_type.startswith(("date", "timestamp")):
            return []
        return [
            checks.Error(
                "The TTL '%s' refers to '%s', which isn't a date or datetime column."
                % (self.name, self.field),
                hint="Use a DateTimeField or a DateField.",
                obj=model,
                id="django_tidb.E006",
            )
        ]

    def _check_single_ttl(self, model):
        # TiDB doesn't raise an error for a second TTL. It replaces the first.
        ttls = [c for c in model._meta.constraints if isinstance(c, TTL)]
        if len(ttls) < 2 or ttls[0] is not self:
            return []
        return [
            checks.Error(
                "A table can have only one TTL, but the model has %d: %s."
                % (len(ttls), ", ".join("'%s'" % ttl.name for ttl in ttls)),
                obj=model,
                id="django_tidb.E007",
            )
        ]

    def _check_not_referenced(self, model, connection):
        # TiDB raises error 8152 for a table that a foreign key refers to.
        if not connection.features.supports_foreign_keys:
            return []
        # Hidden relations include the tables of ManyToManyFields. Relations to
        # a parent model refer to the table of the parent, not to this one.
        references = sorted(
            "%s.%s" % (relation.related_model._meta.label, relation.field.name)
            for relation in model._meta.get_fields(
                include_parents=False, include_hidden=True
            )
            if relation.auto_created
            and not relation.concrete
            and getattr(relation.field, "db_constraint", False)
            and relation.related_model._meta.managed
        )
        if not references:
            return []
        return [
            checks.Error(
                "TiDB doesn't support TTL on a table that a foreign key refers "
                "to. These fields refer to the model: %s." % ", ".join(references),
                hint="Remove the TTL, or set db_constraint=False on the fields.",
                obj=model,
                id="django_tidb.E008",
            )
        ]

    def deconstruct(self):
        path, args, kwargs = super().deconstruct()
        kwargs["field"] = self.field
        kwargs["expire_after"] = self.expire_after
        if not self.enabled:
            kwargs["enabled"] = False
        return path, args, kwargs

    def __eq__(self, other):
        if isinstance(other, TTL):
            return (
                self.name == other.name
                and self.field == other.field
                and self.expire_after == other.expire_after
                and self.enabled == other.enabled
            )
        return super().__eq__(other)

    def __repr__(self):
        return "<%s: field=%r expire_after=%r name=%r%s>" % (
            self.__class__.__qualname__,
            self.field,
            self.expire_after,
            self.name,
            "" if self.enabled else " enabled=False",
        )


class TiFlashReplica(TableOption):
    """
    Keep columnar copies of the table on TiFlash.

        class Meta:
            constraints = [TiFlashReplica(count=2, name="event_tiflash")]

    TiDB makes the copies in the background, after the migration. A count of 0
    deletes them, and so does removing the TiFlashReplica from the model.
    """

    sql_set_replica = "ALTER TABLE %(table)s SET TIFLASH REPLICA %(count)s"

    def __init__(self, *, count, name):
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError("TiFlashReplica.count must be an integer of zero or more.")
        super().__init__(name=name)
        self.count = count

    def create_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        # Django changes a constraint by removing it and adding it again. Don't
        # remove the replicas in between: TiDB would have to copy all rows
        # again.
        self._drop_deferred_sql(model, schema_editor, self.sql_set_replica)
        return self._set_replica_sql(model, schema_editor, self.count)

    def remove_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        # If the table is created in the same migration, the replicas aren't
        # set yet. Drop the deferred statement, or it would set them after all.
        if not self._drop_deferred_sql(model, schema_editor, self.sql_set_replica):
            # Run it at the end of the migration, unless create_sql() cancels
            # it.
            schema_editor.deferred_sql.append(
                self._set_replica_sql(model, schema_editor, 0)
            )
        return None

    def _set_replica_sql(self, model, schema_editor, count):
        return Statement(
            self.sql_set_replica,
            table=Table(model._meta.db_table, schema_editor.quote_name),
            count=count,
        )

    def check(self, model, connection):
        if not self._is_tidb(connection):
            return []
        return self._check_single_replica(model)

    @staticmethod
    def _get_node_count(connection):
        """
        Return the number of TiFlash nodes, or None if it can't be read or
        doesn't limit the number of replicas.
        """
        if connection.is_tidb_x:
            # TiFlash stores the data in object storage, and its compute nodes
            # come and go. TiDB accepts more replicas than nodes.
            return None
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.cluster_info "
                    "WHERE type = 'tiflash'"
                )
                return cursor.fetchone()[0]
        except DatabaseError:
            # For example, the user doesn't have the PROCESS privilege.
            return None

    def _check_single_replica(self, model):
        # Only the last one would take effect.
        replicas = [c for c in model._meta.constraints if isinstance(c, TiFlashReplica)]
        if len(replicas) < 2 or replicas[0] is not self:
            return []
        return [
            checks.Error(
                "A table can have only one TiFlashReplica, but the model has %d: %s."
                % (len(replicas), ", ".join("'%s'" % r.name for r in replicas)),
                obj=model,
                id="django_tidb.E009",
            )
        ]

    def deconstruct(self):
        path, args, kwargs = super().deconstruct()
        kwargs["count"] = self.count
        return path, args, kwargs

    def __eq__(self, other):
        if isinstance(other, TiFlashReplica):
            return self.name == other.name and self.count == other.count
        return super().__eq__(other)

    def __repr__(self):
        return "<%s: count=%r name=%r>" % (
            self.__class__.__qualname__,
            self.count,
            self.name,
        )


def is_shard_bits(value):
    """Return whether TiDB takes the value as it is for a number of shard bits."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 15


class ShardRowIdBits(TableOption):
    """
    Scatter the internal row IDs of a table with a nonclustered primary key.

        class Meta:
            tidb_clustered_index = False
            constraints = [ShardRowIdBits(bits=4, name="log_shard")]

    The schema editor puts it into CREATE TABLE. ALTER TABLE is only for
    existing tables. Removing the ShardRowIdBits from the model sets it to 0.
    """

    sql_set_bits = "ALTER TABLE %(table)s SHARD_ROW_ID_BITS = %(bits)s"

    def __init__(self, *, bits, name):
        # TiDB uses 15 for larger values, without an error.
        if not is_shard_bits(bits):
            raise ValueError("ShardRowIdBits.bits must be an integer between 0 and 15.")
        super().__init__(name=name)
        self.bits = bits

    def constraint_sql(self, model, schema_editor):
        # See DatabaseSchemaEditor.table_sql().
        return None

    def create_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        # Django changes a constraint by removing it and adding it again. Use a
        # single statement for that, so that the table keeps its shard bits if
        # TiDB rejects the new number.
        self._drop_deferred_sql(model, schema_editor, self.sql_set_bits)
        return self._set_bits_sql(model, schema_editor, self.bits)

    def remove_sql(self, model, schema_editor):
        if self._is_tidb(schema_editor.connection):
            # Run it at the end of the migration, unless create_sql() cancels
            # it.
            schema_editor.deferred_sql.append(
                self._set_bits_sql(model, schema_editor, 0)
            )
        return None

    def _set_bits_sql(self, model, schema_editor, bits):
        return Statement(
            self.sql_set_bits,
            table=Table(model._meta.db_table, schema_editor.quote_name),
            bits=bits,
        )

    def check(self, model, connection):
        if not self._is_tidb(connection):
            return []
        # Only one of them would take effect.
        options = [c for c in model._meta.constraints if isinstance(c, ShardRowIdBits)]
        if len(options) < 2 or options[0] is not self:
            return []
        return [
            checks.Error(
                "A table can have only one ShardRowIdBits, but the model has %d: %s."
                % (len(options), ", ".join("'%s'" % o.name for o in options)),
                obj=model,
                id="django_tidb.E011",
            )
        ]

    def deconstruct(self):
        path, args, kwargs = super().deconstruct()
        kwargs["bits"] = self.bits
        return path, args, kwargs

    def __eq__(self, other):
        if isinstance(other, ShardRowIdBits):
            return self.name == other.name and self.bits == other.bits
        return super().__eq__(other)

    def __repr__(self):
        return "<%s: bits=%r name=%r>" % (
            self.__class__.__qualname__,
            self.bits,
            self.name,
        )


class CachedTable(TableOption):
    """
    Keep the table in the memory of the TiDB servers.

        class Meta:
            constraints = [CachedTable(name="country_cache")]

    This is for small tables that are read often and rarely changed. TiDB
    doesn't support other DDL on a cached table, so remove the CachedTable
    before a migration that changes the table, and add it again after it. Each
    of these changes needs a migration of its own. See check_cached_tables().
    """

    # The schema editor calls add_constraint() at the end of create_model().
    add_after_create_model = True

    def constraint_sql(self, model, schema_editor):
        return None

    def create_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        # Django defers creating indexes and foreign keys to the end of the
        # migration. That would fail on a cached table, so create them now.
        table = model._meta.db_table
        deferred_sql = schema_editor.deferred_sql[:]
        schema_editor.deferred_sql[:] = []
        for sql in deferred_sql:
            if isinstance(sql, Statement) and sql.references_table(table):
                schema_editor.execute(sql, None)
            else:
                schema_editor.deferred_sql.append(sql)
        return self._alter_table_sql(model, schema_editor, "CACHE")

    def remove_sql(self, model, schema_editor):
        if not self._is_tidb(schema_editor.connection):
            return None
        return self._alter_table_sql(model, schema_editor, "NOCACHE")

    @staticmethod
    def _alter_table_sql(model, schema_editor, option):
        return Statement(
            "ALTER TABLE %(table)s %(option)s",
            table=Table(model._meta.db_table, schema_editor.quote_name),
            option=option,
        )

    def check(self, model, connection):
        if not self._is_tidb(connection):
            return []
        # Removing one of them would change the table to a normal table.
        caches = [c for c in model._meta.constraints if isinstance(c, CachedTable)]
        if len(caches) < 2 or caches[0] is not self:
            return []
        return [
            checks.Error(
                "A table can have only one CachedTable, but the model has %d: %s."
                % (len(caches), ", ".join("'%s'" % c.name for c in caches)),
                obj=model,
                id="django_tidb.E012",
            )
        ]

    def __eq__(self, other):
        if isinstance(other, CachedTable):
            return self.name == other.name
        return super().__eq__(other)

    def __repr__(self):
        return "<%s: name=%r>" % (self.__class__.__qualname__, self.name)


def check_tiflash_nodes(sender, using, plan, **kwargs):
    """
    Stop migrate before it changes anything if there are too few TiFlash nodes.

    This is only for new tables. TiDB raises error 1105 after CREATE TABLE, so
    the next migrate would fail because the table already exists. For an
    existing table, the error of TiDB is enough.
    """
    connection = connections[using]
    if not TableOption._is_tidb(connection):
        return
    replicas = [
        replica
        for migration, backwards in plan
        # The signal is sent for each app.
        if migration.app_label == sender.label and not backwards
        for replica in _get_added_replicas(migration.operations)
    ]
    needed = max((replica.count for replica in replicas), default=0)
    if not needed:
        return
    nodes = TiFlashReplica._get_node_count(connection)
    if nodes is None or needed <= nodes:
        return
    raise CommandError(
        "The TiDB cluster has %d TiFlash node(s), too few for: %s."
        % (nodes, ", ".join(repr(r) for r in replicas if r.count > nodes))
    )


def _get_added_replicas(operations):
    for operation in operations:
        if isinstance(operation, SeparateDatabaseAndState):
            yield from _get_added_replicas(operation.database_operations)
        elif isinstance(operation, CreateModel):
            for constraint in operation.options.get("constraints", ()):
                if isinstance(constraint, TiFlashReplica):
                    yield constraint


def check_cached_tables(sender, using, plan, apps, **kwargs):
    """
    Stop migrate before it changes anything if a migration changes a
    CachedTable together with something else.

    TiDB can't roll back DDL. If only one of the changes succeeded, the
    migration could neither be applied again nor reversed.
    """
    if not TableOption._is_tidb(connections[using]):
        return
    # RemoveConstraint only has the name of the constraint.
    names = {
        constraint.name
        for model in apps.get_models()
        if model._meta.app_label == sender.label
        for constraint in model._meta.constraints
        if isinstance(constraint, CachedTable)
    }
    mixed = []
    for migration, backwards in plan:
        # The signal is sent for each app.
        if migration.app_label != sender.label or backwards:
            continue
        operations = list(_get_database_operations(migration.operations))
        changes = 0
        for operation in operations:
            added = []
            if isinstance(operation, CreateModel):
                added = operation.options.get("constraints", ())
                # CREATE TABLE is a change as well.
                changes += any(isinstance(c, CachedTable) for c in added)
            elif isinstance(operation, AddConstraint):
                added = [operation.constraint]
            elif isinstance(operation, RemoveConstraint):
                changes += operation.name in names
            cached = {c.name for c in added if isinstance(c, CachedTable)}
            names |= cached
            changes += len(cached)
        if changes and (changes > 1 or len(operations) > 1):
            mixed.append("%s.%s" % (migration.app_label, migration.name))
    if mixed:
        raise CommandError(
            "Adding or removing a CachedTable must be the only operation of a "
            "migration. Split these migrations: %s." % ", ".join(mixed)
        )


def _get_database_operations(operations):
    for operation in operations:
        if isinstance(operation, SeparateDatabaseAndState):
            yield from _get_database_operations(operation.database_operations)
        else:
            yield operation


# Migrations with these constraints import this module, so the receivers are
# connected when they're needed.
pre_migrate.connect(check_tiflash_nodes, dispatch_uid="django_tidb.check_tiflash_nodes")
pre_migrate.connect(check_cached_tables, dispatch_uid="django_tidb.check_cached_tables")
