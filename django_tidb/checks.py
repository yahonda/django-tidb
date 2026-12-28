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

import re

from django.apps import apps
from django.core import checks
from django.db import connections, router

# No quotes before it, so that the comment of the table can't match.
AUTO_ID_CACHE_PATTERN = re.compile(
    r"^\) ENGINE=[^']*?/\*T!\[auto_id_cache\] AUTO_ID_CACHE=(\d+) \*/", re.MULTILINE
)


def _get_tables(app_configs, databases, option, option_type):
    """
    Yield the connection to each TiDB database and its tables, as a dictionary
    of table names and models, for the models that set the option.
    """
    if app_configs is None:
        models = apps.get_models()
    else:
        models = [model for config in app_configs for model in config.get_models()]
    models = [
        model
        for model in models
        if isinstance(getattr(model._meta, option, None), option_type)
        and model._meta.managed
        and not model._meta.proxy
    ]
    for alias in databases:
        connection = connections[alias]
        tables = {
            model._meta.db_table: model
            for model in models
            if router.allow_migrate_model(alias, model)
        }
        # The vendor is "mysql" for TiDB as well.
        if tables and connection.display_name == "TiDB":
            yield connection, tables


def check_clustered_index(app_configs, databases, **kwargs):
    """
    Warn about tables that don't match Meta.tidb_clustered_index.

    TiDB can't change an existing table, and makemigrations doesn't notice when
    the option changes, so it would be ignored silently. Django runs database
    checks only for `migrate` and `check --database`.
    """
    warnings = []
    for connection, tables in _get_tables(
        app_configs, databases, "tidb_clustered_index", bool
    ):
        with connection.cursor() as cursor:
            # Tables that don't exist yet aren't returned.
            cursor.execute(
                "SELECT table_name, tidb_pk_type FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name IN (%s)"
                % ", ".join(["%s"] * len(tables)),
                list(tables),
            )
            pk_types = dict(cursor.fetchall())
        for table, model in tables.items():
            clustered = model._meta.tidb_clustered_index
            expected = "CLUSTERED" if clustered else "NONCLUSTERED"
            if pk_types.get(table, expected) == expected:
                continue
            warnings.append(
                checks.Warning(
                    "tidb_clustered_index is %s, but the primary key of the table "
                    "'%s' in the database '%s' is %s."
                    % (clustered, table, connection.alias, pk_types[table]),
                    hint=(
                        "TiDB can't change this for an existing table. Set the "
                        "option to %s, or create the table again." % (not clustered)
                    ),
                    obj=model,
                    id="django_tidb.W001",
                )
            )
    return warnings


def check_auto_id_cache(app_configs, databases, **kwargs):
    """
    Warn about tables that don't match Meta.tidb_auto_id_cache.

    The option is only used to create a table. As with tidb_clustered_index, a
    later change would be ignored silently.
    """
    warnings = []
    for connection, tables in _get_tables(
        app_configs, databases, "tidb_auto_id_cache", int
    ):
        quote_name = connection.ops.quote_name
        with connection.cursor() as cursor:
            existing = set(connection.introspection.table_names(cursor))
            for table, model in tables.items():
                if table not in existing:
                    continue
                # information_schema doesn't have the value.
                cursor.execute("SHOW CREATE TABLE %s" % quote_name(table))
                match = AUTO_ID_CACHE_PATTERN.search(cursor.fetchone()[1])
                # TiDB doesn't show 0, the default.
                actual = int(match[1]) if match else 0
                expected = model._meta.tidb_auto_id_cache
                if actual == expected:
                    continue
                if 1 in (actual, expected):
                    hint = (
                        "TiDB can't change this between 1 and other values for an "
                        "existing table. Set the option to %d, or create the table "
                        "again." % actual
                    )
                else:
                    hint = (
                        "Django only uses the option to create a table. Set it to "
                        "%d, or run this with migrations.RunSQL: ALTER TABLE %s "
                        "AUTO_ID_CACHE = %d" % (actual, quote_name(table), expected)
                    )
                warnings.append(
                    checks.Warning(
                        "tidb_auto_id_cache is %d, but AUTO_ID_CACHE of the table "
                        "'%s' in the database '%s' is %d."
                        % (expected, table, connection.alias, actual),
                        hint=hint,
                        obj=model,
                        id="django_tidb.W002",
                    )
                )
    return warnings
