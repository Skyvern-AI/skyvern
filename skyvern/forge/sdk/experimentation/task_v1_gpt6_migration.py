import structlog

from skyvern.forge import app
from skyvern.forge.sdk.schemas.tasks import Task

LOG = structlog.get_logger()

TASK_V1_GPT6_MIGRATION_FLAG = "TASK_V1_GPT6_MIGRATION"
TREATMENT = "treatment"


async def task_v1_gpt6_migration_enabled(task: Task) -> bool:
    distinct_id = task.workflow_run_id or task.task_id
    try:
        variant = await app.EXPERIMENTATION_PROVIDER.get_value_cached(
            TASK_V1_GPT6_MIGRATION_FLAG,
            distinct_id,
            properties={
                "organization_id": task.organization_id,
                "workflow_permanent_id": task.workflow_permanent_id,
            },
        )
    except Exception:
        LOG.warning("Failed to resolve TASK_V1_GPT6_MIGRATION; defaulting to control", exc_info=True)
        return False
    return variant == TREATMENT
