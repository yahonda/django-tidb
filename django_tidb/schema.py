# Copyright 2021 PingCAP, Inc.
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

from django.db import NotSupportedError
from django.db.backends.base.schema import _related_non_m2m_objects
from django.db.backends.mysql.schema import (
    DatabaseSchemaEditor as MysqlDatabaseSchemaEditor,
)

from .constraints import ShardRowIdBits, is_shard_bits


class DatabaseSchemaEditor(MysqlDatabaseSchemaEditor):
    # Unsupported add column and foreign key in single statement
    # https://github.com/pingcap/tidb/issues/45474
    sql_create_column_inline_fk = None

    def skip_default(self, field):
        # TiDB doesn't support defaults for BLOB/TEXT/JSON columns, neither as
        # literals nor as literal expressions such as DEFAULT ('x'), which
        # Django >= 6.1 uses for MySQL. Skip them and let add_field() simulate
        # one-off defaults with an UPDATE.
        # https://github.com/pingcap/tidb/issues/73715
        if super().skip_default(field):
            return True
        return self._is_limited_data_type(field)

    def _column_default_sql(self, field):
        # Don't wrap BLOB/TEXT/JSON defaults in parentheses like MySQL does;
        # they are skipped above.
        return super(MysqlDatabaseSchemaEditor, self)._column_default_sql(field)

    def _field_should_be_indexed(self, model, field):
        if not field.db_index or field.unique:
            return False
        # No need to create an index for ForeignKey fields except if
        # db_constraint=False because the index from that constraint won't be
        # created.
        if field.get_internal_type() == "ForeignKey" and field.db_constraint:
            return False
        return not self._is_limited_data_type(field)

    def add_field(self, model, field):
        if field._unique:
            # TiDB does not support multiple operations with a single DDL statement,
            # so we need to execute the unique constraint creation separately.
            field._unique = False
            # Django set `cached_property` decorator for `unique` property,
            # so we need to clear the cached value.
            if "unique" in field.__dict__:
                del field.unique
            try:
                super().add_field(model, field)
            finally:
                # Restore the field even if adding the column fails, because
                # the same field object stays in the model.
                field._unique = True
                if "unique" in field.__dict__:
                    del field.unique
            self.execute(self._create_unique_sql(model, [field]))
        else:
            super().add_field(model, field)

    def create_model(self, model):
        super().create_model(model)
        for constraint in model._meta.constraints:
            if getattr(constraint, "add_after_create_model", False):
                self.add_constraint(model, constraint)

    def _alter_field(
        self, model, old_field, new_field, old_type, new_type, *args, **kwargs
    ):
        if old_type != new_type:
            self._check_related_cached_tables(model, old_field, new_field)
        super()._alter_field(
            model, old_field, new_field, old_type, new_type, *args, **kwargs
        )

    def _check_related_cached_tables(self, model, old_field, new_field):
        # Django drops the foreign keys that refer to the column, changes the
        # columns, and creates the foreign keys again. This is the condition of
        # drop_foreign_keys in BaseDatabaseSchemaEditor._alter_field().
        if not self.connection.features.supports_foreign_keys or not (
            (old_field.primary_key and new_field.primary_key)
            or (old_field.unique and new_field.unique)
        ):
            return
        related = {
            old_rel.related_model._meta.db_table
            for old_rel, _ in _related_non_m2m_objects(old_field, new_field)
        }
        if related:
            self._check_not_cached(
                related | {model._meta.db_table},
                "change the type of %s.%s" % (model._meta.label, old_field.name),
            )

    def delete_model(self, model):
        # Django drops the tables of ManyToManyFields first.
        if any(
            field.remote_field.through._meta.auto_created
            for field in model._meta.local_many_to_many
        ):
            self._check_not_cached(
                {model._meta.db_table}, "delete %s" % model._meta.label
            )
        super().delete_model(model)

    def check_rename_model(self, old_model, new_model):
        # Django renames the table, and then creates the foreign keys that
        # refer to it again.
        if (
            not self.connection.features.supports_foreign_keys
            or old_model._meta.db_table == new_model._meta.db_table
        ):
            return
        related = {
            relation.related_model._meta.db_table
            for relation in old_model._meta.related_objects
            if getattr(relation.field, "db_constraint", False)
            and not relation.many_to_many
        }
        if related:
            self._check_not_cached(
                related | {old_model._meta.db_table},
                "rename %s" % old_model._meta.label,
            )

    def _check_not_cached(self, tables, action):
        """
        Stop before the first statement if a later one would fail.

        TiDB raises error 8242 for DDL on a cached table. That's enough if it's
        the first statement of an operation, but otherwise the operation would
        stop halfway.
        """
        if self.collect_sql:
            return
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND create_options LIKE %s",
                ["%cached=on%"],
            )
            cached = tables.intersection(row[0] for row in cursor.fetchall())
        if cached:
            raise NotSupportedError(
                "Can't %s because TiDB doesn't support DDL on cached tables: %s. "
                "Remove the CachedTable in a separate migration first."
                % (action, ", ".join(sorted(cached)))
            )

    # " CLUSTERED" or " NONCLUSTERED" while table_sql() runs.
    _pk_suffix = ""

    def _iter_column_sql(self, *args, **kwargs):
        for part in super()._iter_column_sql(*args, **kwargs):
            yield part + self._pk_suffix if part == "PRIMARY KEY" else part

    def _pk_constraint_sql(self, columns):
        return super()._pk_constraint_sql(columns) + self._pk_suffix

    def table_sql(self, model):
        clustered = getattr(model._meta, "tidb_clustered_index", None)
        if clustered is not None and not isinstance(clustered, bool):
            raise ValueError(
                "Meta.tidb_clustered_index must be True or False, not %r."
                % (clustered,)
            )
        if clustered is not None:
            self._pk_suffix = " CLUSTERED" if clustered else " NONCLUSTERED"
        try:
            sql, params = super().table_sql(model)
        finally:
            self._pk_suffix = ""
        tidb_auto_id_cache = getattr(model._meta, "tidb_auto_id_cache", None)
        if tidb_auto_id_cache is not None:
            # The value is put into the DDL as it is, so accept only integers
            # (bool is a subclass of int).
            if not isinstance(tidb_auto_id_cache, int) or isinstance(
                tidb_auto_id_cache, bool
            ):
                raise ValueError(
                    "Meta.tidb_auto_id_cache must be an integer, not %r."
                    % (tidb_auto_id_cache,)
                )
            sql += " AUTO_ID_CACHE %d" % tidb_auto_id_cache
        # TiDB ignores PRE_SPLIT_REGIONS unless SHARD_ROW_ID_BITS is set in the
        # same statement, so it can't be set with ALTER TABLE afterwards.
        for constraint in model._meta.constraints:
            if isinstance(constraint, ShardRowIdBits):
                sql += " SHARD_ROW_ID_BITS %d" % constraint.bits
        regions = getattr(model._meta, "tidb_pre_split_regions", None)
        if regions is not None:
            # TiDB uses 15 for larger values, without an error.
            if not is_shard_bits(regions):
                raise ValueError(
                    "Meta.tidb_pre_split_regions must be an integer between 0 and "
                    "15, not %r." % (regions,)
                )
            sql += " PRE_SPLIT_REGIONS %d" % regions
        return sql, params
