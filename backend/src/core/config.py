from functools import lru_cache

from pathlib import Path

from pydantic import  Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(BACKEND_DIR / ".env", REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )
    database_url: str = Field(
        default="sqlite:///./lumen.db",
        alias="POSTGRES_CONNECTION_STRING",
    )
    jwt_secret_key: str = Field(
        default="change-me-please-use-a-32-char-secret",
        alias="JWT_SECRET_KEY",
    )
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    access_token_expire_minutes: int = Field(
        default=15,
        alias="ACCESS_TOKEN_EXPIRE_MINUTES",
    )
    refresh_token_expire_days: int = Field(
        default=7,
        alias="REFRESH_TOKEN_EXPIRE_DAYS",
    )
    sentry_dsn: str | None = Field(default=None, alias="SENTRY_DSN")
    sentry_environment: str = Field(default="development", alias="SENTRY_ENVIRONMENT")
    sentry_traces_sample_rate: float = Field(
        default=1.0,
        alias="SENTRY_TRACES_SAMPLE_RATE",
    )
    sentry_send_default_pii: bool = Field(
        default=True,
        alias="SENTRY_SEND_DEFAULT_PII",
    )
    # SQLAlchemy defaults to pool_size=5 + max_overflow=10 = 15 connections, which
    # is the real ceiling: 40 anyio threads serve sync handlers, and compile
    # workers poll the same database. 20+20 matches the threadpool.
    db_pool_size: int = Field(default=20, alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=20, alias="DB_MAX_OVERFLOW")
    db_pool_pre_ping: bool = Field(default=True, alias="DB_POOL_PRE_PING")
    s3_bucket_name: str = Field(alias="S3_BUCKET_NAME")
    s3_region: str = Field(alias="S3_REGION")
    s3_presigned_url_expires_seconds: int = Field(
        default=900,
        alias="S3_PRESIGNED_URL_EXPIRES_SECONDS",
    )
    # Unset means real AWS. Set, it points at an S3-compatible service such as
    # MinIO, which is how local development gets working uploads without AWS
    # credentials. Addressing switches to path style when this is set, because
    # MinIO has no wildcard DNS to serve bucket.host style names.
    s3_endpoint_url: str | None = Field(default=None, alias="S3_ENDPOINT_URL")
    # The same service as seen FROM THE BROWSER. A presigned URL signs its own
    # Host header, so the name the server signs with has to be the name the
    # browser connects to -- and in compose those differ: the API reaches MinIO
    # at http://minio:9000, the browser only at http://localhost:9100. Defaults
    # to s3_endpoint_url when the two are the same.
    s3_public_endpoint_url: str | None = Field(
        default=None,
        alias="S3_PUBLIC_ENDPOINT_URL",
    )
    # Read through Settings rather than left to boto3's own environment lookup,
    # which never sees .env: the compile worker runs as a plain host process, so
    # boto3 found no credentials and every figure read failed even though .env
    # had them. Unset falls back to boto3's chain, which is what lets a
    # production deployment use an IAM role and no keys at all.
    aws_access_key_id: str | None = Field(default=None, alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str | None = Field(
        default=None,
        alias="AWS_SECRET_ACCESS_KEY",
    )
    # Uploads are untrusted input that the compiler then executes, and they land
    # on the compile worker's disk. Generous by default; tighten only if abused.
    upload_max_file_bytes: int = Field(default=25 * 1024 * 1024, alias="UPLOAD_MAX_FILE_BYTES")
    project_max_bytes: int = Field(default=200 * 1024 * 1024, alias="PROJECT_MAX_BYTES")

    # Imported archives. The zip arrives whole in memory, so the compressed
    # ceiling is the one that bounds a request; the uncompressed ceilings bound
    # what a zip bomb can turn it into.
    archive_max_bytes: int = Field(default=50 * 1024 * 1024, alias="ARCHIVE_MAX_BYTES")
    archive_max_total_bytes: int = Field(
        default=200 * 1024 * 1024, alias="ARCHIVE_MAX_TOTAL_BYTES"
    )
    archive_max_entries: int = Field(default=2000, alias="ARCHIVE_MAX_ENTRIES")

    # Compilation. The work directory is kept PER PROJECT, not per job: latexmk's
    # .aux/.fdb_latexmk surviving between compiles is what makes a rebuild ~7s
    # instead of ~36s. See docs/decisions/0010-one-compile-profile.md.
    compile_script: str = Field(
        default=str(REPO_ROOT / "compile" / "compile.sh"),
        alias="COMPILE_SCRIPT",
    )
    tex_image: str = Field(default="lumen-tex:latest", alias="TEX_IMAGE")
    compile_work_dir: str = Field(
        default=str(BACKEND_DIR / ".compile" / "work"),
        alias="COMPILE_WORK_DIR",
    )
    compile_output_dir: str = Field(
        default=str(BACKEND_DIR / ".compile" / "output"),
        alias="COMPILE_OUTPUT_DIR",
    )
    compile_cache_dir: str = Field(
        default=str(BACKEND_DIR / ".compile" / "texcache"),
        alias="COMPILE_CACHE_DIR",
    )
    compile_timeout_seconds: int = Field(default=300, alias="COMPILE_TIMEOUT_SECONDS")
    # How long a job may sit unclaimed before the API declares that nothing is
    # going to pick it up. Generous enough to ride out a busy queue, short
    # enough that a stopped worker does not leave a spinner running for ever.
    compile_queue_timeout_seconds: int = Field(
        default=120, alias="COMPILE_QUEUE_TIMEOUT_SECONDS"
    )
    # A runaway document can emit a colossal log -- M0 produced a 186 MB one.
    # Reading it whole would exhaust the API's memory and then kill the tab it
    # was sent to, so the middle is dropped instead.
    compile_log_max_bytes: int = Field(
        default=2 * 1024 * 1024, alias="COMPILE_LOG_MAX_BYTES"
    )
    compile_cpus: str = Field(default="1", alias="COMPILE_CPUS")
    compile_memory: str = Field(default="1g", alias="COMPILE_MEMORY")
    compile_poll_seconds: float = Field(default=2.0, alias="COMPILE_POLL_SECONDS")
    # Fair use, not a paywall: compilation is unlimited on every plan, and
    # these exist so one account cannot starve the shared fleet. A normal
    # user should never meet them. See docs/product/requirements.md.
    compile_max_concurrent_per_user: int = Field(
        default=2, alias="COMPILE_MAX_CONCURRENT_PER_USER"
    )
    compile_max_project_bytes: int = Field(
        default=200 * 1024 * 1024, alias="COMPILE_MAX_PROJECT_BYTES"
    )
    # no-new-privileges is required in production but breaks exec on Snap-installed
    # Docker, which cannot run this service anyway. Set empty only for local work
    # on such a host. See docs/features/compilation/plan.md (M0).
    compile_security_opt: str = Field(
        default="--security-opt=no-new-privileges",
        alias="COMPILE_SECURITY_OPT",
    )

    # Agent. A staged edit's result has to fit in a file a human will read; this
    # is also the ceiling the overlay refuses rather than truncates.
    agent_max_file_bytes: int = Field(default=1_048_576, alias="AGENT_MAX_FILE_BYTES")

    # A single read's ceiling, separate from the write ceiling: a whole-file read
    # is refused rather than truncated, and a thesis chapter is exactly the file
    # where a silent truncation makes the agent reason about a document whose end
    # it cannot see.
    agent_max_read_bytes: int = Field(default=262_144, alias="AGENT_MAX_READ_BYTES")
    agent_search_max_results: int = Field(default=50, alias="AGENT_SEARCH_MAX_RESULTS")
    agent_max_concurrent_compiles_per_user: int = Field(
        default=1, alias="AGENT_MAX_CONCURRENT_COMPILES_PER_USER"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
