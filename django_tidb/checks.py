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

from django.apps import apps
from django.core import checks
from django.db import connections, router


def check_clustered_index(app_configs, databases, **kwargs):
    """
    Warn about tables that don't match Meta.tidb_clustered_index.

    TiDB can't change an existing table, and makemigrations doesn't notice when
    the option changes, so it would be ignored silently. Django runs database
    checks only for `migrate` and `check --database`.
    """
    if app_configs is None:
        models = apps.get_models()
    else:
        models = [model for config in app_configs for model in config.get_models()]
    models = [
        model
        for model in models
        if isinstance(getattr(model._meta, "tidb_clustered_index", None), bool)
        and model._meta.managed
        and not model._meta.proxy
    ]
    warnings = []
    for alias in databases:
        connection = connections[alias]
        tables = {
            model._meta.db_table: model
            for model in models
            if router.allow_migrate_model(alias, model)
        }
        # The vendor is "mysql" for TiDB as well.
        if not tables or connection.display_name != "TiDB":
            continue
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
                    % (clustered, table, alias, pk_types[table]),
                    hint=(
                        "TiDB can't change this for an existing table. Set the "
                        "option to %s, or create the table again." % (not clustered)
                    ),
                    obj=model,
                    id="django_tidb.W001",
                )
            )
    return warnings
