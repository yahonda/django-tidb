# TiDB dialect for Django

![PyPI](https://img.shields.io/pypi/v/django-tidb)
![PyPI - Python Version](https://img.shields.io/pypi/pyversions/django-tidb)
![PyPI - Downloads](https://img.shields.io/pypi/dw/django-tidb)
[![.github/workflows/ci.yml](https://github.com/pingcap/django-tidb/actions/workflows/ci.yml/badge.svg)](https://github.com/pingcap/django-tidb/actions/workflows/ci.yml)

This adds compatibility for [TiDB](https://github.com/pingcap/tidb) to Django.

## Installation Guide

### Prerequisites

Before installing django-tidb, ensure you have a MySQL driver installed. You can choose either `mysqlclient`(recommended) or `pymysql`(at your own risk).

#### Install mysqlclient (Recommended)

Please refer to the [mysqlclient official guide](https://github.com/PyMySQL/mysqlclient#install)

#### Install pymysql (At your own risk)

> django-tidb has not been tested with pymysql

```bash
pip install pymysql
```

Then add the following code at the beginning of your Django's `settings.py`:

```python
import pymysql

pymysql.install_as_MySQLdb()
```

### Installing django-tidb

To install django-tidb, you need to select the version that corresponds with your Django version. Please refer to the table below for guidance:

> The patch release number of Django doesn't correspond to the patch release number of django-tidb. For example, django-tidb 6.0.x works with every Django 6.0.x. Use the latest patch release of each.

|django|django-tidb|install command|
|:----:|:---------:|:-------------:|
|v6.1.x|v6.1.x|`pip install 'django-tidb~=6.1.0'`|
|v6.0.x|v6.0.x|`pip install 'django-tidb~=6.0.0'`|
|v5.2.x|v5.2.x|`pip install 'django-tidb~=5.2.0'`|
|v5.1.x|v5.1.x|`pip install 'django-tidb~=5.1.0'`|
|v5.0.x|v5.0.x|`pip install 'django-tidb~=5.0.0'`|
|v4.2.x|v4.2.x|`pip install 'django-tidb~=4.2.0'`|
|v4.1.x|v4.1.x|`pip install 'django-tidb~=4.1.0'`|
|v3.2.x|v3.2.x|`pip install 'django-tidb~=3.2.0'`|

## Usage

Set `'ENGINE': 'django_tidb'` in your settings to this:

```python
import os

DATABASES = {
    'default': {
        'ENGINE': 'django_tidb',
        'NAME': 'django',
        'USER': os.environ['TIDB_USER'],
        'PASSWORD': os.environ['TIDB_PASSWORD'],
        'HOST': os.environ['TIDB_HOST'],
        'PORT': 4000,
    },
}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
```

> **Note**
>
> Connect with a dedicated database user that has only the privileges your application needs, not `root`. Keep the password out of `settings.py`, for example in an environment variable as shown above.

- [Connecting over TLS](#connecting-over-tls)
- [AUTO_RANDOM](#using-auto_random)
- [AUTO_ID_CACHE](#using-auto_id_cache)
- [Clustered indexes](#using-clustered-indexes)
- [Avoiding write hotspots](#avoiding-write-hotspots)
- [TTL](#using-ttl)
- [TiFlash replicas](#using-tiflash-replicas)
- [Cached tables](#using-cached-tables)
- [Vector (Beta)](#vector-beta)

### Connecting over TLS

Use TLS when the connection to TiDB leaves the local host. TiDB Cloud Starter and Essential require TLS for public endpoint connections. With mysqlclient, set `ssl_mode` and the CA certificate in `OPTIONS`:

```python
DATABASES = {
    'default': {
        'ENGINE': 'django_tidb',
        ...
        'OPTIONS': {
            'ssl_mode': 'VERIFY_IDENTITY',
            'ssl': {'ca': '/etc/ssl/certs/ca-certificates.crt'},
        },
    },
}
```

`VERIFY_IDENTITY` encrypts the connection and also checks that the server certificate is valid for the host name. The CA certificate path depends on your OS (for example `/etc/ssl/cert.pem` on macOS).

For TiDB Cloud Dedicated, download the cluster's CA certificate from the TiDB Cloud console and set it as `ca` instead of the system CA bundle.

For details, see [TLS Connections to TiDB Cloud Starter or Essential](https://docs.pingcap.com/tidbcloud/secure-connections-to-serverless-clusters/) and [TLS Connections to TiDB Cloud Dedicated](https://docs.pingcap.com/tidbcloud/tidb-cloud-tls-connect-to-dedicated/).


### Using `AUTO_RANDOM`

[`AUTO_RANDOM`](https://docs.pingcap.com/tidb/stable/auto-random) is a feature in TiDB that generates unique IDs for a table automatically. It is similar to `AUTO_INCREMENT`, but it can avoid write hotspot in a single storage node caused by TiDB assigning consecutive IDs. It also has some restrictions, please refer to the [documentation](https://docs.pingcap.com/tidb/stable/auto-random#restrictions).

To use `AUTO_RANDOM` in Django, you can do it in either of the following two ways:

1. Declare globally in `settings.py` as shown below, it will affect all models:

    ```python
    DEFAULT_AUTO_FIELD = 'django_tidb.fields.BigAutoRandomField'
    ```

2. Manually declare it in the model as shown below:

    ```python
    from django_tidb.fields import BigAutoRandomField

    class MyModel(models.Model):
        id = BigAutoRandomField(primary_key=True)
        title = models.CharField(max_length=200)
    ```

`BigAutoRandomField` is a subclass of `BigAutoField`, it can only be used for primary key and its behavior can be controlled by setting the parameters `shard_bits` and `range`. For detailed information, please refer to the [documentation](https://docs.pingcap.com/tidb/stable/auto-random#basic-concepts).

`shard_bits` and `range` must be integers, such as `5`, not strings such as `"5"`. Django records the values in migration files as written, so if a migration file has them as strings, change them to integers there too.

Migrate from `AUTO_INCREMENT` to `AUTO_RANDOM`:

1. Check if the original column is `BigAutoField(bigint)`, if not, migrate it to `BigAutoField(bigint)` first.
2. In the database configuration (`settings.py`), define [`SET @@tidb_allow_remove_auto_inc = ON`](https://docs.pingcap.com/tidb/stable/system-variables#tidb_allow_remove_auto_inc-new-in-v2118-and-v304) in the `init_command`. You can remove it after completing the migration.

    ```python
    # settings.py
    DATABASES = {
        'default': {
            'ENGINE': 'django_tidb',
            ...
            'OPTIONS': {
                'init_command': 'SET @@tidb_allow_remove_auto_inc = ON',
            }

        }
    }
    ```

3. Finally, migrate it to `BigAutoRandomField(bigint)`.

> **Note**
>
> `AUTO_RANDOM` is supported after TiDB v3.1.0, and only support define with `range` after v6.3.0, so `range` will be ignored if TiDB version is lower than v6.3.0

### Using `AUTO_ID_CACHE`

[`AUTO_ID_CACHE`](https://docs.pingcap.com/tidb/stable/auto-increment#auto_id_cache) allows users to set the cache size for allocating auto-increment IDs. TiDB guarantees that `AUTO_INCREMENT` values are monotonic (always increasing) on a per-server basis, but the value may appear to jump dramatically if an `INSERT` is performed against another TiDB server, because each server has its own cache, whose size is controlled by `AUTO_ID_CACHE`. TiDB v6.4.0 introduced a centralized auto-increment ID allocating service: setting `AUTO_ID_CACHE` to `1` when creating a table enables [*MySQL compatibility mode*](https://docs.pingcap.com/tidb/stable/auto-increment#mysql-compatibility-mode) without losing performance.

To use `AUTO_ID_CACHE` in Django, you can specify `tidb_auto_id_cache` in the model's `Meta` class as shown below when creating a new table:

```python
class MyModel(models.Model):
    title = models.CharField(max_length=200)

    class Meta:
        tidb_auto_id_cache = 1
```

But there are some limitations:

- `tidb_auto_id_cache` can only affect the table creation, after that it will be ignored even if you change it.
- `tidb_auto_id_cache` only affects the `AUTO_INCREMENT` column.
- `tidb_auto_id_cache` must be an integer, such as `1`, not a string such as `"1"`. Django records the value in migration files as written, so if a migration file has it as a string, change it to an integer there too.

### Using clustered indexes

TiDB stores the rows of a table in the order of its primary key if the primary key is a [clustered index](https://docs.pingcap.com/tidb/stable/clustered-indexes), which is the default. To create a table with a nonclustered primary key, set `tidb_clustered_index` to `False` in the model's `Meta` class:

```python
class MyModel(models.Model):
    title = models.CharField(max_length=200)

    class Meta:
        tidb_clustered_index = False
```

A nonclustered primary key can save space if the primary key is larger than 64 bits, such as a `UUIDField`, and the table has several other indexes. TiDB then stores the rows in the order of an internal row ID, so also see [Avoiding write hotspots](#avoiding-write-hotspots).

`True` creates the table with `CLUSTERED` and `False` with `NONCLUSTERED`. Without the option, the [`tidb_enable_clustered_index`](https://docs.pingcap.com/tidb/stable/system-variables#tidb_enable_clustered_index-new-in-v50) system variable of TiDB decides.

But there are some limitations:

- `tidb_clustered_index` only affects the table creation. After that it will be ignored even if you change it, because TiDB can't change it for an existing table. `manage.py migrate` and `manage.py check --database default` report a table that doesn't match the option as `django_tidb.W001`.
- `BigAutoRandomField` needs a clustered index, so it can't be used with `tidb_clustered_index = False`.
- A migration can move the primary key to another field only if the table has a nonclustered primary key.
- The tables that Django creates for a `ManyToManyField` don't have the option. To set it, define the table as a model and use it as `through`.

### Avoiding write hotspots

A new table has a single Region, and rows with consecutive IDs go to the same Region, so a table with many inserts can overload one TiKV node. [`AUTO_RANDOM`](#using-auto_random) scatters the values of the primary key. For a table with a nonclustered primary key, [`SHARD_ROW_ID_BITS`](https://docs.pingcap.com/tidb/stable/shard-row-id-bits) scatters the internal row ID. With both, [`PRE_SPLIT_REGIONS`](https://docs.pingcap.com/tidb/stable/sql-statement-split-region#pre_split_regions) can split the table into several Regions when it's created:

```python
from django.db import models
from django_tidb.constraints import ShardRowIdBits
from django_tidb.fields import BigAutoRandomField

class Event(models.Model):
    id = BigAutoRandomField(primary_key=True, shard_bits=5, range=64)

    class Meta:
        tidb_pre_split_regions = 3

class Log(models.Model):
    class Meta:
        tidb_clustered_index = False
        tidb_pre_split_regions = 3
        constraints = [
            ShardRowIdBits(bits=4, name="log_shard"),
        ]
```

- `ShardRowIdBits` sets `SHARD_ROW_ID_BITS`. The row IDs are scattered over 2 to the power of `bits` shards, 16 for `4`. It needs a nonclustered primary key. `name` is required by Django, but TiDB doesn't store it.
- `tidb_pre_split_regions`: the table is split into 2 to the power of this value Regions, 8 for `3`. It can't be larger than `shard_bits` of the `BigAutoRandomField` or `bits` of the `ShardRowIdBits`. TiDB ignores such values without an error, so `manage.py check` reports them as `django_tidb.E010`.

Both numbers must be integers between 0 and 15.

To add, change or remove the `ShardRowIdBits` of an existing table, edit the model and run `makemigrations` and `migrate`. Removing it sets `SHARD_ROW_ID_BITS` to 0. The rows that are already in the table keep their row IDs.

`tidb_pre_split_regions` only affects the table creation. After that it will be ignored even if you change it. If you lower `bits` below it, lower it as well, or `manage.py check` reports `django_tidb.E010`.

### Using `TTL`

[TTL (time to live)](https://docs.pingcap.com/tidb/stable/time-to-live) lets TiDB delete old rows of a table automatically. To set it, add a `TTL` to `Meta.constraints` of the model:

```python
from datetime import timedelta

from django.db import models
from django_tidb.constraints import TTL

class Event(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            TTL(
                field="created_at",
                expire_after=timedelta(days=90),
                name="event_ttl",
            ),
        ]
```

- `field`: the name of one `DateTimeField` or `DateField`. Rows where it is `NULL` don't expire.
- `expire_after`: a `timedelta` of whole seconds. A row expires this long after the value of `field`. Use `timedelta(0)` if the field holds the time when the row expires.
- `name`: required by Django. TiDB doesn't store it.
- `enabled`: set it to `False` to keep the TTL but stop deleting rows. The default is `True`.

To add, change or remove the TTL of an existing table, edit the model and run `makemigrations` and `migrate`.

> **Warning**
>
> Adding a TTL to an existing table makes the rows that are already older than `expire_after` expire at once, and reversing the migration doesn't bring them back. To check which rows are affected first, add the TTL with `enabled=False` and change it to `True` in a later migration.

Before you use TTL, note the following:

- TiDB compares the values with the current time in its global time zone. Django stores datetimes in UTC when `USE_TZ = True`, so `SELECT @@global.time_zone, @@global.system_time_zone` must also show UTC. Otherwise, rows are deleted too early or too late. For example, they are deleted 9 hours too early if TiDB uses `Asia/Tokyo`.
- TiDB deletes the rows in the background, some time after they expire. Until then, queries still return them.
- TiDB deletes the rows itself, so Django doesn't send signals such as `post_delete` and doesn't apply `on_delete`.
- A table that a foreign key refers to can't have a TTL, including one with a `ManyToManyField` or a foreign key to itself. `manage.py check` and `manage.py migrate` report this as `django_tidb.E008`.
- Changing the TTL removes it and adds it again, so a `TTL_JOB_INTERVAL` that you set with SQL goes back to its default.
- Other databases ignore the TTL.

### Using TiFlash replicas

[TiFlash](https://docs.pingcap.com/tidb/stable/tiflash-overview) keeps columnar copies of a table, which speed up analytical queries. To set the number of copies, add a `TiFlashReplica` to `Meta.constraints` of the model:

```python
from django.db import models
from django_tidb.constraints import TiFlashReplica

class Order(models.Model):
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        constraints = [
            TiFlashReplica(count=2, name="order_tiflash"),
        ]
```

- `count`: the number of TiFlash replicas, as in `ALTER TABLE ... SET TIFLASH REPLICA`. `0` deletes them.
- `name`: required by Django. TiDB doesn't store it.

To change the number of replicas, edit `count` and run `makemigrations` and `migrate`. Removing the `TiFlashReplica` from the model also deletes the replicas.

Before you use TiFlash replicas, note the following:

- Except on TiDB Cloud Starter and Essential, the TiDB cluster needs at least `count` TiFlash nodes, in development and CI as well. Otherwise, `migrate` fails. If it would create the table, it stops before it changes anything. If the database user can't read the number of nodes (`information_schema.cluster_info`), `migrate` fails only after it has created the table.
- TiDB Cloud Starter changes a `count` of 1 to 2.
- TiDB makes the copies in the background, so they aren't available right after `migrate`. To see the progress, query [`information_schema.tiflash_replica`](https://docs.pingcap.com/tidb/stable/information-schema-tiflash-replica).
- `VectorIndex` needs a TiFlash replica, and sets the number of replicas to 1 when the index is created. Don't set `count` to `0` for a table with a vector index: TiDB doesn't report an error.
- Other databases ignore the `TiFlashReplica`.

### Using cached tables

TiDB can keep a small table that is read often and rarely changed in the memory of the TiDB servers, as a [cached table](https://docs.pingcap.com/tidb/stable/cached-tables). To do so, add a `CachedTable` to `Meta.constraints` of the model:

```python
from django.db import models
from django_tidb.constraints import CachedTable

class Country(models.Model):
    name = models.CharField(max_length=100)

    class Meta:
        constraints = [
            CachedTable(name="country_cache"),
        ]
```

`name` is required by Django. TiDB doesn't store it. Removing the `CachedTable` from the model changes the table back to a normal table.

Adding or removing a `CachedTable` must be the only operation of a migration. Otherwise, `migrate` stops with an error before it changes anything. TiDB can't roll back DDL, so a migration with several changes could fail halfway. `makemigrations` can put the `CachedTable` into the same migration as other changes, for example into the `options` of `CreateModel` for a new model. Move it to an `AddConstraint` in a migration of its own then.

TiDB doesn't support any other DDL on a cached table, and django-tidb doesn't change the table to a normal table for you. To change a cached table, write three migrations. Otherwise, `migrate` fails with error 8242, such as `'Alter Table' is unsupported on cache tables.`

```python
# 0003_uncache_country.py
operations = [
    migrations.RemoveConstraint("country", "country_cache"),
]

# 0004_country_code.py
operations = [
    migrations.AddField("country", "code", models.CharField(default="", max_length=2)),
]

# 0005_cache_country.py
operations = [
    migrations.AddConstraint("country", CachedTable(name="country_cache")),
]
```

Before you use cached tables, note the following:

- To delete the model, remove the `CachedTable` in a migration before it.
- Some operations change several tables: changing the type of a primary key or renaming a model also changes the tables whose foreign keys refer to it, and deleting a model also drops the tables of its `ManyToManyField`s. If TiDB would fail on a cached table after the first change, `migrate` stops before it changes anything.
- Don't squash the migrations that add or remove the `CachedTable`. `migrate` would stop at the squashed migration.
- The table can't be larger than 64 MiB.
- Writes to the table can take seconds. See [`tidb_table_cache_lease`](https://docs.pingcap.com/tidb/stable/system-variables#tidb_table_cache_lease-new-in-v600).
- Other databases ignore the `CachedTable`.

### Vector (Beta)

TiDB supports the vector data type on TiDB Cloud, and on TiDB Self-Managed from v8.4.0 (experimental). See [Vector Search Overview](https://docs.pingcap.com/tidb/stable/vector-search-overview/).

`VectorField` is still in beta, and the API may change in the future.

To use `VectorField` in Django, you need to install `django-tidb` with `vector` extra:

```bash
pip install 'django-tidb[vector]'
```

Then you can use `VectorField` in your model:

```python
from django.db import models
from django_tidb.fields.vector import VectorField

class Test(models.Model):
    embedding = VectorField(dimensions=3)
```

You can also add an HNSW vector index when creating the table. For more information, see [Vector Search Index](https://docs.pingcap.com/tidb/stable/vector-search-index/).
A vector index is built on TiFlash, so the cluster needs a TiFlash node. django-tidb sets a TiFlash replica for the table (`ALTER TABLE ... SET TIFLASH REPLICA 1`) before it creates the index.

```python
from django_tidb.fields.vector import L2Distance, VectorField, VectorIndex

class Test(models.Model):
    embedding = VectorField(dimensions=3)
    class Meta:
        indexes = [
            VectorIndex(L2Distance("embedding"), name='idx_l2'),
        ]
```

#### Create a record

```python
Test.objects.create(embedding=[1, 2, 3])
```

#### Get instances with vector field

TiDB supports the following vector distance functions:

- `L1Distance`
- `L2Distance`
- `CosineDistance`
- `NegativeInnerProduct`

They can be imported from `django_tidb.fields.vector`. See [Vector Functions and Operators](https://docs.pingcap.com/tidb/stable/vector-search-functions-and-operators/).

Get instances with vector field and calculate distance to a given vector:

```python
from django_tidb.fields.vector import CosineDistance

Test.objects.annotate(distance=CosineDistance('embedding', [3, 1, 2]))
```

Get instances with vector field and calculate distance to a given vector, and filter by distance:

```python
Test.objects.alias(distance=CosineDistance('embedding', [3, 1, 2])).filter(distance__lt=5)
```

## System checks

`manage.py check` reports these errors and warnings of django-tidb, in addition to [the ones of Django](https://docs.djangoproject.com/en/dev/ref/checks/). To silence one, add its ID to [`SILENCED_SYSTEM_CHECKS`](https://docs.djangoproject.com/en/dev/ref/settings/#silenced-system-checks).

- `django_tidb.E001`: `BigAutoRandomField` must define a `shard_bits` attribute.
- `django_tidb.E002`: `BigAutoRandomField` `shard_bits` attribute must be an integer between 1 and 15.
- `django_tidb.E003`: `BigAutoRandomField` must define a `range` attribute.
- `django_tidb.E004`: `BigAutoRandomField` `range` attribute must be an integer between 32 and 64.
- `django_tidb.E005`: Vector dimensions must be in the range [1, 16000].
- `django_tidb.E006`: The `field` of a `TTL` isn't a date or datetime column.
- `django_tidb.E007`: A table can have only one TTL.
- `django_tidb.E008`: TiDB doesn't support TTL on a table that a foreign key refers to.
- `django_tidb.E009`: A table can have only one `TiFlashReplica`.
- `django_tidb.E010`: `tidb_pre_split_regions` has no effect on the table, or is larger than the shard bits.
- `django_tidb.E011`: A table can have only one `ShardRowIdBits`.
- `django_tidb.E012`: A table can have only one `CachedTable`.
- `django_tidb.W001`: `tidb_clustered_index` doesn't match the primary key of the existing table. Only `manage.py migrate` and `manage.py check --database <alias>` report it, because it needs a query.

## Supported versions

- TiDB 6.5 and newer. CI tests the TiDB releases supported under the
  [TiDB release support policy](https://www.pingcap.com/tidb-release-support-policy/),
  and django-tidb supports the ones that pass. The minimum is raised some time
  after the oldest one reaches the end of its support (EOL). Connecting to an
  older TiDB raises `NotSupportedError`.
- TiDB Cloud (see [TiDB Cloud release notes](https://docs.pingcap.com/releases/tidb-cloud/)):
  - Starter, Essential instances created before June 30, 2026, and Dedicated
    report TiDB versions such as `v8.5.8`, the same as self-managed TiDB.
  - Premium and Essential instances created on or after June 30, 2026 run the
    TiDB X kernel, which reports calendar-based versions such as
    `CLOUD.202603.22`. TiDB X `CLOUD.202603.1` and newer is supported.
    django-tidb warns when it connects to an older TiDB X kernel.
- The `main` branch is tested against Django's `main` branch (Django 6.2 in
  development). For released Django versions, use the matching django-tidb
  release (see [Installing django-tidb](#installing-django-tidb)).
- Python 3.12 and newer, as required by Django's `main` branch.

## Test

The tests and lint use [uv](https://docs.astral.sh/uv/). Create your virtualenv with:

```bash
$ uv venv
$ source .venv/bin/activate
```

You can use the command `deactivate` to exit from the virtual environment.

### Start TiDB

The tests connect to TiDB at `127.0.0.1:4000` as `root` without a password (see `tidb_settings.py`; set `TIDB_HOST`, `TIDB_PORT`, `TIDB_USER` and `TIDB_PASSWORD` to use another server). Start a local cluster with the same script that CI uses:

```bash
$ .github/actions/setup-tidb/start-tidb.sh v8.5.8
```

The script starts PD, TiKV and TiDB with [`tiup playground`](https://docs.pingcap.com/tidb/stable/tiup-playground/) in the background and applies the TiDB settings the test suite needs. It installs TiUP first if `tiup` is not on your `PATH`, and it needs the `mysql` command-line client. The playground log is written to `/tmp/tiup-playground.log`.

The vector tests also need TiFlash. Pass the number of TiFlash nodes as the second argument:

```bash
$ .github/actions/setup-tidb/start-tidb.sh v8.5.8 1
```

To stop the cluster:

```bash
$ pkill -f "tiup playground"
```

### Run the tests

Run all integration tests:

```bash
$ python run_testing_worker.py
```

The tests run against the latest commit of Django's `main` branch, which is fetched into `django_tests_dir`. `django_test_suite.sh` prints the commit it tests. To test another branch, a tag or a full 40-character commit hash of [django/django](https://github.com/django/django), set `DJANGO_VERSION`, for example to a commit on Django's `main` branch:

```bash
$ DJANGO_VERSION=772fe0ac781c31cba6827337dcaeb7f08b7473b2 python run_testing_worker.py
```

On a `stable/X.Y.x` branch, the default is the Django release in `.github/django/requirements.txt`, the latest patch release of that Django series.

`run_testing_worker.py` runs every test app listed in `django_test_apps.txt`, one at a time. To run only some of them, call `django_test_suite.sh` with `DJANGO_TEST_APPS`:

```bash
$ DJANGO_TEST_APPS="basic delete" bash django_test_suite.sh
```

### Lint

The versions of the lint tools are in the `lint` dependency group in `pyproject.toml`, and Dependabot updates them:

```bash
$ uv pip install --group lint
$ flake8 --max-line-length 130 django_tidb tests *py
$ black --diff --check django_tidb tests *py
```

## Migrate from previous versions

Releases on PyPI before 3.0.0 are published from repository https://github.com/blacktear23/django_tidb. This repository is a new implementation and released under versions from 3.0.0. No backwards compatibility is ensured. The most significant points are:

- Engine name is `django_tidb` instead of `django_tidb.tidb`.

## Known issues

- TiDB before v6.6.0 does not support FOREIGN KEY constraints([#18209](https://github.com/pingcap/tidb/issues/18209)).
- TiDB enforces CHECK constraints only on v7.2.0 or later with the global variable [`tidb_enable_check_constraint`](https://docs.pingcap.com/tidb/stable/system-variables#tidb_enable_check_constraint-new-in-v720) set to `ON`. It is `OFF` by default, also on TiDB Cloud. Otherwise, Django doesn't create the `CheckConstraint`s in `Meta.constraints` and reports `models.W027`. Turning the variable on later doesn't add the constraints to tables that already exist.
- TiDB has limited support for default value expressions, please refer to the [documentation](https://docs.pingcap.com/tidb/dev/data-type-default-values#specify-expressions-as-default-values).
