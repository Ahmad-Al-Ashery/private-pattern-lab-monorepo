FROM postgres:16

# Local research database. run.sh publishes 5432 only on 127.0.0.1.
# Trust auth matches a passwordless PL_PG connection from this machine.
# The cluster is initialized once; later starts reuse the bind-mounted data.
ENV POSTGRES_USER=postgres \
    POSTGRES_DB=phantomledger \
    POSTGRES_HOST_AUTH_METHOD=trust \
    PGDATA=/var/lib/postgresql/data

EXPOSE 5432
