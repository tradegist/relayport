# SQLite is built from its source. The one in the base image (Debian's
# package) has a bug that can corrupt a database in write-ahead mode when two
# connections write or checkpoint at the same instant
# (https://sqlite.org/wal.html, "The WAL-reset bug"). The dedup, console and
# deliveries databases are in write-ahead mode and are written by several
# threads.
#
# To change the version, take the three values from
# https://sqlite.org/download.html ("sqlite-autoconf"): the year of the
# release is in the address of the file. Use 3.51.3 or later.
#
# The version is declared before the first FROM so that both stages use it.
ARG SQLITE_VERSION=3.55.0

# Python is named by its full version and the digest of the image, twice below:
# a tag such as `3.11-slim` moves, and a machine keeps the image it once pulled
# under it. Dependabot proposes each new version, for the three Python images
# of the project in one pull request: they must name the same one
# (cli/test_container_images.py).
FROM python:3.11.18-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS sqlite

ARG SQLITE_VERSION
ARG SQLITE_SOURCE_URL=https://sqlite.org/2026/sqlite-autoconf-3550000.tar.gz
ARG SQLITE_SOURCE_SHA3_256=21ba795069fe2197759d1622c281c299e1953c6640c327bc5604e2b0a8367a27

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev make \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
# The file is refused unless it has the hash that SQLite publishes.
RUN python -c "import hashlib, sys, urllib.request; \
source = urllib.request.urlopen(sys.argv[1], timeout=120).read(); \
found = hashlib.sha3_256(source).hexdigest(); \
found == sys.argv[2] or sys.exit(f'The SQLite source has the SHA3-256 {found}, not {sys.argv[2]}'); \
open('sqlite.tar.gz', 'wb').write(source)" \
    "$SQLITE_SOURCE_URL" "$SQLITE_SOURCE_SHA3_256" \
    && tar -xzf sqlite.tar.gz --strip-components=1

# Options of Debian's package that change what a statement does or how much it
# accepts. Left out, because the relay uses none of them: the extensions
# (full-text search, R-tree, sessions), soundex(), the tables dbstat,
# sqlite_dbpage and sqlite_stmt, reading the rowid of a view, and DELETE and
# UPDATE with a LIMIT, which cannot be turned on when compiling from this
# source.
# "install-dll" builds the shared library alone. "install" also compiles the
# sqlite3 program, which the image does not use.
RUN CFLAGS="-O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2 \
        -DSQLITE_SECURE_DELETE \
        -DSQLITE_USE_URI \
        -DSQLITE_ENABLE_UNLOCK_NOTIFY \
        -DSQLITE_LIKE_DOESNT_MATCH_BLOBS \
        -DSQLITE_MAX_SCHEMA_RETRY=25 \
        -DSQLITE_MAX_VARIABLE_NUMBER=250000" \
    LDFLAGS="-Wl,-z,relro -Wl,-z,now" \
    ./configure --prefix=/opt/sqlite --disable-static --disable-readline --column-metadata \
    && make install-dll \
    && test -f "/opt/sqlite/lib/libsqlite3.so.$SQLITE_VERSION"


FROM python:3.11.18-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d

ARG SQLITE_VERSION

# The directory that the loader searches before Debian's own, so that Python
# loads this library. The build stops if Python loads another version.
COPY --from=sqlite /opt/sqlite/lib/libsqlite3.so.${SQLITE_VERSION} /tmp/
RUN library_dir="/usr/local/lib/$(python -c "import sysconfig; print(sysconfig.get_config_var('MULTIARCH'))")" \
    && mkdir -p "$library_dir" \
    && mv "/tmp/libsqlite3.so.$SQLITE_VERSION" "$library_dir/" \
    && ln -s "libsqlite3.so.$SQLITE_VERSION" "$library_dir/libsqlite3.so.0" \
    && ldconfig \
    && python -c "import sqlite3, sys; \
sqlite3.sqlite_version == sys.argv[1] or sys.exit(f'Python loads SQLite {sqlite3.sqlite_version}, not {sys.argv[1]}')" \
    "$SQLITE_VERSION"

WORKDIR /app

COPY services/relay_core/requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore --upgrade pip==26.1.2
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt

COPY services/relay_core/ ./relay_core/
COPY services/relays/ ./relays/
COPY services/integrations/ ./integrations/
COPY services/shared/ ./shared/

CMD ["python", "-u", "-m", "relay_core.main"]
