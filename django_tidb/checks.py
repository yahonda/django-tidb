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


def check_pre_split_regions(app_configs, **kwargs):
    """
    Report values of Meta.tidb_pre_split_regions that TiDB ignores or lowers
    without an error.
    """
    from .fields import BigAutoRandomField

    if app_configs is None:
        models = apps.get_models()
    else:
        models = [model for config in app_configs for model in config.get_models()]
    errors = []
    for model in models:
        regions = getattr(model._meta, "tidb_pre_split_regions", None)
        if not isinstance(regions, int) or model._meta.proxy or not model._meta.managed:
            continue
        shard_bits = getattr(model._meta, "tidb_shard_row_id_bits", None)
        if isinstance(model._meta.pk, BigAutoRandomField):
            shard_bits = model._meta.pk.shard_bits
        if not isinstance(shard_bits, int):
            shard_bits = 0
        if regions <= shard_bits:
            continue
        if shard_bits:
            msg = "tidb_pre_split_regions (%d) is larger than the shard bits (%d)." % (
                regions,
                shard_bits,
            )
            hint = "TiDB would use %d without an error." % shard_bits
        else:
            msg = "tidb_pre_split_regions has no effect on this table."
            hint = (
                "Use BigAutoRandomField for the primary key, or set "
                "tidb_clustered_index = False and tidb_shard_row_id_bits."
            )
        errors.append(checks.Error(msg, hint=hint, obj=model, id="django_tidb.E010"))
    return errors
