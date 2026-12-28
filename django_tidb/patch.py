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

from django.core import checks
from django.db.models import options
from django.db.migrations import state

from .checks import check_clustered_index, check_pre_split_regions

TIDB_OPTIONS = (
    "tidb_auto_id_cache",
    "tidb_clustered_index",
    "tidb_pre_split_regions",
)


def patch_model_options():
    # Patch the options of TiDB to options.DEFAULT_NAMES,
    # so that user can define them in model's Meta class.
    options.DEFAULT_NAMES += TIDB_OPTIONS
    # Because Django named import DEFAULT_NAMES in migrations,
    # so we need to patch it again here.
    # Django will record the options in migration files,
    # and then restore them when applying migrations.
    state.DEFAULT_NAMES += TIDB_OPTIONS


def register_checks():
    checks.register(check_clustered_index, checks.Tags.database)
    checks.register(check_pre_split_regions, checks.Tags.models)


def monkey_patch():
    patch_model_options()
    register_checks()
