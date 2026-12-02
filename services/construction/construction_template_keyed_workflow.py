"""Receipt workflow for measurement-template operations."""
from services.construction.construction_settings_keyed_workflow import (
    ConstructionSettingsIdempotencyKeyReusedError,
    ConstructionSettingsKeyedWorkflow,
    ConstructionSettingsOperationInProgressError,
)


class ConstructionTemplateIdempotencyKeyReusedError(ConstructionSettingsIdempotencyKeyReusedError):
    pass


class ConstructionTemplateOperationInProgressError(ConstructionSettingsOperationInProgressError):
    pass


class ConstructionTemplateKeyedWorkflow(ConstructionSettingsKeyedWorkflow):
    operation_namespace = "measurement_template"
    resource_name = "template"
    key_reused_error = ConstructionTemplateIdempotencyKeyReusedError
    in_progress_error = ConstructionTemplateOperationInProgressError
